import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CAPTURE_QUEUE_TOPIC, CaptureState
from src.domain.interaction_session import InteractionState
from src.services.capture import CaptureObservation, CaptureOutcome


def make_database() -> tuple[PostgresDB, MagicMock, MagicMock]:
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    database = PostgresDB(connection=connection)
    cursor.reset_mock()
    connection.reset_mock()
    return database, connection, cursor


def test_postgres_connects_and_creates_schema() -> None:
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value

    with patch("src.db.postgres_db.psycopg.connect", return_value=connection) as connect:
        PostgresDB(
            db_name="scraps",
            user="api",
            password="secret",
            host="postgres",
            port=5433,
        )

    connect.assert_called_once_with(
        dbname="scraps",
        user="api",
        password="secret",
        host="postgres",
        port=5433,
        autocommit=True,
    )
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("CREATE TABLE IF NOT EXISTS capture_jobs" in sql for sql in statements)
    assert any("CREATE TABLE IF NOT EXISTS capture_transitions" in sql for sql in statements)
    assert any("CREATE TABLE IF NOT EXISTS outbox_events" in sql for sql in statements)
    assert any("CREATE TABLE IF NOT EXISTS interaction_sessions" in sql for sql in statements)
    assert any("one_open_interaction_per_capture" in sql for sql in statements)
    assert any("INSERT INTO capture_jobs" in sql and "SELECT" in sql for sql in statements)
    assert any("ADD COLUMN IF NOT EXISTS unresolved_resources" in sql for sql in statements)


def test_postgres_store_scrap_returns_id_or_none() -> None:
    database, _connection, cursor = make_database()
    cursor.fetchone.side_effect = [(7,), None]

    assert database.store_scrap("https://example.com", "content") == 7
    assert database.store_scrap("https://example.com", "content") is None
    assert "ON CONFLICT" in cursor.execute.call_args_list[0].args[0]


def test_postgres_query_methods_return_database_results() -> None:
    database, _connection, cursor = make_database()
    cursor.fetchone.side_effect = [
        ("<h1>Hello</h1>",),
        None,
        ("https://example.com",),
        None,
        ("Extracted",),
        None,
        ("By URL",),
        None,
        (3,),
        (2,),
    ]
    cursor.fetchall.side_effect = [
        [(1, "https://example.com", "A", "timestamp", 1, "hash")],
        [(2, "https://example.com/b", "B", "timestamp", 1, "hash2")],
        [(3, "https://example.com/c", "C", "timestamp", 1, "hash3")],
        [(1, "https://example.com", "A")],
        [(1, "https://example.com", "Extracted")],
    ]

    assert database.get_html_content(1) == "<h1>Hello</h1>"
    assert database.get_html_content(999) is None
    assert database.get_scrap_url(1) == "https://example.com"
    assert database.get_scrap_url(999) is None
    assert database.get_extracted_text(1) == "Extracted"
    assert database.get_extracted_text(999) is None
    assert database.get_text_content_by_url("https://example.com") == "By URL"
    assert database.get_text_content_by_url("https://missing.test") is None
    assert database.count_scraps() == 3
    assert database.count_scraps("example.com") == 2
    assert len(database.get_all_scraps(1, 10)) == 1
    assert len(database.get_scrap_by_url("https://example.com/b", 1, 10)) == 1
    assert len(database.search_scrap_by_url("example.com", 1, 10)) == 1
    assert database.list_all_content() == [(1, "https://example.com", "A")]
    assert database.get_all_extracted_texts() == [(1, "https://example.com", "Extracted")]


def test_postgres_upserts_extracted_text_and_closes() -> None:
    database, connection, cursor = make_database()

    database.store_extracted_text(4, "Text")
    database.close()

    assert "ON CONFLICT" in cursor.execute.call_args.args[0]
    connection.close.assert_called_once_with()


def test_postgres_admin_helpers() -> None:
    database, _connection, cursor = make_database()
    cursor.fetchone.side_effect = [
        (1, "https://example.com", "<h1>A</h1>", "timestamp", 9, "hash"),
        None,
        (4,),
    ]
    cursor.fetchall.side_effect = [
        [(2, "https://example.com/b", "timestamp", 1, "captured")],
        [(1, "https://example.com", "timestamp", 9, "ready")],
    ]

    assert database.get_scrap_by_id(1) == (
        1,
        "https://example.com",
        "<h1>A</h1>",
        "timestamp",
        9,
        "hash",
    )
    assert database.get_scrap_by_id(999) is None
    assert database.count_extracted_texts() == 4

    unfiltered = database.list_scrap_summaries(page=1, per_page=10)
    assert unfiltered == [(2, "https://example.com/b", "timestamp", 1, CaptureState.CAPTURED)]
    assert "LIKE" not in cursor.execute.call_args.args[0]
    assert "capture_jobs" in cursor.execute.call_args.args[0]

    filtered = database.list_scrap_summaries(page=1, per_page=10, url_contains="example")
    assert filtered == [(1, "https://example.com", "timestamp", 9, CaptureState.READY)]
    assert "LIKE" in cursor.execute.call_args.args[0]


def test_postgres_delete_scrap_reports_row_count() -> None:
    database, _connection, cursor = make_database()

    cursor.rowcount = 1
    assert database.delete_scrap(1) is True
    cursor.rowcount = 0
    assert database.delete_scrap(999) is False


def capture_row(
    state: CaptureState,
    *,
    scrap_id: int | None = None,
    unresolved_resources: object = (),
    http_status: int | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
) -> tuple[object, ...]:
    return (
        3,
        "https://example.com/article",
        "https://example.com/article" if state is not CaptureState.QUEUED else None,
        state,
        CaptureOutcome.CAPTURED if state is CaptureState.CAPTURED else None,
        "Article" if state is CaptureState.CAPTURED else "",
        0.5 if state is CaptureState.CAPTURED else 0,
        "a" * 64 if state is CaptureState.CAPTURED else None,
        None,
        None,
        scrap_id,
        "created",
        "updated",
        unresolved_resources,
        http_status,
        etag,
        last_modified,
    )


def test_postgres_persists_capture_and_transition_state() -> None:
    database, connection, cursor = make_database()
    cursor.fetchone.side_effect = [
        (3,),
        capture_row(CaptureState.QUEUED),
        capture_row(CaptureState.QUEUED),
        capture_row(CaptureState.NAVIGATING),
    ]

    created = database.create_capture("https://example.com/article")
    navigating = database.transition_capture(created.id, CaptureState.NAVIGATING)

    assert created.state is CaptureState.QUEUED
    assert navigating.state is CaptureState.NAVIGATING
    assert connection.transaction.call_count == 2
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("INSERT INTO capture_transitions" in sql for sql in statements)


def test_postgres_atomically_stores_capture_and_outbox_event() -> None:
    database, connection, cursor = make_database()
    cursor.fetchone.side_effect = [capture_row(CaptureState.NAVIGATING), (7,), (11,)]
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/article",
        final_url="https://example.com/article",
        title="Article",
        elapsed_seconds=0.5,
        content_sha256="a" * 64,
        content="<main>Article</main>",
        unresolved_resources=("https://dead.example/tracker.js",),
        http_status=200,
        etag='W/"edition-7"',
        last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
    )

    stored = database.complete_capture(3, observation)

    assert stored is not None
    assert (stored.content_id, stored.outbox_event_id) == (7, 11)
    assert connection.transaction.call_count == 1
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("INSERT INTO scraps" in sql for sql in statements)
    assert any("INSERT INTO outbox_events" in sql for sql in statements)
    capture_update = next(
        call for call in cursor.execute.call_args_list if "UPDATE capture_jobs" in call.args[0]
    )
    assert "unresolved_resources" in capture_update.args[0]
    assert "http_status" in capture_update.args[0]
    assert "etag" in capture_update.args[0]
    assert "last_modified" in capture_update.args[0]
    assert "dead.example" in capture_update.args[1][6]
    payload_call = next(
        call for call in cursor.execute.call_args_list if "SET payload" in call.args[0]
    )
    assert '"version":1' in payload_call.args[1][0]


def test_postgres_enqueue_capture_commits_job_and_dispatch_event_together() -> None:
    database, connection, cursor = make_database()
    # INSERT capture_jobs -> id, INSERT outbox_events -> id, then get_capture row.
    cursor.fetchone.side_effect = [(3,), (11,), capture_row(CaptureState.QUEUED)]

    capture, event_id = database.enqueue_capture("https://example.com/article")

    assert (capture.id, event_id) == (3, 11)
    assert capture.state is CaptureState.QUEUED
    assert connection.transaction.call_count == 1
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("INSERT INTO capture_jobs" in sql for sql in statements)
    assert any("INSERT INTO capture_transitions" in sql for sql in statements)
    assert any("INSERT INTO outbox_events" in sql for sql in statements)
    topic_call = next(
        call
        for call in cursor.execute.call_args_list
        if "INSERT INTO outbox_events" in call.args[0]
    )
    assert topic_call.args[1][0] == CAPTURE_QUEUE_TOPIC
    payload_call = next(
        call for call in cursor.execute.call_args_list if "SET payload" in call.args[0]
    )
    assert json.loads(payload_call.args[1][0]) == {
        "version": 1,
        "event_id": 11,
        "capture_id": 3,
        "requested_url": "https://example.com/article",
    }


def interaction_row(state: InteractionState) -> tuple[object, ...]:
    now = datetime(2026, 8, 6, 18, 0, tzinfo=UTC)
    return (
        "session-1",
        3,
        state,
        now,
        now,
        now + timedelta(minutes=10),
        now if state not in {InteractionState.REQUESTED, InteractionState.ACTIVE} else None,
        None,
        None,
    )


def test_postgres_interaction_session_round_trip_and_transition() -> None:
    database, connection, cursor = make_database()
    expires_at = datetime(2026, 8, 6, 18, 10, tzinfo=UTC)
    cursor.fetchone.side_effect = [
        capture_row(CaptureState.AWAITING_HUMAN),
        interaction_row(InteractionState.REQUESTED),
        interaction_row(InteractionState.REQUESTED),
        interaction_row(InteractionState.ACTIVE),
    ]

    requested = database.create_interaction_session("session-1", 3, expires_at)
    active = database.transition_interaction_session("session-1", InteractionState.ACTIVE)

    assert requested.state is InteractionState.REQUESTED
    assert active.state is InteractionState.ACTIVE
    assert connection.transaction.call_count == 2
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("INSERT INTO interaction_sessions" in sql for sql in statements)
    assert any("UPDATE interaction_sessions" in sql for sql in statements)


def test_postgres_manual_resolution_is_one_transaction() -> None:
    database, connection, cursor = make_database()
    cursor.fetchone.side_effect = [
        interaction_row(InteractionState.ACTIVE),
        capture_row(CaptureState.AWAITING_HUMAN),
        (7,),
        (11,),
    ]
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/article",
        final_url="https://example.com/article",
        title="Article",
        elapsed_seconds=2.5,
        content_sha256="c" * 64,
        content="<main>Human-authorized article</main>",
    )

    stored = database.complete_interaction_session("session-1", observation)

    assert stored is not None and (stored.content_id, stored.outbox_event_id) == (7, 11)
    assert connection.transaction.call_count == 1
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("UPDATE capture_jobs" in sql for sql in statements)
    resolved = next(
        call
        for call in cursor.execute.call_args_list
        if "UPDATE interaction_sessions" in call.args[0]
    )
    assert InteractionState.RESOLVED in resolved.args[1]
    assert any("INSERT INTO outbox_events" in sql for sql in statements)


def test_postgres_expiry_closes_session_and_capture_in_one_transaction() -> None:
    database, connection, cursor = make_database()
    cursor.fetchone.side_effect = [
        interaction_row(InteractionState.ACTIVE),
        capture_row(CaptureState.AWAITING_HUMAN),
        interaction_row(InteractionState.EXPIRED),
    ]

    session = database.fail_interaction_session(
        "session-1",
        InteractionState.EXPIRED,
        error_code="interaction_expired",
        message="Interaction expired.",
    )

    assert session.state is InteractionState.EXPIRED
    assert connection.transaction.call_count == 1
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("UPDATE interaction_sessions" in sql for sql in statements)
    assert any("UPDATE capture_jobs" in sql for sql in statements)
    assert any("INSERT INTO capture_transitions" in sql for sql in statements)


def test_postgres_outbox_queries_and_delivery_updates() -> None:
    database, connection, cursor = make_database()
    cursor.fetchall.return_value = [
        (11, "scrape_queue", '{"version":1}', 2, "created", None, "ConnectionError")
    ]

    events = database.list_pending_outbox_events(10)
    database.mark_outbox_failed(11, "TimeoutError")
    database.mark_outbox_published(11)

    assert events[0].attempts == 2
    assert events[0].last_error == "ConnectionError"
    assert connection.transaction.call_count == 2
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("published_at IS NULL" in sql for sql in statements)


def test_postgres_text_and_ready_state_share_one_transaction() -> None:
    database, connection, cursor = make_database()
    cursor.fetchone.side_effect = [
        capture_row(CaptureState.EXTRACTING, scrap_id=7),
        capture_row(CaptureState.READY, scrap_id=7),
    ]

    ready = database.complete_extraction(7, "Article")

    assert ready is not None and ready.state is CaptureState.READY
    assert connection.transaction.call_count == 1
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("INSERT INTO extracted_texts" in sql for sql in statements)
    assert any("UPDATE capture_jobs" in sql for sql in statements)
    assert any("INSERT INTO capture_transitions" in sql for sql in statements)
