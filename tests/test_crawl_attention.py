"""Surfacing crawls that need an operator, across the repository, REST, and admin.

``AWAITING_HUMAN`` captures are deliberately counted as unfinished work: an
operator can resolve the challenge and the frontier grows again. That is
correct, but it made those crawls invisible — crawls #16 (usp.br, 4 parked)
and #17 (anthropic.com, 1 parked) showed a plain "running" badge on the index
with no hint that they were waiting on a human. The only way to find the
parked captures was to open each crawl in turn.

These tests define an ``awaiting_human`` signal exposed consistently by every
surface, so a crawl that needs a human says so where the operator is looking.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from flask.testing import FlaskClient

from src.admin.app import create_app
from src.api import crawl_routes
from src.api.crawl_routes import router as crawl_router
from src.api.routes import get_database
from src.db.crawl_repositories import PostgresCrawlRepository, ensure_crawl_schema
from src.db.postgres_db import PostgresDB
from src.db.sitemap_repositories import ensure_sitemap_schema
from src.domain.capture_job import CaptureState
from src.domain.scoping import ScopeKind, UrlScope

SEED = "https://www.example.com/"
SCOPE = UrlScope(ScopeKind.DOMAIN, "example.com")


@pytest.fixture
def database(new_database: Callable[[], PostgresDB]) -> Iterator[PostgresDB]:
    db = new_database()
    ensure_crawl_schema(db)
    yield db
    db.close()


@pytest.fixture
def repo(database: PostgresDB) -> PostgresCrawlRepository:
    return PostgresCrawlRepository(database.connection)


def _park_capture(database: PostgresDB, repo: PostgresCrawlRepository, crawl_id: int, url: str):
    """Admit ``url`` to the crawl and drive its capture to AWAITING_HUMAN."""
    capture, _ = database.enqueue_capture(url)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    database.transition_capture(capture.id, CaptureState.AWAITING_HUMAN)
    frontier_id = repo.reserve_url(crawl_id, url, 0, None)
    if frontier_id is not None:
        repo.attach_capture(frontier_id, capture.id)
    return capture


# --- The repository aggregate -------------------------------------------------


def test_awaiting_human_counts_are_reported_per_crawl(
    database: PostgresDB, repo: PostgresCrawlRepository
) -> None:
    """One query answers "which crawls need a human" for the whole index.

    A per-crawl query on an index page would be an N+1; the index needs a
    single aggregate.
    """
    parked = repo.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)
    healthy = repo.add(
        seed_url="https://other.com/",
        max_depth=1,
        scope=UrlScope(ScopeKind.DOMAIN, "other.com"),
        max_pages=10,
    )

    _park_capture(database, repo, parked.id, "https://www.example.com/a")

    ready, _ = database.enqueue_capture("https://other.com/a")
    frontier_id = repo.reserve_url(healthy.id, "https://other.com/a", 0, None)
    repo.attach_capture(frontier_id, ready.id)

    counts = repo.awaiting_human_counts()

    assert counts.get(parked.id) == 1
    assert healthy.id not in counts, "a crawl with nothing parked must be absent, not zero"


def test_awaiting_human_counts_tally_multiple_parked_captures(
    database: PostgresDB, repo: PostgresCrawlRepository
) -> None:
    """The usp.br case: four parked captures on one crawl."""
    crawl = repo.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)
    for index in range(4):
        _park_capture(database, repo, crawl.id, f"https://www.example.com/p{index}")

    assert repo.awaiting_human_counts()[crawl.id] == 4


def test_awaiting_human_counts_are_empty_when_nothing_is_parked(
    repo: PostgresCrawlRepository,
) -> None:
    repo.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)
    assert repo.awaiting_human_counts() == {}


# --- REST API -----------------------------------------------------------------


class ASGIClient:
    """Synchronous facade over HTTPX's in-loop ASGI transport."""

    def __init__(self, application: FastAPI) -> None:
        self.application = application

    def get(self, path: str, **kwargs: object) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.application)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request("GET", path, **kwargs)

        return asyncio.run(send())


@pytest.fixture
def api_client(
    new_database: Callable[[], PostgresDB], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[ASGIClient, PostgresDB, PostgresCrawlRepository]]:
    database = new_database()
    ensure_crawl_schema(database)
    ensure_sitemap_schema(database)

    application = FastAPI()
    application.include_router(crawl_router, prefix="/api")
    repository = crawl_routes.get_crawl_repository(database)
    sitemap_repository = crawl_routes.get_sitemap_repository(database)

    async def inline(function: object, *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)  # type: ignore[operator]

    async def override() -> PostgresDB:
        return database

    async def override_repository() -> object:
        return repository

    async def override_sitemap_repository() -> object:
        return sitemap_repository

    monkeypatch.setattr(crawl_routes, "run_in_threadpool", inline)
    application.dependency_overrides[get_database] = override
    application.dependency_overrides[crawl_routes.get_crawl_repository] = override_repository
    application.dependency_overrides[crawl_routes.get_sitemap_repository] = (
        override_sitemap_repository
    )
    yield ASGIClient(application), database, repository
    database.close()


def test_crawl_list_rows_expose_awaiting_human(
    api_client: tuple[ASGIClient, PostgresDB, PostgresCrawlRepository],
) -> None:
    """A machine client must see the parked count without scraping HTML."""
    client, database, repository = api_client
    crawl = repository.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)
    _park_capture(database, repository, crawl.id, "https://www.example.com/a")

    body = client.get("/api/crawls").json()

    row = next(c for c in body["crawls"] if c["crawl_id"] == crawl.id)
    assert row["awaiting_human"] == 1


def test_crawl_list_reports_zero_for_healthy_crawls(
    api_client: tuple[ASGIClient, PostgresDB, PostgresCrawlRepository],
) -> None:
    """Absent from the aggregate must render as an explicit 0, not null."""
    client, _database, repository = api_client
    crawl = repository.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)

    body = client.get("/api/crawls").json()

    row = next(c for c in body["crawls"] if c["crawl_id"] == crawl.id)
    assert row["awaiting_human"] == 0


def test_crawl_detail_reports_awaiting_human(
    api_client: tuple[ASGIClient, PostgresDB, PostgresCrawlRepository],
) -> None:
    client, database, repository = api_client
    crawl = repository.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)
    _park_capture(database, repository, crawl.id, "https://www.example.com/a")

    body = client.get(f"/api/crawls/{crawl.id}").json()

    assert body["crawl"]["awaiting_human"] == 1


# --- Admin index --------------------------------------------------------------


@pytest.fixture
def admin_client(
    database: PostgresDB, new_database: Callable[[], PostgresDB]
) -> Iterator[FlaskClient]:
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, DB_PROVIDER=new_database)
    with app.test_client() as test_client:
        yield test_client


def test_admin_index_flags_a_crawl_waiting_on_a_human(
    admin_client: FlaskClient, database: PostgresDB, repo: PostgresCrawlRepository
) -> None:
    """The screenshot case: the index must name the condition, not just "running"."""
    crawl = repo.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)
    _park_capture(database, repo, crawl.id, "https://www.example.com/a")

    page = admin_client.get("/crawls").get_data(as_text=True)

    assert "awaiting" in page.lower()


def test_admin_index_does_not_flag_a_healthy_crawl(
    admin_client: FlaskClient, repo: PostgresCrawlRepository
) -> None:
    repo.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)

    page = admin_client.get("/crawls").get_data(as_text=True)

    assert "awaiting" not in page.lower()


# --- MCP ----------------------------------------------------------------------


def test_mcp_get_crawl_reports_awaiting_human(
    new_database: Callable[[], PostgresDB], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent driving a crawl must be able to tell "blocked on a human" apart
    from "still working" without opening the admin UI."""
    from unittest.mock import MagicMock

    from src.mcp_server.server import build_server

    database = new_database()
    ensure_crawl_schema(database)
    repository = PostgresCrawlRepository(database.connection)
    crawl = repository.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)
    _park_capture(database, repository, crawl.id, "https://www.example.com/a")

    server = build_server(
        database_provider=lambda: database,
        gateway_provider=MagicMock,
        interaction_gateway_provider=MagicMock,
    )

    async def invoke() -> object:
        return await server.call_tool("get_crawl", {"crawl_id": crawl.id})

    result = asyncio.run(invoke())
    payload = result[1] if isinstance(result, tuple) else result

    assert payload["crawl"]["awaiting_human"] == 1
    assert payload["state_counts"]["awaiting_human"] == 1
    database.close()
