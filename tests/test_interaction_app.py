import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import httpx
from pydantic import SecretStr

from src.config import Settings
from src.interaction_app import create_interaction_app
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.novnc import VisibleSession


class ASGIClient:
    def __init__(self, app: Any) -> None:
        self.app = app

    def request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(send())


def harness() -> tuple[ASGIClient, MagicMock]:
    manager = MagicMock()
    manager.start.return_value = VisibleSession(
        id="session-1",
        requested_url="https://example.com/",
        viewer_url="http://127.0.0.1:6080/vnc.html?token=viewer-token",
        created_at=datetime(2026, 8, 6, 18, 0, tzinfo=UTC),
        expires_at=datetime(2026, 8, 6, 18, 10, tzinfo=UTC),
    )
    manager.snapshot.return_value = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/",
        final_url="https://example.com/article",
        content_sha256="a" * 64,
        content="<main>Article</main>",
    )
    manager.close.return_value = True
    settings = Settings(
        interaction_service_token=SecretStr("service-secret"),
        interaction_session_ttl_seconds=600,
        _env_file=None,
    )
    return ASGIClient(create_interaction_app(settings, manager=manager)), manager


def test_interaction_service_health_is_credential_free() -> None:
    client, _manager = harness()

    response = client.request("GET", "/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_interaction_service_requires_bearer_token_for_session_operations() -> None:
    client, manager = harness()

    response = client.request(
        "POST",
        "/sessions",
        json={"session_id": "session-1", "url": "https://example.com", "ttl_seconds": 600},
    )

    assert response.status_code == 401
    manager.start.assert_not_called()


def test_interaction_service_starts_snapshots_and_closes_visible_session() -> None:
    client, manager = harness()
    headers = {"Authorization": "Bearer service-secret"}

    started = client.request(
        "POST",
        "/sessions",
        headers=headers,
        json={"session_id": "session-1", "url": "https://example.com", "ttl_seconds": 600},
    )
    snapshot = client.request("POST", "/sessions/session-1/snapshot", headers=headers, json={})
    closed = client.request("DELETE", "/sessions/session-1", headers=headers)

    assert started.status_code == 201
    assert started.json()["viewer_url"].endswith("token=viewer-token")
    assert snapshot.status_code == 200
    assert snapshot.json()["content"] == "<main>Article</main>"
    assert closed.json() == {"closed": True, "session_id": "session-1"}
    manager.start.assert_called_once_with("session-1", "https://example.com/", ttl_seconds=600)
    manager.snapshot.assert_called_once_with("session-1")
    manager.close.assert_called_once_with("session-1")


def test_interaction_service_rejects_ttl_above_configured_limit() -> None:
    client, manager = harness()

    response = client.request(
        "POST",
        "/sessions",
        headers={"Authorization": "Bearer service-secret"},
        json={
            "session_id": "session-1",
            "url": "https://example.com",
            "ttl_seconds": 601,
        },
    )

    assert response.status_code == 422
    manager.start.assert_not_called()
