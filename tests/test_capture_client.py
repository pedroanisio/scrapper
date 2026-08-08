import hashlib
import io
import json
import urllib.error
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from src.application.capture_use_cases import capture_and_store
from src.db.postgres_db import PostgresDB
from src.services.capture import CaptureConfig, CaptureObservation, CaptureOutcome
from src.services.capture_client import HttpCaptureGateway, HttpValidators, LocalCaptureGateway


class FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def read(self) -> bytes:
        return json.dumps(self.payload).encode()

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_error: object) -> None:
        return None


def test_local_capture_gateway_preserves_the_hard_process_deadline() -> None:
    capture = MagicMock(
        return_value=CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://example.com/",
            content="<main>ok</main>",
        )
    )
    config = CaptureConfig(page_load_timeout=12, navigation_retries=2, retry_delay=0.1)
    gateway = LocalCaptureGateway(config, deadline_seconds=37, capture=capture)

    observation = gateway.capture("https://example.com/")

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert capture.call_args.args == ("https://example.com/", config)
    assert capture.call_args.kwargs["deadline_seconds"] == 37


def test_local_capture_gateway_passes_the_configured_dual_track_engine_order() -> None:
    capture = MagicMock(
        return_value=CaptureObservation(
            outcome=CaptureOutcome.CAPTURED, requested_url="https://example.com/"
        )
    )
    gateway = LocalCaptureGateway(
        CaptureConfig(),
        deadline_seconds=37,
        engine_track="playwright",
        capture=capture,
    )

    gateway.capture("https://example.com/")

    assert [str(engine) for engine in capture.call_args.kwargs["engines"]] == [
        "playwright",
        "selenium",
    ]


def test_http_capture_gateway_preserves_engine_provenance_across_the_wire() -> None:
    opener = MagicMock(
        return_value=FakeResponse(
            {
                "outcome": "captured",
                "requested_url": "https://example.com/",
                "final_url": "https://example.com/",
                "content": "<main>ok</main>",
                "engine": "playwright",
                "unresolved_resources": ["https://dead.example/asset.js"],
                "attempts": [
                    {
                        "engine": "selenium",
                        "outcome": "navigation_failed",
                        "error_code": "navigation_failed",
                        "elapsed_seconds": 1.5,
                    },
                    {
                        "engine": "playwright",
                        "outcome": "captured",
                        "error_code": None,
                        "elapsed_seconds": 2.0,
                    },
                ],
            }
        )
    )
    gateway = HttpCaptureGateway("http://capture:5010", request_timeout=95, opener=opener)

    observation = gateway.capture("https://example.com/")

    assert observation.engine == "playwright"
    assert observation.unresolved_resources == ("https://dead.example/asset.js",)
    assert [str(attempt.engine) for attempt in observation.attempts] == [
        "selenium",
        "playwright",
    ]
    assert observation.attempts[0].outcome is CaptureOutcome.NAVIGATION_FAILED


def test_http_capture_gateway_posts_url_and_reconstructs_observation() -> None:
    opener = MagicMock(
        return_value=FakeResponse(
            {
                "outcome": "captured",
                "requested_url": "https://example.com/",
                "final_url": "https://www.example.com/",
                "title": "Example",
                "elapsed_seconds": 0.5,
                "content_sha256": "a" * 64,
                "content": "<main>ok</main>",
                "error_code": None,
                "message": None,
            }
        )
    )
    gateway = HttpCaptureGateway("http://capture:5010", request_timeout=95, opener=opener)

    observation = gateway.capture("https://example.com/")

    request = opener.call_args.args[0]
    assert request.full_url == "http://capture:5010/capture"
    assert request.method == "POST"
    assert json.loads(request.data) == {"url": "https://example.com/"}
    assert opener.call_args.kwargs["timeout"] == 95
    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.content == "<main>ok</main>"


def test_capture_gateways_round_trip_conditional_validators() -> None:
    capture = MagicMock(
        return_value=CaptureObservation(
            outcome=CaptureOutcome.NOT_MODIFIED,
            requested_url="https://example.com/",
            http_status=304,
            etag='"edition-7"',
        )
    )
    validators = HttpValidators(etag='"edition-7"', last_modified="Wed, 21 Oct 2015 07:28:00 GMT")
    local = LocalCaptureGateway(CaptureConfig(), deadline_seconds=37, capture=capture)

    local_observation = local.capture("https://example.com/", validators=validators)

    assert local_observation.outcome is CaptureOutcome.NOT_MODIFIED
    assert capture.call_args.args[1].conditional_headers == (
        ("If-None-Match", '"edition-7"'),
        ("If-Modified-Since", "Wed, 21 Oct 2015 07:28:00 GMT"),
    )

    opener = MagicMock(
        return_value=FakeResponse(
            {
                "outcome": "not_modified",
                "requested_url": "https://example.com/",
                "http_status": 304,
                "etag": '"edition-7"',
                "last_modified": "Wed, 21 Oct 2015 07:28:00 GMT",
            }
        )
    )
    remote = HttpCaptureGateway("http://capture:5010", request_timeout=95, opener=opener)
    remote_observation = remote.capture(
        "https://example.com/", validators=validators, capture_id=37
    )

    assert json.loads(opener.call_args.args[0].data) == {
        "url": "https://example.com/",
        "etag": '"edition-7"',
        "last_modified": "Wed, 21 Oct 2015 07:28:00 GMT",
        "capture_id": 37,
    }
    assert remote_observation.http_status == 304
    assert remote_observation.etag == '"edition-7"'


def test_http_capture_evidence_survives_gateway_and_persistence(
    new_database: Callable[[], PostgresDB], tmp_path: Path
) -> None:
    content = "<main>ok</main>"
    dead_resource = "https://dead.example/asset.js"
    gateway = HttpCaptureGateway(
        "http://capture:5010",
        request_timeout=95,
        opener=MagicMock(
            return_value=FakeResponse(
                {
                    "outcome": "captured",
                    "requested_url": "https://example.com/",
                    "final_url": "https://example.com/",
                    "content": content,
                    "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                    "engine": "playwright",
                    "attempts": [
                        {
                            "engine": "playwright",
                            "outcome": "captured",
                            "error_code": None,
                            "elapsed_seconds": 0.5,
                        }
                    ],
                    "unresolved_resources": [dead_resource],
                }
            )
        ),
    )
    database = new_database()

    result = capture_and_store("https://example.com/", database=database, gateway=gateway)
    persisted = database.get_capture(result.capture.id)
    database.close()

    assert persisted is not None
    assert persisted.unresolved_resources == (dead_resource,)
    assert [str(attempt.engine) for attempt in result.observation.attempts] == ["playwright"]


def test_http_capture_gateway_sanitizes_unreachable_service() -> None:
    opener = MagicMock(side_effect=urllib.error.URLError("credential=secret"))
    gateway = HttpCaptureGateway("http://capture:5010", request_timeout=95, opener=opener)

    observation = gateway.capture("https://example.com/")

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.error_code == "capture_service_unavailable"
    assert observation.message == "The isolated capture service is unavailable."
    assert "secret" not in repr(observation)


def test_http_capture_gateway_rejects_invalid_service_payload() -> None:
    gateway = HttpCaptureGateway(
        "http://capture:5010",
        request_timeout=95,
        opener=MagicMock(return_value=FakeResponse({"outcome": "not-real"})),
    )

    observation = gateway.capture("https://example.com/")

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.error_code == "invalid_capture_response"


def test_http_capture_gateway_sanitizes_http_errors() -> None:
    error = urllib.error.HTTPError(
        "http://capture:5010/capture",
        500,
        "credential=secret",
        {},  # type: ignore[arg-type]
        io.BytesIO(b'{"detail":"secret"}'),
    )
    gateway = HttpCaptureGateway(
        "http://capture:5010", request_timeout=95, opener=MagicMock(side_effect=error)
    )

    observation = gateway.capture("https://example.com/")

    assert observation.error_code == "capture_service_unavailable"
    assert "secret" not in repr(observation)
