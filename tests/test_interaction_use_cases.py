from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.application.interaction_use_cases import (
    InteractionConflict,
    InteractionExpired,
    cancel_interaction,
    resolve_interaction,
    start_interaction,
)
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState
from src.domain.interaction_session import InteractionState
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.interaction_client import ProvisionedInteraction

URL = "https://example.com/challenge"
NOW = datetime(2026, 8, 6, 18, 0, tzinfo=UTC)


@pytest.fixture
def database(new_database: Callable[[], PostgresDB], tmp_path: Path) -> PostgresDB:
    db = new_database()
    yield db
    db.close()


def awaiting_human(database: PostgresDB, state: CaptureState = CaptureState.AWAITING_HUMAN) -> int:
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


def gateway() -> MagicMock:
    service = MagicMock()
    service.start.return_value = ProvisionedInteraction(
        session_id="session-1",
        viewer_url="http://127.0.0.1:6080/vnc.html?token=viewer-secret",
        expires_at=NOW + timedelta(minutes=10),
    )
    return service


def test_start_interaction_returns_one_time_viewer_url_but_does_not_persist_it(
    database: PostgresDB,
) -> None:
    capture_id = awaiting_human(database)
    service = gateway()

    result = start_interaction(
        capture_id,
        database=database,
        gateway=service,
        ttl_seconds=600,
        now=lambda: NOW,
        session_id_factory=lambda: "session-1",
    )

    assert result.session.state is InteractionState.ACTIVE
    assert "viewer-secret" in result.viewer_url
    assert "viewer-secret" not in repr(database.get_interaction_session("session-1"))
    service.start.assert_called_once_with("session-1", URL, ttl_seconds=600)


def test_start_interaction_migrates_legacy_challenge_state(database: PostgresDB) -> None:
    capture_id = awaiting_human(database, CaptureState.CHALLENGE)

    start_interaction(
        capture_id,
        database=database,
        gateway=gateway(),
        ttl_seconds=600,
        now=lambda: NOW,
        session_id_factory=lambda: "session-1",
    )

    capture = database.get_capture(capture_id)
    assert capture is not None and capture.state is CaptureState.AWAITING_HUMAN


def test_start_interaction_rejects_parallel_open_session(database: PostgresDB) -> None:
    capture_id = awaiting_human(database)
    service = gateway()
    arguments = {
        "database": database,
        "gateway": service,
        "ttl_seconds": 600,
        "now": lambda: NOW,
    }
    start_interaction(capture_id, **arguments, session_id_factory=lambda: "session-1")

    with pytest.raises(InteractionConflict, match="already has an active"):
        start_interaction(capture_id, **arguments, session_id_factory=lambda: "session-2")

    assert service.start.call_count == 1


def test_start_interaction_failure_is_sanitized_and_session_is_closed(
    database: PostgresDB,
) -> None:
    capture_id = awaiting_human(database)
    service = gateway()
    service.start.side_effect = RuntimeError("secret-token=do-not-leak")

    with pytest.raises(RuntimeError, match="Unable to provision interaction session") as error:
        start_interaction(
            capture_id,
            database=database,
            gateway=service,
            ttl_seconds=600,
            now=lambda: NOW,
            session_id_factory=lambda: "session-1",
        )

    assert "do-not-leak" not in str(error.value)
    session = database.get_interaction_session("session-1")
    capture = database.get_capture(capture_id)
    assert session is not None and session.state is InteractionState.FAILED
    assert capture is not None and capture.state is CaptureState.AWAITING_HUMAN
    service.close.assert_called_once_with("session-1")


def _start(database: PostgresDB, service: MagicMock) -> int:
    capture_id = awaiting_human(database)
    start_interaction(
        capture_id,
        database=database,
        gateway=service,
        ttl_seconds=600,
        now=lambda: NOW,
        session_id_factory=lambda: "session-1",
    )
    return capture_id


def test_resolve_interaction_imports_what_the_operator_sees(database: PostgresDB) -> None:
    """The operator's decision is authoritative; residual markers are not.

    Cloudflare leaves its challenge script in the DOM after clearing, so
    re-classifying the page here reported a challenge that was no longer there
    and made the import impossible on exactly the sites this flow exists for.
    The human looked at the rendered page and chose to import it.
    """
    service = gateway()
    capture_id = _start(database, service)
    service.snapshot.return_value = CaptureObservation(
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        requested_url=URL,
        final_url=URL,
        title="Cleared page",
        content="<html><body><h1>The real document</h1></body></html>",
        error_code="challenge_detected",
        message="Residual challenge markers.",
    )

    result = resolve_interaction("session-1", database=database, gateway=service, now=lambda: NOW)

    assert result.content_id is not None
    assert result.session.state is InteractionState.RESOLVED
    capture = database.get_capture(capture_id)
    # CAPTURED, not READY: the extraction worker advances it from there.
    assert capture is not None and capture.state is CaptureState.CAPTURED
    stored = database.get_html_content(result.content_id)
    assert stored is not None and "The real document" in stored


def test_resolve_interaction_imports_content_and_closes_browser(database: PostgresDB) -> None:
    service = gateway()
    capture_id = _start(database, service)
    service.snapshot.return_value = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=URL,
        final_url="https://example.com/article",
        title="Article",
        elapsed_seconds=4.0,
        content_sha256="a" * 64,
        content="<main>Article</main>",
    )

    result = resolve_interaction("session-1", database=database, gateway=service, now=lambda: NOW)

    assert result.session.state is InteractionState.RESOLVED
    assert result.capture.id == capture_id
    assert result.capture.state is CaptureState.CAPTURED
    assert result.content_id is not None
    service.close.assert_called_once_with("session-1")


def test_resolve_expired_interaction_never_snapshots_browser(database: PostgresDB) -> None:
    service = gateway()
    capture_id = _start(database, service)

    with pytest.raises(InteractionExpired, match="expired"):
        resolve_interaction(
            "session-1",
            database=database,
            gateway=service,
            now=lambda: NOW + timedelta(minutes=11),
        )

    session = database.get_interaction_session("session-1")
    capture = database.get_capture(capture_id)
    assert session is not None and session.state is InteractionState.EXPIRED
    assert capture is not None and capture.state is CaptureState.FAILED
    service.snapshot.assert_not_called()
    service.close.assert_called_once_with("session-1")


def test_cancel_interaction_closes_browser_and_capture(database: PostgresDB) -> None:
    service = gateway()
    capture_id = _start(database, service)

    session = cancel_interaction("session-1", database=database, gateway=service)

    capture = database.get_capture(capture_id)
    assert session.state is InteractionState.CANCELLED
    assert capture is not None and capture.state is CaptureState.FAILED
    service.close.assert_called_once_with("session-1")
