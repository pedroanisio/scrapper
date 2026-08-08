"""Tests for the refetch schedule management API."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import schedule_routes
from src.api.routes import get_database
from src.api.schedule_routes import router as schedule_router
from src.db.postgres_db import PostgresDB
from src.db.schedule_repositories import ensure_schedule_schema

URL = "https://www.estadao.com.br"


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

    def patch(self, path: str, **kwargs: object) -> httpx.Response:
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: object) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)


@pytest.fixture
def client(
    new_database: Callable[[], PostgresDB], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ASGIClient]:
    database = new_database()
    ensure_schedule_schema(database)

    application = FastAPI()
    application.include_router(schedule_router, prefix="/api")
    repository = schedule_routes.get_schedule_repository(database)

    async def inline(function: object, *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)  # type: ignore[operator]

    async def override() -> PostgresDB:
        return database

    async def override_repository() -> object:
        return repository

    monkeypatch.setattr(schedule_routes, "run_in_threadpool", inline)
    application.dependency_overrides[get_database] = override
    application.dependency_overrides[schedule_routes.get_schedule_repository] = override_repository
    yield ASGIClient(application)
    database.close()


class TestCreateSchedule:
    def test_creates_a_two_hourly_schedule(self, client: TestClient) -> None:
        response = client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"})

        assert response.status_code == 201
        body = response.json()
        assert body["url"] == URL
        assert body["cron"] == "0 */2 * * *"
        assert body["enabled"] is True
        assert body["next_run_at"] is not None
        assert body["last_run_at"] is None
        assert body["id"] > 0

    def test_rejects_a_malformed_cron(self, client: TestClient) -> None:
        response = client.post("/api/schedules", json={"url": URL, "cron": "not a cron"})
        assert response.status_code == 422
        assert "cron" in response.text.lower()

    def test_rejects_an_out_of_range_cron_field(self, client: TestClient) -> None:
        response = client.post("/api/schedules", json={"url": URL, "cron": "0 99 * * *"})
        assert response.status_code == 422

    def test_rejects_a_non_http_url(self, client: TestClient) -> None:
        response = client.post(
            "/api/schedules", json={"url": "ftp://example.com", "cron": "0 */2 * * *"}
        )
        assert response.status_code == 422

    def test_rejects_a_duplicate_url_and_cadence(self, client: TestClient) -> None:
        payload = {"url": URL, "cron": "0 */2 * * *"}
        assert client.post("/api/schedules", json=payload).status_code == 201
        conflict = client.post("/api/schedules", json=payload)
        assert conflict.status_code == 409

    def test_allows_two_cadences_for_one_url(self, client: TestClient) -> None:
        assert (
            client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"}).status_code
            == 201
        )
        assert (
            client.post("/api/schedules", json={"url": URL, "cron": "*/15 * * * *"}).status_code
            == 201
        )


class TestListAndGet:
    def test_lists_schedules(self, client: TestClient) -> None:
        client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"})
        response = client.get("/api/schedules")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert body["schedules"][0]["url"] == URL

    def test_lists_empty_when_nothing_scheduled(self, client: TestClient) -> None:
        body = client.get("/api/schedules").json()
        assert body["total"] == 0
        assert body["schedules"] == []

    def test_gets_one_schedule(self, client: TestClient) -> None:
        created = client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"}).json()
        response = client.get(f"/api/schedules/{created['id']}")
        assert response.status_code == 200
        assert response.json()["id"] == created["id"]

    def test_missing_schedule_is_404(self, client: TestClient) -> None:
        assert client.get("/api/schedules/4242").status_code == 404


class TestUpdateSchedule:
    def test_retargets_the_cadence(self, client: TestClient) -> None:
        created = client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"}).json()
        response = client.patch(f"/api/schedules/{created['id']}", json={"cron": "*/15 * * * *"})
        assert response.status_code == 200
        assert response.json()["cron"] == "*/15 * * * *"

    def test_pauses_and_resumes(self, client: TestClient) -> None:
        created = client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"}).json()

        paused = client.patch(f"/api/schedules/{created['id']}", json={"enabled": False}).json()
        assert paused["enabled"] is False
        assert paused["next_run_at"] is None

        resumed = client.patch(f"/api/schedules/{created['id']}", json={"enabled": True}).json()
        assert resumed["enabled"] is True
        assert resumed["next_run_at"] is not None

    def test_rejects_a_malformed_cron_on_update(self, client: TestClient) -> None:
        created = client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"}).json()
        response = client.patch(f"/api/schedules/{created['id']}", json={"cron": "* * *"})
        assert response.status_code == 422

    def test_updating_a_missing_schedule_is_404(self, client: TestClient) -> None:
        assert client.patch("/api/schedules/4242", json={"enabled": False}).status_code == 404

    def test_empty_update_is_a_no_op(self, client: TestClient) -> None:
        created = client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"}).json()
        response = client.patch(f"/api/schedules/{created['id']}", json={})
        assert response.status_code == 200
        assert response.json()["cron"] == "0 */2 * * *"


class TestDeleteSchedule:
    def test_deletes_a_schedule(self, client: TestClient) -> None:
        created = client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"}).json()
        assert client.delete(f"/api/schedules/{created['id']}").status_code == 204
        assert client.get(f"/api/schedules/{created['id']}").status_code == 404

    def test_deleting_a_missing_schedule_is_404(self, client: TestClient) -> None:
        assert client.delete("/api/schedules/4242").status_code == 404


class TestRunHistory:
    def test_lists_runs_for_a_schedule(self, client: TestClient) -> None:
        created = client.post("/api/schedules", json={"url": URL, "cron": "0 */2 * * *"}).json()
        response = client.get(f"/api/schedules/{created['id']}/runs")
        assert response.status_code == 200
        assert response.json()["runs"] == []

    def test_run_history_for_a_missing_schedule_is_404(self, client: TestClient) -> None:
        assert client.get("/api/schedules/4242/runs").status_code == 404
