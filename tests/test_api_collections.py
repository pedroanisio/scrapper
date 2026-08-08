"""REST surface for collections: /api/collections CRUD and membership edits."""

import asyncio
from collections.abc import Callable, Iterator

import httpx
import pytest
from fastapi import FastAPI

from src.api import collection_routes
from src.api.routes import get_database
from src.app import create_app
from src.db.postgres_db import PostgresDB


class ASGIClient:
    def __init__(self, app: FastAPI) -> None:
        self.app = app

    def request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(send())


@pytest.fixture
def harness(
    new_database: Callable[[], PostgresDB], monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[ASGIClient, PostgresDB]]:
    database = new_database()
    app = create_app()

    async def inline(function: object, *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)  # type: ignore[operator]

    async def override_database() -> PostgresDB:
        return database

    monkeypatch.setattr(collection_routes, "run_in_threadpool", inline)
    app.dependency_overrides[get_database] = override_database
    yield ASGIClient(app), database
    database.close()


def _scrap(database: PostgresDB, url: str) -> int:
    scrap_id = database.store_scrap(url, f"<html>{url}</html>")
    assert scrap_id is not None
    return scrap_id


class TestCreate:
    def test_creates_a_manual_collection(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        response = client.request(
            "POST", "/api/collections", json={"name": "research", "description": "a theme"}
        )
        assert response.status_code == 201
        body = response.json()
        assert body["name"] == "research"
        assert body["membership_kind"] == "manual"
        assert body["scope_kind"] is None

    def test_creates_a_rule_based_collection(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        response = client.request(
            "POST",
            "/api/collections",
            json={"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        )
        assert response.status_code == 201
        assert response.json()["membership_kind"] == "rule"

    def test_duplicate_name_is_409(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        client.request("POST", "/api/collections", json={"name": "dupe"})
        response = client.request("POST", "/api/collections", json={"name": "dupe"})
        assert response.status_code == 409

    def test_blank_name_is_422(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        assert client.request("POST", "/api/collections", json={"name": "   "}).status_code == 422

    def test_half_specified_scope_is_422(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        """A kind without a value is a caller error, not an empty rule."""
        client, _ = harness
        response = client.request(
            "POST", "/api/collections", json={"name": "half", "scope_kind": "domain"}
        )
        assert response.status_code == 422

    def test_unknown_scope_kind_is_422(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        response = client.request(
            "POST",
            "/api/collections",
            json={"name": "bad", "scope_kind": "nonsense", "scope_value": "x"},
        )
        assert response.status_code == 422


class TestReadAndList:
    def test_lists_collections_ordered_by_name(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, _ = harness
        for name in ("zeta", "alpha"):
            client.request("POST", "/api/collections", json={"name": name})
        body = client.request("GET", "/api/collections").json()
        assert [c["name"] for c in body["collections"]] == ["alpha", "zeta"]
        assert body["total"] == 2

    def test_detail_reports_the_member_count(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, database = harness
        _scrap(database, "https://example.com/a")
        created = client.request(
            "POST",
            "/api/collections",
            json={"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        ).json()
        detail = client.request("GET", f"/api/collections/{created['collection_id']}").json()
        assert detail["member_count"] == 1

    def test_missing_collection_is_404(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        assert client.request("GET", "/api/collections/404").status_code == 404


class TestMembers:
    def test_lists_rule_matched_members(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, database = harness
        inside = _scrap(database, "https://example.com/a")
        _scrap(database, "https://other.test/b")
        created = client.request(
            "POST",
            "/api/collections",
            json={"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        ).json()
        body = client.request("GET", f"/api/collections/{created['collection_id']}/members").json()
        assert [m["scrap_id"] for m in body["members"]] == [inside]
        assert body["members"][0]["pinned"] is False

    def test_pins_a_capture(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, database = harness
        scrap_id = _scrap(database, "https://x.test/a")
        created = client.request("POST", "/api/collections", json={"name": "m"}).json()
        cid = created["collection_id"]
        response = client.request(
            "POST", f"/api/collections/{cid}/members", json={"scrap_id": scrap_id}
        )
        assert response.status_code == 201
        body = client.request("GET", f"/api/collections/{cid}/members").json()
        assert [m["scrap_id"] for m in body["members"]] == [scrap_id]
        assert body["members"][0]["pinned"] is True

    def test_pinning_a_missing_capture_is_404(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        created = client.request("POST", "/api/collections", json={"name": "m"}).json()
        response = client.request(
            "POST", f"/api/collections/{created['collection_id']}/members", json={"scrap_id": 999}
        )
        assert response.status_code == 404

    def test_pinning_into_a_missing_collection_is_404(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, database = harness
        scrap_id = _scrap(database, "https://x.test/a")
        response = client.request(
            "POST", "/api/collections/404/members", json={"scrap_id": scrap_id}
        )
        assert response.status_code == 404

    def test_excluding_vetoes_a_rule_match(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, database = harness
        scrap_id = _scrap(database, "https://example.com/spam")
        created = client.request(
            "POST",
            "/api/collections",
            json={"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        ).json()
        cid = created["collection_id"]
        assert (
            client.request(
                "POST", f"/api/collections/{cid}/exclusions", json={"scrap_id": scrap_id}
            ).status_code
            == 201
        )
        assert client.request("GET", f"/api/collections/{cid}/members").json()["members"] == []

    def test_removing_an_edit_restores_rule_control(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, database = harness
        scrap_id = _scrap(database, "https://example.com/a")
        created = client.request(
            "POST",
            "/api/collections",
            json={"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        ).json()
        cid = created["collection_id"]
        client.request("POST", f"/api/collections/{cid}/exclusions", json={"scrap_id": scrap_id})
        assert (
            client.request("DELETE", f"/api/collections/{cid}/members/{scrap_id}").status_code
            == 204
        )
        body = client.request("GET", f"/api/collections/{cid}/members").json()
        assert [m["scrap_id"] for m in body["members"]] == [scrap_id]

    def test_removing_a_nonexistent_edit_is_404(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, _ = harness
        created = client.request("POST", "/api/collections", json={"name": "m"}).json()
        response = client.request(
            "DELETE", f"/api/collections/{created['collection_id']}/members/999"
        )
        assert response.status_code == 404

    def test_a_pin_plus_a_rule_reports_hybrid(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, database = harness
        outsider = _scrap(database, "https://other.test/a")
        created = client.request(
            "POST",
            "/api/collections",
            json={"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        ).json()
        cid = created["collection_id"]
        client.request("POST", f"/api/collections/{cid}/members", json={"scrap_id": outsider})
        assert client.request("GET", f"/api/collections/{cid}").json()["membership_kind"] == (
            "hybrid"
        )


class TestRenameAndDelete:
    def test_renames_a_collection(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        created = client.request("POST", "/api/collections", json={"name": "before"}).json()
        response = client.request(
            "PATCH", f"/api/collections/{created['collection_id']}", json={"name": "after"}
        )
        assert response.status_code == 200
        assert response.json()["name"] == "after"

    def test_renaming_to_a_taken_name_is_409(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        client.request("POST", "/api/collections", json={"name": "taken"})
        created = client.request("POST", "/api/collections", json={"name": "mine"}).json()
        response = client.request(
            "PATCH", f"/api/collections/{created['collection_id']}", json={"name": "taken"}
        )
        assert response.status_code == 409

    def test_deletes_a_collection(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        created = client.request("POST", "/api/collections", json={"name": "gone"}).json()
        cid = created["collection_id"]
        assert client.request("DELETE", f"/api/collections/{cid}").status_code == 204
        assert client.request("GET", f"/api/collections/{cid}").status_code == 404

    def test_deleting_a_missing_collection_is_404(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, _ = harness
        assert client.request("DELETE", "/api/collections/404").status_code == 404
