"""Tests for the crawl admin UI."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from flask.testing import FlaskClient

from src.admin.app import create_app
from src.db.crawl_repositories import SqliteCrawlRepository, ensure_crawl_schema
from src.db.sqlite_db import SQLiteDB
from src.domain.scoping import ScopeKind, UrlScope

SEED = "https://www.example.com/"
SCOPE = UrlScope(ScopeKind.DOMAIN, "example.com")


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SQLiteDB]:
    from src.config import settings

    monkeypatch.setattr(settings, "database_type", "sqlite")
    monkeypatch.setattr(settings, "sqlite_path", tmp_path / "admin.db")
    db = SQLiteDB(tmp_path / "admin.db")
    ensure_crawl_schema(db)
    yield db
    db.close()


@pytest.fixture
def client(database: SQLiteDB) -> Iterator[FlaskClient]:
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    with app.test_client() as test_client:
        yield test_client


@pytest.fixture
def repo(database: SQLiteDB) -> SqliteCrawlRepository:
    return SqliteCrawlRepository(database.connection)


def _seed(repo: SqliteCrawlRepository):  # type: ignore[no-untyped-def]
    return repo.add(seed_url=SEED, max_depth=1, scope=SCOPE, max_pages=10)


class TestCrawlList:
    def test_empty_list(self, client: FlaskClient) -> None:
        response = client.get("/crawls")
        assert response.status_code == 200
        assert b"No crawls yet" in response.data

    def test_lists_crawls(self, client: FlaskClient, repo: SqliteCrawlRepository) -> None:
        _seed(repo)
        response = client.get("/crawls")
        assert response.status_code == 200
        assert SEED.encode() in response.data


class TestCrawlCreate:
    def test_form_renders(self, client: FlaskClient) -> None:
        assert client.get("/crawls/new").status_code == 200

    def test_creates_and_redirects_to_detail(
        self, client: FlaskClient, repo: SqliteCrawlRepository
    ) -> None:
        response = client.post("/crawls/new", data={"seed_url": SEED, "max_depth": "2"})
        assert response.status_code == 302
        crawls = repo.list_all()
        assert len(crawls) == 1
        assert crawls[0].seed_url == SEED
        assert response.headers["Location"].endswith(f"/crawls/{crawls[0].id}")
        # The seed was admitted to the frontier and enqueued.
        assert repo.count_urls(crawls[0].id) == 1

    def test_rejects_non_numeric_depth(self, client: FlaskClient) -> None:
        response = client.post("/crawls/new", data={"seed_url": SEED, "max_depth": "deep"})
        assert response.status_code == 200
        assert b"whole numbers" in response.data

    def test_rejects_depth_over_limit(self, client: FlaskClient) -> None:
        response = client.post("/crawls/new", data={"seed_url": SEED, "max_depth": "999"})
        assert response.status_code == 200
        assert b"max_depth" in response.data

    def test_form_offers_a_robots_toggle(self, client: FlaskClient) -> None:
        assert b"Respect robots.txt" in client.get("/crawls/new").data

    def test_checked_robots_box_enables_compliance(
        self, client: FlaskClient, repo: SqliteCrawlRepository
    ) -> None:
        client.post(
            "/crawls/new", data={"seed_url": SEED, "max_depth": "1", "respect_robots": "on"}
        )
        assert repo.list_all()[0].respect_robots is True

    def test_unchecked_robots_box_opts_out(
        self, client: FlaskClient, repo: SqliteCrawlRepository
    ) -> None:
        client.post("/crawls/new", data={"seed_url": SEED, "max_depth": "1"})
        assert repo.list_all()[0].respect_robots is False


class TestCrawlDetail:
    def test_detail_shows_counts(self, client: FlaskClient, repo: SqliteCrawlRepository) -> None:
        crawl = _seed(repo)
        response = client.get(f"/crawls/{crawl.id}")
        assert response.status_code == 200
        assert b"Depth budget" in response.data

    def test_detail_missing_is_404(self, client: FlaskClient) -> None:
        assert client.get("/crawls/999").status_code == 404


class TestCrawlCancel:
    def test_cancel_sets_state(self, client: FlaskClient, repo: SqliteCrawlRepository) -> None:
        crawl = _seed(repo)
        response = client.post(f"/crawls/{crawl.id}/cancel")
        assert response.status_code == 302
        reloaded = repo.get(crawl.id)
        assert reloaded is not None and reloaded.state.value == "cancelled"

    def test_cancel_missing_is_404(self, client: FlaskClient) -> None:
        assert client.post("/crawls/999/cancel").status_code == 404

    def test_cancel_finished_crawl_flashes_error(
        self, client: FlaskClient, repo: SqliteCrawlRepository
    ) -> None:
        crawl = _seed(repo)
        client.post(f"/crawls/{crawl.id}/cancel")
        response = client.post(f"/crawls/{crawl.id}/cancel", follow_redirects=True)
        assert b"already finished" in response.data
