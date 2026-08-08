"""REST surface for extractor management: /api/extractors CRUD, dry run, results."""

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from src.api import extractor_routes
from src.api.routes import get_database
from src.app import create_app
from src.db.factory import DatabaseFactory
from src.db.postgres_db import PostgresDB
from src.domain.extraction.model import ExtractionResult

RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'
OTHER_RULE = 'extract "other" { field body = $("p") | text | collapse }'
HTML = "<html><h1>  A   Title </h1><p>Body</p></html>"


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
    new_database: Callable[[], PostgresDB], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[ASGIClient, PostgresDB]]:
    database = new_database()
    app = create_app()

    async def inline(function: object, *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)  # type: ignore[operator]

    async def override_database() -> PostgresDB:
        return database

    async def override_service() -> object:
        return extractor_routes.get_extraction_service(database)

    monkeypatch.setattr(extractor_routes, "run_in_threadpool", inline)
    app.dependency_overrides[get_database] = override_database
    app.dependency_overrides[extractor_routes.get_extraction_service] = override_service
    yield ASGIClient(app), database
    database.close()


def payload(name: str = "estadao", rule: str = RULE) -> dict[str, str]:
    return {
        "name": name,
        "scope_kind": "domain",
        "scope_value": "estadao.com.br",
        "rule_source": rule,
    }


class TestCreate:
    def test_create_returns_201_with_definition(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, _ = harness
        response = client.request("POST", "/api/extractors", json=payload())
        assert response.status_code == 201
        body = response.json()
        assert body["id"] == 1
        assert body["name"] == "estadao"
        assert body["scope_kind"] == "domain"
        assert body["enabled"] is True
        assert body["created_at"]

    def test_invalid_rule_is_422_with_line_detail(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, _ = harness
        response = client.request(
            "POST",
            "/api/extractors",
            json=payload(rule='extract "x" { field a = @self | frobnicate }'),
        )
        assert response.status_code == 422
        assert "line 1" in response.json()["detail"]

    def test_unknown_scope_kind_is_422(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        bad = payload() | {"scope_kind": "galaxy"}
        response = client.request("POST", "/api/extractors", json=bad)
        assert response.status_code == 422

    def test_duplicate_name_is_409(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        assert client.request("POST", "/api/extractors", json=payload()).status_code == 201
        assert client.request("POST", "/api/extractors", json=payload()).status_code == 409


class TestReadUpdateDelete:
    def test_list_and_get(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        client.request("POST", "/api/extractors", json=payload())
        listing = client.request("GET", "/api/extractors")
        assert listing.status_code == 200
        assert [e["name"] for e in listing.json()["extractors"]] == ["estadao"]
        assert client.request("GET", "/api/extractors/1").status_code == 200
        assert client.request("GET", "/api/extractors/404").status_code == 404

    def test_update_selective_fields(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        client.request("POST", "/api/extractors", json=payload())
        response = client.request(
            "PUT", "/api/extractors/1", json={"name": "renamed", "enabled": False}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["name"] == "renamed"
        assert body["enabled"] is False
        assert body["scope_value"] == "estadao.com.br"

    def test_update_error_mapping(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        client.request("POST", "/api/extractors", json=payload("one"))
        client.request("POST", "/api/extractors", json=payload("two"))
        assert client.request("PUT", "/api/extractors/404", json={"name": "x"}).status_code == 404
        assert client.request("PUT", "/api/extractors/2", json={"name": "one"}).status_code == 409
        assert (
            client.request("PUT", "/api/extractors/1", json={"rule_source": "bad"}).status_code
            == 422
        )

    def test_delete(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        client.request("POST", "/api/extractors", json=payload())
        assert client.request("DELETE", "/api/extractors/1").status_code == 204
        assert client.request("GET", "/api/extractors/1").status_code == 404
        assert client.request("DELETE", "/api/extractors/1").status_code == 404


class TestDryRunAndResults:
    def test_dry_run_returns_records_and_coverage(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, database = harness
        client.request("POST", "/api/extractors", json=payload())
        content_id = database.store_scrap("https://estadao.com.br/x", HTML)
        assert content_id is not None
        response = client.request(
            "POST", "/api/extractors/1/test", params={"content_id": content_id}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["records"] == {"title": "A Title"}
        assert body["dropped"] == 0
        assert "field coverage" in body["coverage_report"]
        assert body["rule_hash"]

    def test_dry_run_missing_capture_or_extractor_is_404(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, database = harness
        client.request("POST", "/api/extractors", json=payload())
        assert (
            client.request("POST", "/api/extractors/1/test", params={"content_id": 999}).status_code
            == 404
        )
        content_id = database.store_scrap("https://estadao.com.br/y", HTML)
        assert content_id is not None
        assert (
            client.request(
                "POST", "/api/extractors/404/test", params={"content_id": content_id}
            ).status_code
            == 404
        )

    def test_results_listing_for_capture(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, database = harness
        client.request("POST", "/api/extractors", json=payload())
        content_id = database.store_scrap("https://estadao.com.br/z", HTML)
        assert content_id is not None
        _, results_repo = DatabaseFactory.extractor_repositories(database)
        results_repo.upsert(
            ExtractionResult(
                scrap_id=content_id,
                extractor_id=1,
                rule_hash="h",
                records={"title": "A Title"},
                errors=[],
                dropped=0,
            )
        )
        response = client.request("GET", "/api/extractions", params={"content_id": content_id})
        assert response.status_code == 200
        rows = response.json()["results"]
        assert len(rows) == 1
        assert rows[0]["records"] == {"title": "A Title"}
        assert rows[0]["extractor_id"] == 1

    def test_openapi_exposes_new_paths(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        paths = client.app.openapi()["paths"]
        assert "/api/extractors" in paths
        assert "/api/extractors/{extractor_id}" in paths
        assert "/api/extractors/{extractor_id}/test" in paths
        assert "/api/extractions" in paths
