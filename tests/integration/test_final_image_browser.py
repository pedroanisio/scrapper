"""Deterministic controls executed inside the final hardened capture image."""

from __future__ import annotations

import os
import threading
import time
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
    capture_with_deadline,
)
from src.services.network_policy import UnsafeDestination

pytestmark = pytest.mark.skipif(
    os.getenv("SCRAPPER_FINAL_IMAGE_TESTS") != "1",
    reason="requires the hardened capture-test image",
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "browser"


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        if self.path == "/redirect-private":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data")
            self.end_headers()
            return
        fixture = {
            "/success": "success.html",
            "/challenge": "challenge.html",
        }.get(self.path)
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
    """Allow only the deterministic local origin; reject its private redirect target."""

    def validate(self, url: str) -> None:
        if urlsplit(url).hostname != "127.0.0.1":
            raise UnsafeDestination(url, "fixture policy rejected non-loopback destination")


def capture_fixture(url: str) -> CaptureObservation:
    return capture_page(
        url,
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        policy=FixturePolicy(),  # type: ignore[arg-type]
    )


def test_final_image_renders_javascript_success(fixture_base_url: str) -> None:
    observation = capture_fixture(f"{fixture_base_url}/success")

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.title == "Deterministic rendered success"
    assert observation.content is not None
    assert "Rendered by JavaScript" in observation.content


def test_final_image_classifies_static_challenge(fixture_base_url: str) -> None:
    observation = capture_fixture(f"{fixture_base_url}/challenge")

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
    assert observation.content is None
    assert observation.error_code == "challenge_detected"


def test_final_image_blocks_redirect_to_private_destination(fixture_base_url: str) -> None:
    observation = capture_fixture(f"{fixture_base_url}/redirect-private")

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.final_url == "http://169.254.169.254/latest/meta-data"


def _slow_worker(url: str, _config: CaptureConfig) -> CaptureObservation:
    time.sleep(5)
    return CaptureObservation(outcome=CaptureOutcome.CAPTURED, requested_url=url)


def test_final_image_enforces_hard_process_deadline() -> None:
    started = time.monotonic()

    observation = capture_with_deadline(
        "https://fixture.invalid/slow",
        CaptureConfig(),
        deadline_seconds=0.2,
        worker=_slow_worker,
    )

    assert observation.outcome is CaptureOutcome.DEADLINE_EXCEEDED
    assert time.monotonic() - started < 2
