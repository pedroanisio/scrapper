"""Tests for the crawl management API."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from src.api import crawl_routes
from src.api.crawl_routes import router as crawl_router
from src.api.routes import get_database
from src.db.crawl_repositories import ensure_crawl_schema
from src.db.postgres_db import PostgresDB
from src.db.sitemap_repositories import ensure_sitemap_schema

SEED = "https://www.example.com/"


class ASGIClient:
    """Synchronous facade over HTTPX's in-loop ASGI transport."""

    def __init__(self, application: FastAPI) -> None:
        self.application = application

    def request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.application)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(send())

    def get(self, path: str, **kwargs: object) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: object) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def delete(self, path: str, **kwargs: object) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)


@pytest.fixture
def client(
    new_database: Callable[[], PostgresDB], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ASGIClient]:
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
    yield ASGIClient(application)
    database.close()


class TestCreateCrawl:
    def test_starts_a_crawl_and_enqueues_the_seed(self, client: ASGIClient) -> None:
        response = client.post("/api/crawls", json={"seed_url": SEED, "max_depth": 2})
        assert response.status_code == 202
        body = response.json()
        assert body["crawl"]["crawl_id"] > 0
        assert body["crawl"]["state"] == "running"
        # Default scope is the seed's registrable domain.
        assert body["crawl"]["scope_kind"] == "domain"
        assert body["crawl"]["scope_value"] == "example.com"
        assert body["seed_capture_id"] > 0

    def test_defaults_respect_robots_to_true(self, client: ASGIClient) -> None:
        body = client.post("/api/crawls", json={"seed_url": SEED, "max_depth": 1}).json()
        assert body["crawl"]["respect_robots"] is True

    def test_accepts_respect_robots_false(self, client: ASGIClient) -> None:
        body = client.post(
            "/api/crawls", json={"seed_url": SEED, "max_depth": 1, "respect_robots": False}
        ).json()
        assert body["crawl"]["respect_robots"] is False

    def test_accepts_an_explicit_scope(self, client: ASGIClient) -> None:
        response = client.post(
            "/api/crawls",
            json={
                "seed_url": SEED,
                "max_depth": 1,
                "scope_kind": "pattern",
                "scope_value": r"/articles/\d+",
            },
        )
        assert response.status_code == 202
        assert response.json()["crawl"]["scope_kind"] == "pattern"

    def test_rejects_partial_scope(self, client: ASGIClient) -> None:
        response = client.post(
            "/api/crawls", json={"seed_url": SEED, "max_depth": 1, "scope_kind": "domain"}
        )
        assert response.status_code == 422

    def test_rejects_invalid_scope_value(self, client: ASGIClient) -> None:
        response = client.post(
            "/api/crawls",
            json={
                "seed_url": SEED,
                "max_depth": 1,
                "scope_kind": "pattern",
                "scope_value": "(unbalanced",
            },
        )
        assert response.status_code == 422

    def test_rejects_depth_over_limit(self, client: ASGIClient) -> None:
        response = client.post("/api/crawls", json={"seed_url": SEED, "max_depth": 999})
        assert response.status_code == 422
        assert "max_depth" in response.text

    def test_rejects_pages_over_limit(self, client: ASGIClient) -> None:
        response = client.post(
            "/api/crawls", json={"seed_url": SEED, "max_depth": 1, "max_pages": 10_000_000}
        )
        assert response.status_code == 422
        assert "max_pages" in response.text

    def test_rejects_non_http_seed(self, client: ASGIClient) -> None:
        response = client.post("/api/crawls", json={"seed_url": "ftp://x", "max_depth": 1})
        assert response.status_code == 422


class TestCreateSitemapCrawl:
    def test_queues_sitemap_seed_without_browser_capture(self, client: ASGIClient) -> None:
        response = client.post(
            "/api/crawls/sitemap",
            json={"sitemap_url": "https://example.com/sitemap.xml", "max_depth": 1},
        )

        assert response.status_code == 202
        body = response.json()
        assert body["crawl"]["state"] == "running"
        assert body["crawl"]["scope_value"] == "example.com"
        assert body["seed_document_id"] > 0
        crawl_id = body["crawl"]["crawl_id"]
        detail = client.get(f"/api/crawls/{crawl_id}").json()
        assert detail["urls_total"] == 0

    def test_rejects_sitemap_budget_outside_contract(self, client: ASGIClient) -> None:
        response = client.post(
            "/api/crawls/sitemap",
            json={
                "sitemap_url": "https://example.com/sitemap.xml",
                "max_depth": 0,
                "max_documents": 0,
            },
        )

        assert response.status_code == 422

    def test_exposes_seed_lineage_and_queued_evidence(self, client: ASGIClient) -> None:
        accepted = client.post(
            "/api/crawls/sitemap",
            json={"sitemap_url": "https://example.com/sitemap.xml", "max_depth": 0},
        ).json()
        crawl_id = accepted["crawl"]["crawl_id"]

        response = client.get(f"/api/crawls/{crawl_id}/sitemaps")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert body["evidence"]["state_counts"] == {"queued": 1}
        assert body["documents"][0]["id"] == accepted["seed_document_id"]
        assert body["documents"][0]["parent_document_id"] is None
        assert body["documents"][0]["depth"] == 0

    def test_ordinary_crawl_has_no_sitemap_evidence(self, client: ASGIClient) -> None:
        crawl_id = client.post("/api/crawls", json={"seed_url": SEED, "max_depth": 0}).json()[
            "crawl"
        ]["crawl_id"]

        assert client.get(f"/api/crawls/{crawl_id}/sitemaps").status_code == 404


class TestReadCrawl:
    def _create(self, client: ASGIClient) -> int:
        return client.post("/api/crawls", json={"seed_url": SEED, "max_depth": 1}).json()["crawl"][
            "crawl_id"
        ]

    def test_get_returns_progress_counts(self, client: ASGIClient) -> None:
        crawl_id = self._create(client)
        response = client.get(f"/api/crawls/{crawl_id}")
        assert response.status_code == 200
        body = response.json()
        assert body["urls_total"] == 1  # just the seed so far
        assert body["state_counts"] == {"queued": 1}

    def test_get_missing_is_404(self, client: ASGIClient) -> None:
        assert client.get("/api/crawls/999").status_code == 404

    def test_list_returns_created_crawls(self, client: ASGIClient) -> None:
        self._create(client)
        self._create(client)
        body = client.get("/api/crawls").json()
        assert body["total"] == 2

    def test_list_captures_shows_the_seed(self, client: ASGIClient) -> None:
        crawl_id = self._create(client)
        body = client.get(f"/api/crawls/{crawl_id}/captures").json()
        assert body["total"] == 1
        assert body["captures"][0]["depth"] == 0
        assert body["captures"][0]["capture_state"] == "queued"

    def test_list_captures_missing_is_404(self, client: ASGIClient) -> None:
        assert client.get("/api/crawls/999/captures").status_code == 404


class TestCancelCrawl:
    def test_cancel_sets_state(self, client: ASGIClient) -> None:
        crawl_id = client.post("/api/crawls", json={"seed_url": SEED, "max_depth": 1}).json()[
            "crawl"
        ]["crawl_id"]
        response = client.delete(f"/api/crawls/{crawl_id}")
        assert response.status_code == 200
        assert response.json()["state"] == "cancelled"

    def test_cancel_twice_conflicts(self, client: ASGIClient) -> None:
        crawl_id = client.post("/api/crawls", json={"seed_url": SEED, "max_depth": 1}).json()[
            "crawl"
        ]["crawl_id"]
        client.delete(f"/api/crawls/{crawl_id}")
        response = client.delete(f"/api/crawls/{crawl_id}")
        assert response.status_code == 409

    def test_cancel_missing_is_404(self, client: ASGIClient) -> None:
        assert client.delete("/api/crawls/999").status_code == 404
