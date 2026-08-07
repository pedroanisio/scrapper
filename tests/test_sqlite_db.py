import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from src.db.sqlite_db import SQLiteDB
from src.domain.capture_job import CAPTURE_QUEUE_TOPIC, CaptureState
from src.domain.interaction_session import InteractionState
from src.services.capture import CaptureObservation, CaptureOutcome


def test_sqlite_store_and_retrieve_scraps(sqlite_db: SQLiteDB) -> None:
    first_id = sqlite_db.store_scrap("https://example.com/one", "<h1>Hello</h1>")
    second_id = sqlite_db.store_scrap("https://example.com/two", "<h1>Hello</h1>")

    assert first_id == 1
    assert second_id == 2
    assert sqlite_db.store_scrap("https://example.com/one", "<h1>Hello</h1>") is None
    assert sqlite_db.get_html_content(first_id) == "<h1>Hello</h1>"
    assert sqlite_db.get_html_content(999) is None
    assert sqlite_db.get_scrap_url(second_id) == "https://example.com/two"
    assert sqlite_db.get_scrap_url(999) is None


def test_sqlite_search_and_pagination_are_stable(sqlite_db: SQLiteDB) -> None:
    sqlite_db.store_scrap("https://example.com/a", "A")
    sqlite_db.store_scrap("https://other.test/b", "B")
    sqlite_db.store_scrap("https://example.com/c", "C")

    first_page = sqlite_db.get_all_scraps(page=1, per_page=2)
    second_page = sqlite_db.get_all_scraps(page=2, per_page=2)

    assert [row[1] for row in first_page] == [
        "https://example.com/a",
        "https://other.test/b",
    ]
    assert [row[1] for row in second_page] == ["https://example.com/c"]
    assert sqlite_db.count_scraps() == 3
    assert sqlite_db.count_scraps("example.com") == 2
    assert len(sqlite_db.search_scrap_by_url("example.com", 1, 10)) == 2
    assert len(sqlite_db.get_scrap_by_url("https://other.test/b", 1, 10)) == 1


def test_sqlite_extracted_text_is_upserted_and_listed(sqlite_db: SQLiteDB) -> None:
    content_id = sqlite_db.store_scrap("https://example.com", "<p>Hello</p>")
    assert content_id is not None

    sqlite_db.store_extracted_text(content_id, "Hello")
    sqlite_db.store_extracted_text(content_id, "Hello, updated")

    assert sqlite_db.get_extracted_text(content_id) == "Hello, updated"
    assert sqlite_db.get_extracted_text(999) is None
    assert sqlite_db.get_text_content_by_url("https://example.com") == "Hello, updated"
    assert sqlite_db.get_text_content_by_url("https://missing.test") is None
    assert sqlite_db.list_all_content() == [(content_id, "https://example.com", "<p>Hello</p>")]
    assert sqlite_db.get_all_extracted_texts() == [
        (content_id, "https://example.com", "Hello, updated")
    ]


def test_sqlite_close_releases_connection(sqlite_db: SQLiteDB) -> None:
    sqlite_db.close()

    with pytest.raises(sqlite3.ProgrammingError):
        sqlite_db.count_scraps()


def test_sqlite_admin_summaries_and_extracted_count(sqlite_db: SQLiteDB) -> None:
    first = sqlite_db.store_scrap("https://example.com/a", "A")
    second = sqlite_db.store_scrap("https://other.test/b", "B")
    assert first is not None and second is not None
    sqlite_db.store_extracted_text(first, "text a")

    summaries = sqlite_db.list_scrap_summaries(page=1, per_page=10)
    assert [row[0] for row in summaries] == [second, first]
    assert summaries[0][4] is CaptureState.CAPTURED
    assert summaries[1][4] is CaptureState.READY

    filtered = sqlite_db.list_scrap_summaries(page=1, per_page=10, url_contains="example.com")
    assert [row[0] for row in filtered] == [first]
    assert sqlite_db.list_scrap_summaries(page=2, per_page=10) == []
    assert sqlite_db.count_extracted_texts() == 1


def test_sqlite_get_and_delete_scrap_by_id(sqlite_db: SQLiteDB) -> None:
    content_id = sqlite_db.store_scrap("https://example.com", "<p>Hi</p>")
    assert content_id is not None
    sqlite_db.store_extracted_text(content_id, "Hi")

    row = sqlite_db.get_scrap_by_id(content_id)
    assert row is not None
    assert row[0] == content_id
    assert row[1] == "https://example.com"
    assert row[2] == "<p>Hi</p>"
    assert sqlite_db.get_scrap_by_id(999) is None

    assert sqlite_db.delete_scrap(content_id) is True
    assert sqlite_db.delete_scrap(content_id) is False
    assert sqlite_db.get_extracted_text(content_id) is None
    assert sqlite_db.count_scraps() == 0


def test_sqlite_persists_capture_state_and_transition_history(sqlite_db: SQLiteDB) -> None:
    capture = sqlite_db.create_capture("https://example.com/article")
    assert capture.state is CaptureState.QUEUED
    assert [event.to_state for event in sqlite_db.get_capture_transitions(capture.id)] == [
        CaptureState.QUEUED
    ]

    navigating = sqlite_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    failed = sqlite_db.transition_capture(
        capture.id,
        CaptureState.FAILED,
        outcome=CaptureOutcome.DEADLINE_EXCEEDED,
        error_code="capture_deadline_exceeded",
        message="Capture exceeded its hard deadline.",
    )

    assert navigating.state is CaptureState.NAVIGATING
    assert failed.state is CaptureState.FAILED
    assert failed.outcome is CaptureOutcome.DEADLINE_EXCEEDED
    assert failed.error_code == "capture_deadline_exceeded"
    assert [event.to_state for event in sqlite_db.get_capture_transitions(capture.id)] == [
        CaptureState.QUEUED,
        CaptureState.NAVIGATING,
        CaptureState.FAILED,
    ]


def test_sqlite_atomically_stores_capture_and_outbox_event(sqlite_db: SQLiteDB) -> None:
    capture = sqlite_db.create_capture("https://example.com/article")
    sqlite_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=capture.requested_url,
        final_url="https://www.example.com/article",
        title="Article",
        elapsed_seconds=0.5,
        content_sha256="a" * 64,
        content="<main>Article</main>",
        unresolved_resources=("https://dead.example/tracker.js",),
        http_status=200,
        etag='W/"edition-7"',
        last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
    )

    stored = sqlite_db.complete_capture(capture.id, observation)

    assert stored is not None
    assert stored.content_id == 1
    current = sqlite_db.get_capture(capture.id)
    assert current is not None
    assert current.state is CaptureState.CAPTURED
    assert current.scrap_id == stored.content_id
    assert current.unresolved_resources == ("https://dead.example/tracker.js",)
    assert current.http_status == 200
    assert current.etag == 'W/"edition-7"'
    assert current.last_modified == "Wed, 21 Oct 2015 07:28:00 GMT"
    events = sqlite_db.list_pending_outbox_events(limit=10)
    assert [event.id for event in events] == [stored.outbox_event_id]
    assert json.loads(events[0].payload) == {
        "version": 1,
        "event_id": stored.outbox_event_id,
        "capture_id": capture.id,
        "content_id": stored.content_id,
    }


def test_sqlite_records_the_complete_core_migration_history(sqlite_db: SQLiteDB) -> None:
    history = sqlite_db.connection.execute(
        "SELECT version, name FROM schema_version WHERE component = 'core' ORDER BY version"
    ).fetchall()

    assert history == [
        (1, "bootstrap"),
        (2, "capture unresolved resources"),
        (3, "capture HTTP validators"),
    ]


def test_sqlite_enqueue_capture_commits_the_job_and_its_dispatch_event(
    sqlite_db: SQLiteDB,
) -> None:
    capture, event_id = sqlite_db.enqueue_capture("https://example.com/article")

    assert capture.state is CaptureState.QUEUED
    assert capture.requested_url == "https://example.com/article"
    events = sqlite_db.list_pending_outbox_events(limit=10)
    assert [event.id for event in events] == [event_id]
    assert events[0].topic == CAPTURE_QUEUE_TOPIC
    assert json.loads(events[0].payload) == {
        "version": 1,
        "event_id": event_id,
        "capture_id": capture.id,
        "requested_url": "https://example.com/article",
    }


def test_sqlite_enqueue_capture_uses_a_topic_distinct_from_extraction(
    sqlite_db: SQLiteDB,
) -> None:
    """Routing a capture job to the extraction queue would hand the text
    extractor a job whose HTML does not exist yet."""
    capture, _event_id = sqlite_db.enqueue_capture("https://example.com/article")
    sqlite_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = sqlite_db.complete_capture(
        capture.id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url=capture.requested_url,
            final_url=capture.requested_url,
            content_sha256="c" * 64,
            content="<main>Article</main>",
        ),
    )
    assert stored is not None

    topics = [event.topic for event in sqlite_db.list_pending_outbox_events(limit=10)]

    assert topics == [CAPTURE_QUEUE_TOPIC, "scrape_queue"]


def test_sqlite_enqueue_capture_records_the_queued_transition(sqlite_db: SQLiteDB) -> None:
    capture, _event_id = sqlite_db.enqueue_capture("https://example.com/article")

    transitions = sqlite_db.get_capture_transitions(capture.id)

    assert [transition.to_state for transition in transitions] == [CaptureState.QUEUED]


def test_sqlite_outbox_attempts_survive_failure_and_stop_after_publish(sqlite_db: SQLiteDB) -> None:
    capture = sqlite_db.create_capture("https://example.com/article")
    sqlite_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = sqlite_db.complete_capture(
        capture.id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url=capture.requested_url,
            final_url=capture.requested_url,
            content_sha256="b" * 64,
            content="<main>Article</main>",
        ),
    )
    assert stored is not None

    sqlite_db.mark_outbox_failed(stored.outbox_event_id, "ConnectionError")
    pending = sqlite_db.list_pending_outbox_events(limit=10)
    assert pending[0].attempts == 1
    assert pending[0].last_error == "ConnectionError"

    sqlite_db.mark_outbox_published(stored.outbox_event_id)
    assert sqlite_db.list_pending_outbox_events(limit=10) == []


def test_sqlite_extraction_transitions_are_persisted_with_text(sqlite_db: SQLiteDB) -> None:
    capture = sqlite_db.create_capture("https://example.com/article")
    sqlite_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = sqlite_db.complete_capture(
        capture.id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url=capture.requested_url,
            final_url=capture.requested_url,
            content_sha256="c" * 64,
            content="<main>Article</main>",
        ),
    )
    assert stored is not None

    sqlite_db.begin_extraction(stored.content_id)
    sqlite_db.complete_extraction(stored.content_id, "Article")

    current = sqlite_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.READY
    assert sqlite_db.get_extracted_text(stored.content_id) == "Article"
    assert [event.to_state for event in sqlite_db.get_capture_transitions(capture.id)][-2:] == [
        CaptureState.EXTRACTING,
        CaptureState.READY,
    ]


def test_sqlite_capture_and_outbox_roll_back_as_one_transaction(sqlite_db: SQLiteDB) -> None:
    capture = sqlite_db.create_capture("https://example.com/article")
    sqlite_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    sqlite_db.connection.execute(
        """
        CREATE TRIGGER reject_outbox BEFORE INSERT ON outbox_events
        BEGIN SELECT RAISE(ABORT, 'outbox rejected'); END
        """
    )
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=capture.requested_url,
        final_url=capture.requested_url,
        content_sha256="d" * 64,
        content="<main>Article</main>",
    )

    with pytest.raises(sqlite3.IntegrityError, match="outbox rejected"):
        sqlite_db.complete_capture(capture.id, observation)

    assert sqlite_db.count_scraps() == 0
    current = sqlite_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.NAVIGATING
    assert sqlite_db.list_pending_outbox_events(10) == []


def test_sqlite_text_and_ready_state_roll_back_as_one_transaction(sqlite_db: SQLiteDB) -> None:
    capture = sqlite_db.create_capture("https://example.com/article")
    sqlite_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = sqlite_db.complete_capture(
        capture.id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url=capture.requested_url,
            final_url=capture.requested_url,
            content_sha256="e" * 64,
            content="<main>Article</main>",
        ),
    )
    assert stored is not None
    sqlite_db.begin_extraction(stored.content_id)
    sqlite_db.connection.execute(
        """
        CREATE TRIGGER reject_ready BEFORE UPDATE OF state ON capture_jobs
        WHEN NEW.state = 'ready'
        BEGIN SELECT RAISE(ABORT, 'ready rejected'); END
        """
    )

    with pytest.raises(sqlite3.IntegrityError, match="ready rejected"):
        sqlite_db.complete_extraction(stored.content_id, "Article")

    assert sqlite_db.get_extracted_text(stored.content_id) is None
    current = sqlite_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.EXTRACTING


def test_sqlite_duplicate_and_missing_capture_edges(sqlite_db: SQLiteDB) -> None:
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/article",
        final_url="https://example.com/article",
        content_sha256="f" * 64,
        content="<main>Article</main>",
    )
    first = sqlite_db.create_capture(observation.requested_url)
    sqlite_db.transition_capture(first.id, CaptureState.NAVIGATING)
    assert sqlite_db.complete_capture(first.id, observation) is not None
    duplicate = sqlite_db.create_capture(observation.requested_url)
    sqlite_db.transition_capture(duplicate.id, CaptureState.NAVIGATING)

    assert sqlite_db.complete_capture(duplicate.id, observation) is None
    assert sqlite_db.get_capture(999) is None
    with pytest.raises(KeyError, match="999"):
        sqlite_db.transition_capture(999, CaptureState.FAILED)
    with pytest.raises(KeyError, match="999"):
        sqlite_db.complete_capture(999, observation)
    assert sqlite_db.begin_extraction(999) is None
    assert sqlite_db.fail_extraction(999, error_code="missing", message="Missing") is None
    assert sqlite_db.enqueue_extraction(999) is None


def test_sqlite_failed_extraction_can_be_durably_requeued(sqlite_db: SQLiteDB) -> None:
    capture = sqlite_db.create_capture("https://example.com/article")
    sqlite_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = sqlite_db.complete_capture(
        capture.id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url=capture.requested_url,
            final_url=capture.requested_url,
            content_sha256="1" * 64,
            content="<main>Article</main>",
        ),
    )
    assert stored is not None
    sqlite_db.begin_extraction(stored.content_id)
    failed = sqlite_db.fail_extraction(
        stored.content_id, error_code="ParserError", message="Text extraction failed."
    )
    assert failed is not None and failed.state is CaptureState.FAILED

    event_id = sqlite_db.enqueue_extraction(stored.content_id)

    assert event_id is not None
    current = sqlite_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.CAPTURED
    assert sqlite_db.begin_extraction(stored.content_id).state is CaptureState.EXTRACTING


def test_sqlite_requeue_state_and_outbox_roll_back_together(sqlite_db: SQLiteDB) -> None:
    capture = sqlite_db.create_capture("https://example.com/article")
    sqlite_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = sqlite_db.complete_capture(
        capture.id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url=capture.requested_url,
            final_url=capture.requested_url,
            content_sha256="2" * 64,
            content="<main>Article</main>",
        ),
    )
    assert stored is not None
    sqlite_db.begin_extraction(stored.content_id)
    sqlite_db.fail_extraction(
        stored.content_id, error_code="ParserError", message="Text extraction failed."
    )
    sqlite_db.connection.execute(
        """
        CREATE TRIGGER reject_requeue BEFORE INSERT ON outbox_events
        BEGIN SELECT RAISE(ABORT, 'requeue rejected'); END
        """
    )

    with pytest.raises(sqlite3.IntegrityError, match="requeue rejected"):
        sqlite_db.enqueue_extraction(stored.content_id)

    current = sqlite_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.FAILED


def test_sqlite_schema_upgrade_backfills_legacy_scraps_with_truthful_state(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    legacy = SQLiteDB(path)
    captured_id = legacy.store_scrap("https://example.com/pending", "pending")
    ready_id = legacy.store_scrap("https://example.com/ready", "ready")
    assert captured_id is not None and ready_id is not None
    legacy.store_extracted_text(ready_id, "ready")
    legacy.close()

    upgraded = SQLiteDB(path)
    try:
        captured = upgraded.get_capture_for_scrap(captured_id)
        ready = upgraded.get_capture_for_scrap(ready_id)
        assert captured is not None and captured.state is CaptureState.CAPTURED
        assert ready is not None and ready.state is CaptureState.READY
        assert [event.to_state for event in upgraded.get_capture_transitions(ready.id)] == [
            CaptureState.READY
        ]
    finally:
        upgraded.close()


def test_sqlite_schema_upgrade_adds_unresolved_resources_to_existing_capture_jobs(
    tmp_path,
) -> None:
    path = tmp_path / "pre-evidence.db"
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE capture_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requested_url TEXT NOT NULL,
            final_url TEXT,
            state TEXT NOT NULL,
            outcome TEXT,
            title TEXT NOT NULL DEFAULT '',
            elapsed_seconds REAL NOT NULL DEFAULT 0,
            content_sha256 TEXT,
            error_code TEXT,
            message TEXT,
            scrap_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.commit()
    connection.close()

    upgraded = SQLiteDB(path)
    capture = upgraded.create_capture("https://example.com/evidence")

    columns = {row[1] for row in upgraded.connection.execute("PRAGMA table_info(capture_jobs)")}
    assert "unresolved_resources" in columns
    assert capture.unresolved_resources == ()
    upgraded.close()


def _awaiting_human_capture(database: SQLiteDB) -> int:
    capture = database.create_capture("https://example.com/challenge")
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    database.transition_capture(
        capture.id,
        CaptureState.AWAITING_HUMAN,
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        error_code="challenge_detected",
        message="An anti-bot challenge blocked capture.",
    )
    return capture.id


def test_sqlite_interaction_session_round_trip_and_single_open_session(
    sqlite_db: SQLiteDB,
) -> None:
    capture_id = _awaiting_human_capture(sqlite_db)
    expires_at = datetime(2026, 8, 6, 19, 0, tzinfo=UTC)

    requested = sqlite_db.create_interaction_session("session-1", capture_id, expires_at)
    active = sqlite_db.transition_interaction_session(requested.id, InteractionState.ACTIVE)

    assert requested.state is InteractionState.REQUESTED
    assert active.state is InteractionState.ACTIVE
    assert sqlite_db.get_interaction_session("session-1") == active
    assert sqlite_db.get_open_interaction_session(capture_id) == active
    with pytest.raises(ValueError, match="open interaction session"):
        sqlite_db.create_interaction_session("session-2", capture_id, expires_at)


def test_sqlite_interaction_schema_never_persists_viewer_credentials(
    sqlite_db: SQLiteDB,
) -> None:
    columns = {
        row[1] for row in sqlite_db.connection.execute("PRAGMA table_info(interaction_sessions)")
    }

    assert {"id", "capture_id", "state", "expires_at"} <= columns
    assert "viewer_url" not in columns
    assert "access_token" not in columns


def test_sqlite_manual_resolution_commits_capture_outbox_and_session_atomically(
    sqlite_db: SQLiteDB,
) -> None:
    capture_id = _awaiting_human_capture(sqlite_db)
    expires_at = datetime.now(UTC) + timedelta(minutes=10)
    sqlite_db.create_interaction_session("session-1", capture_id, expires_at)
    sqlite_db.transition_interaction_session("session-1", InteractionState.ACTIVE)
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/challenge",
        final_url="https://example.com/article",
        title="Article",
        elapsed_seconds=3.5,
        content_sha256="a" * 64,
        content="<main>Human-authorized article</main>",
    )

    stored = sqlite_db.complete_interaction_session("session-1", observation)

    assert stored is not None
    capture = sqlite_db.get_capture(capture_id)
    session = sqlite_db.get_interaction_session("session-1")
    assert capture is not None and capture.state is CaptureState.CAPTURED
    assert capture.scrap_id == stored.content_id
    assert session is not None and session.state is InteractionState.RESOLVED
    assert session.closed_at is not None
    assert sqlite_db.get_html_content(stored.content_id) == observation.content
    assert sqlite_db.list_pending_outbox_events(10)[-1].id == stored.outbox_event_id


def test_sqlite_manual_resolution_rolls_back_every_record_when_outbox_fails(
    sqlite_db: SQLiteDB,
) -> None:
    capture_id = _awaiting_human_capture(sqlite_db)
    sqlite_db.create_interaction_session(
        "session-1", capture_id, datetime.now(UTC) + timedelta(minutes=10)
    )
    sqlite_db.transition_interaction_session("session-1", InteractionState.ACTIVE)
    sqlite_db.connection.execute(
        """
        CREATE TRIGGER reject_manual_outbox BEFORE INSERT ON outbox_events
        BEGIN SELECT RAISE(ABORT, 'manual outbox rejected'); END
        """
    )
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/challenge",
        final_url="https://example.com/article",
        content_sha256="b" * 64,
        content="<main>Article</main>",
    )

    with pytest.raises(sqlite3.IntegrityError, match="manual outbox rejected"):
        sqlite_db.complete_interaction_session("session-1", observation)

    capture = sqlite_db.get_capture(capture_id)
    session = sqlite_db.get_interaction_session("session-1")
    assert capture is not None and capture.state is CaptureState.AWAITING_HUMAN
    assert session is not None and session.state is InteractionState.ACTIVE
    assert sqlite_db.count_scraps() == 0


@pytest.mark.parametrize("terminal_state", [InteractionState.EXPIRED, InteractionState.CANCELLED])
def test_sqlite_terminal_interaction_failure_closes_session_and_capture(
    sqlite_db: SQLiteDB, terminal_state: InteractionState
) -> None:
    capture_id = _awaiting_human_capture(sqlite_db)
    sqlite_db.create_interaction_session(
        "session-1", capture_id, datetime.now(UTC) + timedelta(minutes=10)
    )
    sqlite_db.transition_interaction_session("session-1", InteractionState.ACTIVE)

    session = sqlite_db.fail_interaction_session(
        "session-1",
        terminal_state,
        error_code=f"interaction_{terminal_state.value}",
        message=f"Interaction {terminal_state.value}.",
    )

    capture = sqlite_db.get_capture(capture_id)
    assert session.state is terminal_state
    assert session.closed_at is not None
    assert capture is not None and capture.state is CaptureState.FAILED
    assert capture.error_code == f"interaction_{terminal_state.value}"
