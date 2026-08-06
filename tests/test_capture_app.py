import asyncio
import hashlib
from unittest.mock import MagicMock

import httpx
import pytest

from src.capture_app import create_capture_app
from src.config import Settings
from src.services.capture import CaptureObservation, CaptureOutcome


def request(app, method: str, path: str, **kwargs: object) -> httpx.Response:
    async def send() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(send())


def test_capture_service_exposes_health_without_external_dependencies() -> None:
    app = create_capture_app(Settings(app_version="2.2.0", _env_file=None))

    response = request(app, "GET", "/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "2.2.0"}


def test_capture_service_returns_complete_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    content = "<main>Rendered</main>"
    capture = MagicMock(
        return_value=CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://example.com/",
            final_url="https://www.example.com/",
            title="Example",
            elapsed_seconds=0.5,
            content_sha256=hashlib.sha256(content.encode()).hexdigest(),
            content=content,
            unresolved_resources=("https://dead.example/asset.js",),
        )
    )
    monkeypatch.setattr("src.capture_app.capture_with_fallback", capture)
    settings = Settings(
        browser_capture_timeout=37,
        browser_page_load_timeout=12,
        navigation_retries=2,
        navigation_retry_delay=0.1,
        _env_file=None,
    )
    app = create_capture_app(settings)

    response = request(app, "POST", "/capture", json={"url": "https://example.com"})

    assert response.status_code == 200
    assert response.json()["outcome"] == "captured"
    assert response.json()["content"] == content
    assert response.json()["unresolved_resources"] == ["https://dead.example/asset.js"]
    assert capture.call_args.kwargs["deadline_seconds"] == 37
    config = capture.call_args.args[1]
    assert config.page_load_timeout == 12
    assert config.navigation_retries == 2


def test_capture_service_reports_the_dual_track_engine_and_attempt_trail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.services.capture_engines import CaptureEngine, EngineAttempt

    capture = MagicMock(
        return_value=CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://example.com/",
            final_url="https://example.com/",
            content="<main>ok</main>",
            engine=CaptureEngine.PLAYWRIGHT,
            attempts=(
                EngineAttempt(
                    engine=CaptureEngine.SELENIUM,
                    outcome=CaptureOutcome.NAVIGATION_FAILED,
                    error_code="navigation_failed",
                    elapsed_seconds=1.5,
                ),
                EngineAttempt(
                    engine=CaptureEngine.PLAYWRIGHT,
                    outcome=CaptureOutcome.CAPTURED,
                    error_code=None,
                    elapsed_seconds=2.0,
                ),
            ),
        )
    )
    monkeypatch.setattr("src.capture_app.capture_with_fallback", capture)
    app = create_capture_app(Settings(capture_engine_track="playwright", _env_file=None))

    response = request(app, "POST", "/capture", json={"url": "https://example.com"})

    payload = response.json()
    assert response.status_code == 200
    assert payload["engine"] == "playwright"
    assert [attempt["engine"] for attempt in payload["attempts"]] == ["selenium", "playwright"]
    assert payload["attempts"][0]["error_code"] == "navigation_failed"
    assert [str(engine) for engine in capture.call_args.kwargs["engines"]] == [
        "playwright",
        "selenium",
    ]


def test_capture_service_validates_public_request_shape() -> None:
    app = create_capture_app(Settings(_env_file=None))

    response = request(app, "POST", "/capture", json={"url": "not-a-url"})

    assert response.status_code == 422
