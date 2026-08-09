import asyncio
import hashlib
from unittest.mock import MagicMock

import httpx
import pytest

from src.capture_app import create_capture_app
from src.config import Settings
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.telemetry import current_capture_id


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

    async def run_capture(*args: object, **kwargs: object) -> CaptureObservation:
        return capture(*args, **kwargs)

    app = create_capture_app(settings, capture_runner=run_capture)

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

    async def run_capture(*args: object, **kwargs: object) -> CaptureObservation:
        return capture(*args, **kwargs)

    app = create_capture_app(
        Settings(capture_engine_track="playwright", _env_file=None),
        capture_runner=run_capture,
    )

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


def test_capture_service_round_trips_conditional_request_evidence() -> None:
    runner = MagicMock(
        return_value=CaptureObservation(
            outcome=CaptureOutcome.NOT_MODIFIED,
            requested_url="https://example.com/",
            http_status=304,
            etag='"edition-7"',
            last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
        )
    )

    async def run_capture(*args: object, **kwargs: object) -> CaptureObservation:
        return runner(*args, **kwargs)

    app = create_capture_app(Settings(_env_file=None), capture_runner=run_capture)
    response = request(
        app,
        "POST",
        "/capture",
        json={
            "url": "https://example.com/",
            "etag": '"edition-7"',
            "last_modified": "Wed, 21 Oct 2015 07:28:00 GMT",
        },
    )

    assert response.status_code == 200
    assert response.json()["http_status"] == 304
    assert response.json()["etag"] == '"edition-7"'
    assert runner.call_args.args[1].conditional_headers == (
        ("If-None-Match", '"edition-7"'),
        ("If-Modified-Since", "Wed, 21 Oct 2015 07:28:00 GMT"),
    )


def test_capture_service_scopes_the_runner_to_the_supplied_capture_id() -> None:
    observed: list[int | None] = []

    async def run_capture(*_args: object, **_kwargs: object) -> CaptureObservation:
        observed.append(current_capture_id())
        return CaptureObservation(
            outcome=CaptureOutcome.CAPTURE_FAILED,
            requested_url="https://example.com/",
            error_code="test",
        )

    app = create_capture_app(Settings(_env_file=None), capture_runner=run_capture)

    response = request(
        app,
        "POST",
        "/capture",
        json={"url": "https://example.com/", "capture_id": 37},
    )

    assert response.status_code == 200
    assert observed == [37]


def _concurrency_probe(settings: Settings, *, requests: int) -> tuple[int, list[int]]:
    """Drive `requests` simultaneous captures; return the peak overlap and statuses.

    The runner records how many renders are inside the boundary at once, so the
    assertion is about real observed overlap rather than the semaphore's own
    bookkeeping.
    """
    in_flight = 0
    peak = 0

    async def run_capture(*_args: object, **_kwargs: object) -> CaptureObservation:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            # Yield to the loop so every admitted request overlaps the others;
            # without this the coroutines would serialize by accident and the
            # test would pass even with no limiter.
            await asyncio.sleep(0.02)
        finally:
            in_flight -= 1
        return CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://example.com/",
            content="<main>ok</main>",
        )

    app = create_capture_app(settings, capture_runner=run_capture)

    async def drive() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            responses = await asyncio.gather(
                *(
                    client.post("/capture", json={"url": f"https://example.com/{index}"})
                    for index in range(requests)
                )
            )
        return [response.status_code for response in responses]

    # Bind the statuses first: `peak` must be read *after* the loop has run,
    # and a `return peak, asyncio.run(...)` tuple would evaluate it beforehand.
    statuses = asyncio.run(drive())
    return peak, statuses


def test_capture_service_bounds_simultaneous_renders_to_the_configured_limit() -> None:
    """Chromium is the scarce resource; the service must not launch one per request.

    Without this cap, scaling capture_worker replicas turns queue backpressure
    into fork pressure inside this container (pids_limit/shm), so the limit is
    what makes horizontal scaling of the workers safe.
    """
    peak, statuses = _concurrency_probe(
        Settings(capture_max_concurrency=2, _env_file=None), requests=8
    )

    assert statuses == [200] * 8, "every request must still be served, just not at once"
    assert peak == 2, f"expected at most 2 simultaneous renders, saw {peak}"


def test_capture_service_treats_zero_concurrency_as_unbounded() -> None:
    """Zero disables the cap, matching MAX_CONCURRENT_PER_DOMAIN's convention."""
    peak, statuses = _concurrency_probe(
        Settings(capture_max_concurrency=0, _env_file=None), requests=5
    )

    assert statuses == [200] * 5
    assert peak == 5
