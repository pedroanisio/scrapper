import io
import json
import urllib.error
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.services.capture import CaptureOutcome
from src.services.interaction_client import HttpInteractionGateway, InteractionServiceError


class FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def read(self) -> bytes:
        return json.dumps(self.payload).encode()

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_error: object) -> None:
        return None


def test_interaction_client_starts_session_with_internal_auth_and_ttl() -> None:
    opener = MagicMock(
        return_value=FakeResponse(
            {
                "session_id": "session-1",
                "viewer_url": "http://localhost:6080/vnc.html?token=one-time",
                "expires_at": "2026-08-06T18:10:00+00:00",
            }
        )
    )
    gateway = HttpInteractionGateway(
        "http://interaction:5020", service_token="service-secret", opener=opener
    )

    result = gateway.start("session-1", "https://example.com", ttl_seconds=600)

    assert result.session_id == "session-1"
    assert "one-time" in result.viewer_url
    request = opener.call_args.args[0]
    assert request.full_url == "http://interaction:5020/sessions"
    assert request.get_header("Authorization") == "Bearer service-secret"
    assert json.loads(request.data) == {
        "session_id": "session-1",
        "url": "https://example.com",
        "ttl_seconds": 600,
    }


def test_interaction_client_snapshots_sanitized_capture_observation() -> None:
    opener = MagicMock(
        return_value=FakeResponse(
            {
                "outcome": "captured",
                "requested_url": "https://example.com",
                "final_url": "https://example.com/article",
                "title": "Article",
                "elapsed_seconds": 3.0,
                "content_sha256": "a" * 64,
                "content": "<main>Article</main>",
                "error_code": None,
                "message": None,
            }
        )
    )
    gateway = HttpInteractionGateway(
        "http://interaction:5020", service_token="service-secret", opener=opener
    )

    observation = gateway.snapshot("session-1")

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.content == "<main>Article</main>"
    request = opener.call_args.args[0]
    assert request.full_url.endswith("/sessions/session-1/snapshot")
    assert request.get_method() == "POST"


def test_interaction_client_close_is_idempotent_at_service_boundary() -> None:
    opener = MagicMock(return_value=FakeResponse({"closed": True}))
    gateway = HttpInteractionGateway(
        "http://interaction:5020", service_token="service-secret", opener=opener
    )

    gateway.close("session-1")

    request = opener.call_args.args[0]
    assert request.get_method() == "DELETE"
    assert request.full_url.endswith("/sessions/session-1")


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError("service-secret"),
        urllib.error.HTTPError(
            "http://interaction:5020/sessions",
            500,
            "service-secret",
            {},
            io.BytesIO(b'{"detail":"service-secret"}'),
        ),
        ValueError("service-secret"),
    ],
)
def test_interaction_client_sanitizes_service_failures(failure: Exception) -> None:
    gateway = HttpInteractionGateway(
        "http://interaction:5020",
        service_token="service-secret",
        opener=MagicMock(side_effect=failure),
    )

    with pytest.raises(InteractionServiceError, match="Interaction service unavailable") as error:
        gateway.start("session-1", "https://example.com", ttl_seconds=600)

    assert "service-secret" not in str(error.value)
