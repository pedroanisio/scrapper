"""Shared capture-and-store use case consumed by both the REST API and MCP server."""

from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.application.capture_use_cases import CaptureAndStoreResult, capture_and_store
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState
from src.services.capture import CaptureObservation, CaptureOutcome

URL = "https://example.com/article"


@pytest.fixture
def database(new_database: Callable[[], PostgresDB], tmp_path: Path) -> PostgresDB:
    db = new_database()
    yield db
    db.close()


def _captured(
    content: str = "<h1>Body</h1>",
    *,
    unresolved_resources: tuple[str, ...] = (),
) -> CaptureObservation:
    import hashlib

    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=URL,
        final_url=URL,
        title="Example",
        elapsed_seconds=0.5,
        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
        content=content,
        unresolved_resources=unresolved_resources,
    )


def test_successful_capture_stores_content_and_reaches_ready(database: PostgresDB) -> None:
    gateway = MagicMock()
    gateway.capture.return_value = _captured(
        unresolved_resources=("https://dead.example/tracker.js",)
    )

    result = capture_and_store(URL, database=database, gateway=gateway)

    assert isinstance(result, CaptureAndStoreResult)
    assert result.content_id is not None
    assert result.duplicate is False
    assert result.capture.state is CaptureState.CAPTURED
    assert result.capture.unresolved_resources == ("https://dead.example/tracker.js",)
    assert result.observation.outcome is CaptureOutcome.CAPTURED
    gateway.capture.assert_called_once_with(URL, capture_id=result.capture.id)
    stored = database.get_scrap_by_id(result.content_id)
    assert stored is not None and stored[1] == URL


def test_challenge_outcome_transitions_to_awaiting_human_without_persisting_body(
    database: PostgresDB,
) -> None:
    gateway = MagicMock()
    gateway.capture.return_value = CaptureObservation(
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        requested_url=URL,
        final_url=URL,
        title="Just a moment",
        elapsed_seconds=1.0,
        content_sha256="abc",
        error_code="challenge_detected",
        message="An anti-bot challenge blocked capture.",
        unresolved_resources=("https://dead.example/challenge.js",),
    )

    result = capture_and_store(URL, database=database, gateway=gateway)

    assert result.content_id is None
    assert result.duplicate is False
    assert result.capture.state is CaptureState.AWAITING_HUMAN
    assert result.capture.error_code == "challenge_detected"
    assert result.capture.unresolved_resources == ("https://dead.example/challenge.js",)
    assert result.observation.content is None


def test_navigation_failure_transitions_to_failed_state(database: PostgresDB) -> None:
    gateway = MagicMock()
    gateway.capture.return_value = CaptureObservation(
        outcome=CaptureOutcome.NAVIGATION_FAILED,
        requested_url=URL,
        error_code="navigation_failed",
        message="unreachable",
        http_status=503,
        etag='"unavailable"',
    )

    result = capture_and_store(URL, database=database, gateway=gateway)

    assert result.content_id is None
    assert result.capture.state is CaptureState.FAILED
    assert result.capture.http_status == 503
    assert result.capture.etag == '"unavailable"'


def test_duplicate_content_is_reported_not_stored_twice(database: PostgresDB) -> None:
    gateway = MagicMock()
    gateway.capture.return_value = _captured()

    first = capture_and_store(URL, database=database, gateway=gateway)
    second = capture_and_store(URL, database=database, gateway=gateway)

    assert first.duplicate is False
    assert second.duplicate is True
    assert second.content_id is None
    assert second.capture.state is CaptureState.FAILED
    assert second.capture.error_code == "duplicate_content"
