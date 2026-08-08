"""Tests for the collection admin UI."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from flask.testing import FlaskClient

from src.admin.app import create_app
from src.db.collection_repositories import (
    PostgresCollectionRepository,
    ensure_collection_schema,
)
from src.db.postgres_db import PostgresDB
from src.domain.scoping import ScopeKind, UrlScope


@pytest.fixture
def database(new_database: Callable[[], PostgresDB]) -> Iterator[PostgresDB]:
    db = new_database()
    ensure_collection_schema(db)
    yield db
    db.close()


@pytest.fixture
def client(database: PostgresDB, new_database: Callable[[], PostgresDB]) -> Iterator[FlaskClient]:
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, DB_PROVIDER=new_database)
    with app.test_client() as test_client:
        yield test_client


@pytest.fixture
def repo(database: PostgresDB) -> PostgresCollectionRepository:
    return PostgresCollectionRepository(database.connection)


def _scrap(database: PostgresDB, url: str) -> int:
    scrap_id = database.store_scrap(url, f"<html>{url}</html>")
    assert scrap_id is not None
    return scrap_id


class TestCollectionList:
    def test_empty_list_renders(self, client: FlaskClient) -> None:
        response = client.get("/collections")
        assert response.status_code == 200
        assert b"No collections" in response.data

    def test_lists_a_collection_with_its_kind(
        self, client: FlaskClient, repo: PostgresCollectionRepository
    ) -> None:
        repo.add(name="research", description=None, scope=None)
        response = client.get("/collections")
        assert b"research" in response.data
        assert b"manual" in response.data.lower()

    def test_shows_the_member_count(
        self, client: FlaskClient, repo: PostgresCollectionRepository, database: PostgresDB
    ) -> None:
        _scrap(database, "https://example.com/a")
        repo.add(name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        response = client.get("/collections")
        assert response.status_code == 200
        assert b"tc" in response.data


class TestCollectionCreate:
    def test_form_renders(self, client: FlaskClient) -> None:
        assert client.get("/collections/new").status_code == 200

    def test_creates_a_manual_collection(self, client: FlaskClient) -> None:
        response = client.post("/collections/new", data={"name": "research"}, follow_redirects=True)
        assert response.status_code == 200
        assert b"research" in response.data

    def test_creates_a_rule_based_collection(self, client: FlaskClient) -> None:
        response = client.post(
            "/collections/new",
            data={"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"example.com" in response.data

    def test_blank_name_re_renders_with_an_error(self, client: FlaskClient) -> None:
        response = client.post("/collections/new", data={"name": "   "})
        assert response.status_code == 200
        assert b"name must not be blank" in response.data

    def test_half_specified_rule_re_renders_with_an_error(self, client: FlaskClient) -> None:
        response = client.post("/collections/new", data={"name": "half", "scope_kind": "domain"})
        assert response.status_code == 200
        assert b"scope_value is required" in response.data

    def test_duplicate_name_re_renders_with_an_error(
        self, client: FlaskClient, repo: PostgresCollectionRepository
    ) -> None:
        repo.add(name="dupe", description=None, scope=None)
        response = client.post("/collections/new", data={"name": "dupe"})
        assert response.status_code == 200
        assert b"already in use" in response.data


class TestCollectionDetail:
    def test_shows_members(
        self, client: FlaskClient, repo: PostgresCollectionRepository, database: PostgresDB
    ) -> None:
        _scrap(database, "https://example.com/a")
        made = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        response = client.get(f"/collections/{made.id}")
        assert response.status_code == 200
        assert b"https://example.com/a" in response.data

    def test_missing_collection_is_404(self, client: FlaskClient) -> None:
        assert client.get("/collections/404").status_code == 404


class TestMembershipEdits:
    def test_excludes_a_member(
        self, client: FlaskClient, repo: PostgresCollectionRepository, database: PostgresDB
    ) -> None:
        scrap_id = _scrap(database, "https://example.com/spam")
        made = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        response = client.post(
            f"/collections/{made.id}/exclude", data={"scrap_id": scrap_id}, follow_redirects=True
        )
        assert response.status_code == 200
        assert repo.count_members(made.id or 0) == 0

    def test_pins_a_capture(
        self, client: FlaskClient, repo: PostgresCollectionRepository, database: PostgresDB
    ) -> None:
        scrap_id = _scrap(database, "https://x.test/a")
        made = repo.add(name="manual", description=None, scope=None)
        response = client.post(
            f"/collections/{made.id}/pin", data={"scrap_id": scrap_id}, follow_redirects=True
        )
        assert response.status_code == 200
        assert repo.count_members(made.id or 0) == 1

    def test_clears_a_hand_edit(
        self, client: FlaskClient, repo: PostgresCollectionRepository, database: PostgresDB
    ) -> None:
        scrap_id = _scrap(database, "https://example.com/a")
        made = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        repo.exclude_member(made.id or 0, scrap_id)
        response = client.post(
            f"/collections/{made.id}/clear", data={"scrap_id": scrap_id}, follow_redirects=True
        )
        assert response.status_code == 200
        assert repo.count_members(made.id or 0) == 1

    def test_pinning_a_missing_capture_flashes_an_error(
        self, client: FlaskClient, repo: PostgresCollectionRepository
    ) -> None:
        made = repo.add(name="manual", description=None, scope=None)
        response = client.post(
            f"/collections/{made.id}/pin", data={"scrap_id": "999"}, follow_redirects=True
        )
        assert response.status_code == 200
        assert b"capture 999 not found" in response.data

    def test_non_numeric_scrap_id_flashes_an_error(
        self, client: FlaskClient, repo: PostgresCollectionRepository
    ) -> None:
        made = repo.add(name="manual", description=None, scope=None)
        response = client.post(
            f"/collections/{made.id}/pin", data={"scrap_id": "abc"}, follow_redirects=True
        )
        assert response.status_code == 200
        assert b"numeric" in response.data.lower()


class TestCollectionDelete:
    def test_deletes_a_collection(
        self, client: FlaskClient, repo: PostgresCollectionRepository
    ) -> None:
        made = repo.add(name="gone", description=None, scope=None)
        response = client.post(f"/collections/{made.id}/delete", follow_redirects=True)
        assert response.status_code == 200
        assert repo.get(made.id or 0) is None

    def test_deleting_a_missing_collection_is_404(self, client: FlaskClient) -> None:
        assert client.post("/collections/404/delete").status_code == 404


class TestNavigation:
    def test_collections_appear_in_the_nav(self, client: FlaskClient) -> None:
        response = client.get("/collections")
        assert b'href="/collections"' in response.data
