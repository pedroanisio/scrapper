import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI

import src.api.interaction_routes as interaction_routes
from src.api.interaction_routes import get_interaction_database, get_interaction_gateway
from src.app import create_app
from src.config import Settings
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState
from src.domain.interaction_session import InteractionState
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.interaction_client import ProvisionedInteraction

NOW = datetime(2026, 8, 6, 18, 0, tzinfo=UTC)
URL = "https://example.com/challenge"


class ASGIClient:
    def __init__(self, app: FastAPI) -> None:
        self.app = app

    def request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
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
def interaction_api(
    new_database: Callable[[], PostgresDB], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ASGIClient, PostgresDB, MagicMock, dict[str, str]]:
    database = new_database()
    gateway = MagicMock()
    gateway.start.side_effect = lambda session_id, _url, **_options: ProvisionedInteraction(
        session_id=session_id,
        viewer_url="http://127.0.0.1:6080/vnc.html?token=viewer-token",
        expires_at=NOW + timedelta(minutes=10),
    )
    application = create_app(
        Settings(interaction_operator_token="fixture-operator-token", _env_file=None)
    )

    async def database_dependency() -> PostgresDB:
        return database

    async def gateway_dependency() -> MagicMock:
        return gateway

    async def inline(function: Any, *args: object, **kwargs: object) -> Any:
        return function(*args, **kwargs)

    application.dependency_overrides[get_interaction_database] = database_dependency
    application.dependency_overrides[get_interaction_gateway] = gateway_dependency
    monkeypatch.setattr(interaction_routes, "run_in_threadpool", inline)
    client = ASGIClient(application)
    headers = {"X-Interaction-Token": "fixture-operator-token"}
    yield client, database, gateway, headers
    database.close()


def challenged_capture(
    database: PostgresDB, state: CaptureState = CaptureState.AWAITING_HUMAN
) -> int:
    capture = database.create_capture(URL)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    database.transition_capture(
        capture.id,
        state,
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        error_code="challenge_detected",
        message="An anti-bot challenge blocked capture.",
    )
    return capture.id


def test_interaction_api_requires_operator_token(interaction_api: tuple) -> None:
    client, database, gateway, _headers = interaction_api
    capture_id = challenged_capture(database)

    response = client.post(f"/api/captures/{capture_id}/interaction-sessions")

    assert response.status_code == 401
    gateway.start.assert_not_called()


def test_interaction_api_starts_session_and_returns_viewer_url_once(
    interaction_api: tuple,
) -> None:
    client, database, _gateway, headers = interaction_api
    capture_id = challenged_capture(database)

    started = client.post(f"/api/captures/{capture_id}/interaction-sessions", headers=headers)
    status = client.get(
        f"/api/interaction-sessions/{started.json()['session_id']}", headers=headers
    )

    assert started.status_code == 201
    assert started.json()["state"] == "active"
    assert started.json()["viewer_url"].endswith("token=viewer-token")
    assert status.status_code == 200
    assert status.json()["state"] == "active"
    assert "viewer_url" not in status.json()


def test_interaction_api_rejects_non_challenged_capture(interaction_api: tuple) -> None:
    client, database, gateway, headers = interaction_api
    capture = database.create_capture("https://example.com/queued")

    response = client.post(f"/api/captures/{capture.id}/interaction-sessions", headers=headers)

    assert response.status_code == 409
    gateway.start.assert_not_called()


def test_interaction_api_reports_retryable_challenge_without_closing_session(
    interaction_api: tuple,
) -> None:
    """409 is reserved for a challenge page with no body to import.

    A page that merely retains residual challenge markers alongside real content
    is imported on the operator's authority; only an empty challenge body keeps
    the session open for another attempt.
    """
    client, database, gateway, headers = interaction_api
    capture_id = challenged_capture(database)
    started = client.post(
        f"/api/captures/{capture_id}/interaction-sessions", headers=headers
    ).json()
    gateway.snapshot.return_value = CaptureObservation(
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        requested_url=URL,
        final_url=URL,
        error_code="challenge_detected",
        message="Challenge remains.",
    )

    response = client.post(
        f"/api/interaction-sessions/{started['session_id']}/resolve", headers=headers
    )

    assert response.status_code == 409
    session = database.get_interaction_session(started["session_id"])
    assert session is not None and session.state is InteractionState.ACTIVE
    gateway.close.assert_not_called()


def test_interaction_api_resolves_into_normal_capture_pipeline(interaction_api: tuple) -> None:
    client, database, gateway, headers = interaction_api
    capture_id = challenged_capture(database)
    session_id = client.post(
        f"/api/captures/{capture_id}/interaction-sessions", headers=headers
    ).json()["session_id"]
    gateway.snapshot.return_value = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=URL,
        final_url="https://example.com/article",
        title="Article",
        elapsed_seconds=4.0,
        content_sha256="a" * 64,
        content="<main>Article</main>",
    )

    response = client.post(f"/api/interaction-sessions/{session_id}/resolve", headers=headers)

    assert response.status_code == 200
    assert response.json()["session"]["state"] == "resolved"
    assert response.json()["capture"]["state"] == "captured"
    assert response.json()["content_id"] > 0
    assert database.list_pending_outbox_events(10)[-1].topic == "scrape_queue"


def test_interaction_api_cancels_active_session(interaction_api: tuple) -> None:
    client, database, _gateway, headers = interaction_api
    capture_id = challenged_capture(database)
    session_id = client.post(
        f"/api/captures/{capture_id}/interaction-sessions", headers=headers
    ).json()["session_id"]

    response = client.delete(f"/api/interaction-sessions/{session_id}", headers=headers)

    assert response.status_code == 200
    assert response.json()["state"] == "cancelled"
    capture = database.get_capture(capture_id)
    assert capture is not None and capture.state is CaptureState.FAILED


def test_openapi_exposes_authenticated_interaction_lifecycle(interaction_api: tuple) -> None:
    client, _database, _gateway, _headers = interaction_api

    document = client.get("/openapi.json").json()

    assert "/api/captures/{capture_id}/interaction-sessions" in document["paths"]
    assert "/api/interaction-sessions/{session_id}" in document["paths"]
    assert "/api/interaction-sessions/{session_id}/resolve" in document["paths"]
    start = document["paths"]["/api/captures/{capture_id}/interaction-sessions"]["post"]
    assert any(parameter["name"] == "X-Interaction-Token" for parameter in start["parameters"])
