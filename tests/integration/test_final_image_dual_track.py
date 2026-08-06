"""Real-browser controls for dual-track capture inside the hardened image.

The unit suites drive both engines against fakes, which proves the orchestration
contract but not that either browser actually renders. These controls run real
Chromium through *both* engines against the same deterministic fixtures, and
prove the fallback recovers a page the primary engine could not acquire.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from src.services.capture import (
    CaptureConfig,
    CaptureObservation,
    CaptureOutcome,
    capture_page,
)
from src.services.capture_engines import CaptureEngine, capture_with_fallback
from src.services.network_policy import UnsafeDestination
from src.services.playwright_capture import capture_page_playwright

pytestmark = pytest.mark.skipif(
    os.getenv("SCRAPPER_FINAL_IMAGE_TESTS") != "1",
    reason="requires the hardened capture-test image",
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "browser"
CONFIG = CaptureConfig(page_load_timeout=10, navigation_retries=1, retry_delay=0)


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        fixture = {"/success": "success.html", "/challenge": "challenge.html"}.get(self.path)
        if fixture is None:
            self.send_error(404)
            return
        body = (FIXTURES / fixture).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


@pytest.fixture(scope="module")
def fixture_base_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class FixturePolicy:
    """Allow only the deterministic local origin."""

    def validate(self, url: str) -> None:
        if urlsplit(url).hostname != "127.0.0.1":
            raise UnsafeDestination(url, "fixture policy rejected non-loopback destination")


def test_playwright_engine_renders_javascript_in_the_final_image(fixture_base_url: str) -> None:
    observation = capture_page_playwright(
        f"{fixture_base_url}/success",
        CONFIG,
        policy=FixturePolicy(),  # type: ignore[arg-type]
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.title == "Deterministic rendered success"
    assert observation.content is not None
    assert "Rendered by JavaScript" in observation.content


def test_playwright_engine_classifies_challenge_in_the_final_image(fixture_base_url: str) -> None:
    observation = capture_page_playwright(
        f"{fixture_base_url}/challenge",
        CONFIG,
        policy=FixturePolicy(),  # type: ignore[arg-type]
    )

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
    assert observation.content is None


def test_both_engines_agree_on_the_same_rendered_fixture(fixture_base_url: str) -> None:
    """Divergent classification between engines would make fallback unsound."""
    url = f"{fixture_base_url}/success"
    policy = FixturePolicy()

    selenium_observation = capture_page(url, CONFIG, policy=policy)  # type: ignore[arg-type]
    playwright_observation = capture_page_playwright(url, CONFIG, policy=policy)  # type: ignore[arg-type]

    assert selenium_observation.outcome is playwright_observation.outcome is CaptureOutcome.CAPTURED
    assert selenium_observation.title == playwright_observation.title


def _broken_engine(url: str, _config: CaptureConfig) -> CaptureObservation:
    """Stand in for an engine whose browser cannot start at all."""
    raise RuntimeError("simulated engine runtime failure")


def test_fallback_recovers_a_page_the_primary_engine_could_not_capture(
    fixture_base_url: str,
) -> None:
    url = f"{fixture_base_url}/success"
    policy = FixturePolicy()

    observation = capture_with_fallback(
        url,
        CONFIG,
        deadline_seconds=60,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers={
            CaptureEngine.SELENIUM: _broken_engine,
            CaptureEngine.PLAYWRIGHT: lambda target, config: capture_page_playwright(
                target,
                config,
                policy=policy,  # type: ignore[arg-type]
            ),
        },
        runner=lambda target, config, *, deadline_seconds, worker: worker(target, config),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.engine == CaptureEngine.PLAYWRIGHT
    assert observation.content is not None
    assert "Rendered by JavaScript" in observation.content
    assert observation.attempts[0].outcome is CaptureOutcome.CAPTURE_FAILED


def test_fallback_reaches_selenium_when_playwright_is_primary(fixture_base_url: str) -> None:
    url = f"{fixture_base_url}/success"
    policy = FixturePolicy()

    observation = capture_with_fallback(
        url,
        CONFIG,
        deadline_seconds=60,
        engines=(CaptureEngine.PLAYWRIGHT, CaptureEngine.SELENIUM),
        workers={
            CaptureEngine.PLAYWRIGHT: _broken_engine,
            CaptureEngine.SELENIUM: lambda target, config: capture_page(
                target,
                config,
                policy=policy,  # type: ignore[arg-type]
            ),
        },
        runner=lambda target, config, *, deadline_seconds, worker: worker(target, config),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.engine == CaptureEngine.SELENIUM
    assert observation.content is not None
