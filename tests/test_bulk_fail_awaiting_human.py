"""Bulk-failing captures parked on a human challenge.

``AWAITING_HUMAN`` is the one non-terminal state with no automatic escape: a
capture sits there until a person clears the challenge. That is correct for a
page worth rescuing, but a crawl can accumulate dozens of them — one production
crawl parked 35 — and clearing each by hand to let the crawl settle is not a
workflow. This is the bulk escape hatch.

Two properties matter more than the bulk operation itself:

* An open interaction session must be closed with its capture, in the same
  transaction. Failing the capture while leaving the session ``active`` would
  strand the row that the partial unique index uses to block a second session,
  permanently locking the page out of any future attempt.
* The result must stay recoverable. ``FAILED -> CAPTURED`` is a legal edge, so
  a capture failed by mistake can still be requeued; nothing here may destroy
  the stored evidence needed for that.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState
from src.domain.interaction_session import InteractionState

BULK_FAIL_ERROR_CODE = "abandoned_by_operator"


def _park(database: PostgresDB, url: str) -> int:
    """Drive a fresh capture to AWAITING_HUMAN and return its id."""
    capture, _ = database.enqueue_capture(url)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    database.transition_capture(capture.id, CaptureState.AWAITING_HUMAN)
    return capture.id


def test_fails_every_parked_capture(new_database: Callable[[], PostgresDB]) -> None:
    database = new_database()
    try:
        ids = [_park(database, f"https://example.com/{i}") for i in range(3)]

        failed = database.fail_captures_awaiting_human(
            error_code=BULK_FAIL_ERROR_CODE,
            message="Abandoned in bulk from the maintenance desk.",
        )

        assert failed == 3
        for capture_id in ids:
            assert database.get_capture(capture_id).state is CaptureState.FAILED
    finally:
        database.close()


def test_reports_zero_when_nothing_is_parked(new_database: Callable[[], PostgresDB]) -> None:
    database = new_database()
    try:
        assert (
            database.fail_captures_awaiting_human(
                error_code=BULK_FAIL_ERROR_CODE, message="nothing to do"
            )
            == 0
        )
    finally:
        database.close()


def test_leaves_captures_in_other_states_untouched(
    new_database: Callable[[], PostgresDB],
) -> None:
    """A bulk action that reaches beyond its stated scope is a data-loss bug."""
    database = new_database()
    try:
        parked = _park(database, "https://example.com/parked")
        queued, _ = database.enqueue_capture("https://example.com/queued")
        navigating, _ = database.enqueue_capture("https://example.com/navigating")
        database.transition_capture(navigating.id, CaptureState.NAVIGATING)

        assert (
            database.fail_captures_awaiting_human(error_code=BULK_FAIL_ERROR_CODE, message="bulk")
            == 1
        )

        assert database.get_capture(parked).state is CaptureState.FAILED
        assert database.get_capture(queued.id).state is CaptureState.QUEUED
        assert database.get_capture(navigating.id).state is CaptureState.NAVIGATING
    finally:
        database.close()


def test_closes_an_active_session_as_cancelled(
    new_database: Callable[[], PostgresDB],
) -> None:
    """A capture failed with its session left open is permanently unusable.

    A partial unique index allows one open session per capture, so an orphaned
    open row blocks every future interaction attempt on that page.
    """
    database = new_database()
    try:
        capture_id = _park(database, "https://example.com/with-session")
        session = database.create_interaction_session(
            "sess-bulk-1", capture_id, datetime.now(UTC) + timedelta(minutes=30)
        )
        database.transition_interaction_session(session.id, InteractionState.ACTIVE)

        database.fail_captures_awaiting_human(error_code=BULK_FAIL_ERROR_CODE, message="bulk")

        assert database.get_capture(capture_id).state is CaptureState.FAILED
        closed = database.get_interaction_session(session.id)
        assert closed.state is InteractionState.CANCELLED
        assert closed.closed_at is not None
        assert database.get_open_interaction_session(capture_id) is None
    finally:
        database.close()


def test_closes_a_never_started_session_as_failed(
    new_database: Callable[[], PostgresDB],
) -> None:
    """``CANCELLED`` is reachable only from ``ACTIVE``.

    A session still at ``REQUESTED`` never got a browser, so ``FAILED`` is the
    honest terminal state — and the bulk action must not widen the state
    machine to make a nicer-looking one legal.
    """
    database = new_database()
    try:
        capture_id = _park(database, "https://example.com/never-started")
        session = database.create_interaction_session(
            "sess-bulk-3", capture_id, datetime.now(UTC) + timedelta(minutes=30)
        )

        database.fail_captures_awaiting_human(error_code=BULK_FAIL_ERROR_CODE, message="bulk")

        assert database.get_capture(capture_id).state is CaptureState.FAILED
        assert database.get_interaction_session(session.id).state is InteractionState.FAILED
        assert database.get_open_interaction_session(capture_id) is None
    finally:
        database.close()


def test_handles_parked_captures_with_and_without_sessions_together(
    new_database: Callable[[], PostgresDB],
) -> None:
    """The mixed case is the realistic one; neither path may break the other."""
    database = new_database()
    try:
        bare = _park(database, "https://example.com/bare")
        with_session = _park(database, "https://example.com/sessioned")
        database.create_interaction_session(
            "sess-bulk-2", with_session, datetime.now(UTC) + timedelta(minutes=30)
        )

        assert (
            database.fail_captures_awaiting_human(error_code=BULK_FAIL_ERROR_CODE, message="bulk")
            == 2
        )

        assert database.get_capture(bare).state is CaptureState.FAILED
        assert database.get_capture(with_session).state is CaptureState.FAILED
        assert database.get_open_interaction_session(with_session) is None
    finally:
        database.close()


def test_records_the_reason_on_each_failed_capture(
    new_database: Callable[[], PostgresDB],
) -> None:
    """An operator reading the capture later must see why it failed."""
    database = new_database()
    try:
        capture_id = _park(database, "https://example.com/reason")

        database.fail_captures_awaiting_human(
            error_code=BULK_FAIL_ERROR_CODE,
            message="Abandoned in bulk from the maintenance desk.",
        )

        capture = database.get_capture(capture_id)
        assert capture.error_code == BULK_FAIL_ERROR_CODE
        assert "bulk" in (capture.message or "").lower()
    finally:
        database.close()


def test_appends_a_transition_row_for_each_capture(
    new_database: Callable[[], PostgresDB],
) -> None:
    """The audit trail is how a bulk action stays reviewable after the fact."""
    database = new_database()
    try:
        capture_id = _park(database, "https://example.com/audited")

        database.fail_captures_awaiting_human(error_code=BULK_FAIL_ERROR_CODE, message="bulk")

        transitions = database.get_capture_transitions(capture_id)
        last = transitions[-1]
        assert last.from_state is CaptureState.AWAITING_HUMAN
        assert last.to_state is CaptureState.FAILED
        assert last.error_code == BULK_FAIL_ERROR_CODE
    finally:
        database.close()


def test_failed_captures_remain_recoverable(new_database: Callable[[], PostgresDB]) -> None:
    """Reversibility is a requirement, not an accident of the state machine.

    ``FAILED -> CAPTURED`` must stay legal after a bulk fail so a mistaken
    abandonment can be requeued rather than re-crawled from scratch.
    """
    database = new_database()
    try:
        capture_id = _park(database, "https://example.com/recoverable")
        database.fail_captures_awaiting_human(error_code=BULK_FAIL_ERROR_CODE, message="bulk")

        database.transition_capture(capture_id, CaptureState.CAPTURED)

        assert database.get_capture(capture_id).state is CaptureState.CAPTURED
    finally:
        database.close()


def test_one_bad_row_does_not_abort_the_whole_sweep(
    new_database: Callable[[], PostgresDB], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-row isolation, matching reap_expired_sessions."""
    database = new_database()
    try:
        first = _park(database, "https://example.com/a")
        second = _park(database, "https://example.com/b")
        original = database.transition_capture

        def explode(capture_id: int, state: CaptureState, **kwargs: object) -> object:
            if capture_id == first:
                raise RuntimeError("boom")
            return original(capture_id, state, **kwargs)

        monkeypatch.setattr(database, "transition_capture", explode)

        assert (
            database.fail_captures_awaiting_human(error_code=BULK_FAIL_ERROR_CODE, message="bulk")
            == 1
        )
        assert database.get_capture(second).state is CaptureState.FAILED
        assert database.get_capture(first).state is CaptureState.AWAITING_HUMAN
    finally:
        database.close()
