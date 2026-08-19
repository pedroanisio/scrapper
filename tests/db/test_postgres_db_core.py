import json
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from src.db.postgres_db import PostgresDB
from src.db.schema import migrate_all
from src.domain.capture_job import CAPTURE_QUEUE_TOPIC, SCRAPE_QUEUE_TOPIC, CaptureState
from src.domain.interaction_session import InteractionState
from src.services.capture import CaptureObservation, CaptureOutcome


def _columns_of(database: PostgresDB, table: str) -> set[str]:
    """Return a table's column names from the live server's catalog."""
    with database.connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = %s AND table_schema = current_schema()",
            (table,),
        )
        return {str(row[0]) for row in cursor.fetchall()}


def test_postgres_store_and_retrieve_scraps(postgres_db: PostgresDB) -> None:
    first_id = postgres_db.store_scrap("https://example.com/one", "<h1>Hello</h1>")
    second_id = postgres_db.store_scrap("https://example.com/two", "<h1>Hello</h1>")

    assert first_id == 1
    assert second_id == 2
    assert postgres_db.store_scrap("https://example.com/one", "<h1>Hello</h1>") is None
    assert postgres_db.get_html_content(first_id) == "<h1>Hello</h1>"
    assert postgres_db.get_html_content(999) is None
    assert postgres_db.get_scrap_url(second_id) == "https://example.com/two"
    assert postgres_db.get_scrap_url(999) is None


def test_postgres_search_and_pagination_are_stable(postgres_db: PostgresDB) -> None:
    postgres_db.store_scrap("https://example.com/a", "A")
    postgres_db.store_scrap("https://other.test/b", "B")
    postgres_db.store_scrap("https://example.com/c", "C")

    first_page = postgres_db.get_all_scraps(page=1, per_page=2)
    second_page = postgres_db.get_all_scraps(page=2, per_page=2)

    assert [row[1] for row in first_page] == [
        "https://example.com/a",
        "https://other.test/b",
    ]
    assert [row[1] for row in second_page] == ["https://example.com/c"]
    assert postgres_db.count_scraps() == 3
    assert postgres_db.count_scraps("example.com") == 2
    assert len(postgres_db.search_scrap_by_url("example.com", 1, 10)) == 2
    assert len(postgres_db.get_scrap_by_url("https://other.test/b", 1, 10)) == 1


def test_postgres_extracted_text_is_upserted_and_listed(postgres_db: PostgresDB) -> None:
    content_id = postgres_db.store_scrap("https://example.com", "<p>Hello</p>")
    assert content_id is not None

    postgres_db.store_extracted_text(content_id, "Hello")
    postgres_db.store_extracted_text(content_id, "Hello, updated")

    assert postgres_db.get_extracted_text(content_id) == "Hello, updated"
    assert postgres_db.get_extracted_text(999) is None
    assert postgres_db.get_text_content_by_url("https://example.com") == "Hello, updated"
    assert postgres_db.get_text_content_by_url("https://missing.test") is None
    assert postgres_db.list_all_content() == [(content_id, "https://example.com", "<p>Hello</p>")]
    assert postgres_db.get_all_extracted_texts() == [
        (content_id, "https://example.com", "Hello, updated")
    ]


def test_postgres_close_releases_connection(postgres_db: PostgresDB) -> None:
    postgres_db.close()

    with pytest.raises(psycopg.OperationalError):
        postgres_db.count_scraps()


def test_postgres_admin_summaries_and_extracted_count(postgres_db: PostgresDB) -> None:
    first = postgres_db.store_scrap("https://example.com/a", "A")
    second = postgres_db.store_scrap("https://other.test/b", "B")
    assert first is not None and second is not None
    postgres_db.store_extracted_text(first, "text a")

    summaries = postgres_db.list_scrap_summaries(page=1, per_page=10)
    assert [row[0] for row in summaries] == [second, first]
    assert summaries[0][4] is CaptureState.CAPTURED
    assert summaries[1][4] is CaptureState.READY

    filtered = postgres_db.list_scrap_summaries(page=1, per_page=10, url_contains="example.com")
    assert [row[0] for row in filtered] == [first]
    assert postgres_db.list_scrap_summaries(page=2, per_page=10) == []
    assert postgres_db.count_extracted_texts() == 1


def test_postgres_get_and_delete_scrap_by_id(postgres_db: PostgresDB) -> None:
    content_id = postgres_db.store_scrap("https://example.com", "<p>Hi</p>")
    assert content_id is not None
    postgres_db.store_extracted_text(content_id, "Hi")

    row = postgres_db.get_scrap_by_id(content_id)
    assert row is not None
    assert row[0] == content_id
    assert row[1] == "https://example.com"
    assert row[2] == "<p>Hi</p>"
    assert postgres_db.get_scrap_by_id(999) is None

    assert postgres_db.delete_scrap(content_id) is True
    assert postgres_db.delete_scrap(content_id) is False
    assert postgres_db.get_extracted_text(content_id) is None
    assert postgres_db.count_scraps() == 0


def test_postgres_persists_capture_state_and_transition_history(postgres_db: PostgresDB) -> None:
    capture = postgres_db.create_capture("https://example.com/article")
    assert capture.state is CaptureState.QUEUED
    assert [event.to_state for event in postgres_db.get_capture_transitions(capture.id)] == [
        CaptureState.QUEUED
    ]

    navigating = postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    failed = postgres_db.transition_capture(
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
    assert [event.to_state for event in postgres_db.get_capture_transitions(capture.id)] == [
        CaptureState.QUEUED,
        CaptureState.NAVIGATING,
        CaptureState.FAILED,
    ]


def test_postgres_atomically_stores_capture_and_outbox_event(postgres_db: PostgresDB) -> None:
    capture = postgres_db.create_capture("https://example.com/article")
    postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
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

    stored = postgres_db.complete_capture(capture.id, observation)

    assert stored is not None
    assert stored.content_id == 1
    current = postgres_db.get_capture(capture.id)
    assert current is not None
    assert current.state is CaptureState.CAPTURED
    assert current.scrap_id == stored.content_id
    assert current.unresolved_resources == ("https://dead.example/tracker.js",)
    assert current.http_status == 200
    assert current.etag == 'W/"edition-7"'
    assert current.last_modified == "Wed, 21 Oct 2015 07:28:00 GMT"
    events = postgres_db.list_pending_outbox_events(limit=10)
    assert [event.id for event in events] == [stored.outbox_event_id]
    assert json.loads(events[0].payload) == {
        "version": 1,
        "event_id": stored.outbox_event_id,
        "capture_id": capture.id,
        "content_id": stored.content_id,
    }


def test_postgres_records_the_complete_core_migration_history(postgres_db: PostgresDB) -> None:
    history = postgres_db.connection.execute(
        "SELECT version, name FROM schema_version WHERE component = 'core' ORDER BY version"
    ).fetchall()

    assert history == [
        (1, "bootstrap"),
        (2, "capture unresolved resources"),
        (3, "capture HTTP validators"),
        (4, "capture screenshot evidence key"),
        (5, "extracted markdown content"),
        (6, "workflow state constraints"),
    ]


def test_postgres_enqueue_capture_commits_the_job_and_its_dispatch_event(
    postgres_db: PostgresDB,
) -> None:
    capture, event_id = postgres_db.enqueue_capture("https://example.com/article")

    assert capture.state is CaptureState.QUEUED
    assert capture.requested_url == "https://example.com/article"
    events = postgres_db.list_pending_outbox_events(limit=10)
    assert [event.id for event in events] == [event_id]
    assert events[0].topic == CAPTURE_QUEUE_TOPIC
    assert json.loads(events[0].payload) == {
        "version": 1,
        "event_id": event_id,
        "capture_id": capture.id,
        "requested_url": "https://example.com/article",
    }


def test_postgres_enqueue_capture_uses_a_topic_distinct_from_extraction(
    postgres_db: PostgresDB,
) -> None:
    """Routing a capture job to the extraction queue would hand the text
    extractor a job whose HTML does not exist yet."""
    capture, _event_id = postgres_db.enqueue_capture("https://example.com/article")
    postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = postgres_db.complete_capture(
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

    topics = [event.topic for event in postgres_db.list_pending_outbox_events(limit=10)]

    assert topics == [CAPTURE_QUEUE_TOPIC, SCRAPE_QUEUE_TOPIC]


def test_postgres_every_extraction_producer_writes_the_consumer_topic(
    postgres_db: PostgresDB,
) -> None:
    """All three producers must agree with the worker on one wire value.

    ``complete_capture``, ``enqueue_extraction`` and
    ``complete_interaction_session`` each insert an extraction event from a
    separate SQL statement. A typo in any one of them is silent -- the row
    commits, the dispatcher publishes to a queue no worker declared, and those
    captures never gain text. Asserting against the constant the consumer
    declares is what makes the three statements one contract.
    """
    captured = postgres_db.enqueue_capture("https://example.com/a")[0]
    postgres_db.transition_capture(captured.id, CaptureState.NAVIGATING)
    stored = postgres_db.complete_capture(
        captured.id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url=captured.requested_url,
            final_url=captured.requested_url,
            content_sha256="d" * 64,
            content="<main>A</main>",
        ),
    )
    assert stored is not None

    # Second producer: an operator requeue of an already-captured page.
    assert postgres_db.enqueue_extraction(stored.content_id) is not None

    extraction_topics = {
        event.topic
        for event in postgres_db.list_pending_outbox_events(limit=20)
        if event.topic != CAPTURE_QUEUE_TOPIC
    }

    assert extraction_topics == {SCRAPE_QUEUE_TOPIC}


def test_postgres_enqueue_capture_records_the_queued_transition(postgres_db: PostgresDB) -> None:
    capture, _event_id = postgres_db.enqueue_capture("https://example.com/article")

    transitions = postgres_db.get_capture_transitions(capture.id)

    assert [transition.to_state for transition in transitions] == [CaptureState.QUEUED]


def test_postgres_outbox_attempts_survive_failure_and_stop_after_publish(
    postgres_db: PostgresDB,
) -> None:
    capture = postgres_db.create_capture("https://example.com/article")
    postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = postgres_db.complete_capture(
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

    postgres_db.mark_outbox_failed(stored.outbox_event_id, "ConnectionError")
    pending = postgres_db.list_pending_outbox_events(limit=10)
    assert pending[0].attempts == 1
    assert pending[0].last_error == "ConnectionError"

    postgres_db.mark_outbox_published(stored.outbox_event_id)
    assert postgres_db.list_pending_outbox_events(limit=10) == []


def test_postgres_extraction_transitions_are_persisted_with_text(postgres_db: PostgresDB) -> None:
    capture = postgres_db.create_capture("https://example.com/article")
    postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = postgres_db.complete_capture(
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

    postgres_db.begin_extraction(stored.content_id)
    postgres_db.complete_extraction(stored.content_id, "Article")

    current = postgres_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.READY
    assert postgres_db.get_extracted_text(stored.content_id) == "Article"
    assert [event.to_state for event in postgres_db.get_capture_transitions(capture.id)][-2:] == [
        CaptureState.EXTRACTING,
        CaptureState.READY,
    ]


def test_postgres_capture_and_outbox_roll_back_as_one_transaction(postgres_db: PostgresDB) -> None:
    capture = postgres_db.create_capture("https://example.com/article")
    postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    postgres_db.connection.execute(
        """
        CREATE FUNCTION reject_outbox_fn() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION 'outbox rejected'; END;
        $$ LANGUAGE plpgsql
        """
    )
    postgres_db.connection.execute(
        """
        CREATE TRIGGER reject_outbox BEFORE INSERT ON outbox_events
        FOR EACH ROW EXECUTE FUNCTION reject_outbox_fn()
        """
    )
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=capture.requested_url,
        final_url=capture.requested_url,
        content_sha256="d" * 64,
        content="<main>Article</main>",
    )

    with pytest.raises(psycopg.errors.RaiseException, match="outbox rejected"):
        postgres_db.complete_capture(capture.id, observation)

    assert postgres_db.count_scraps() == 0
    current = postgres_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.NAVIGATING
    assert postgres_db.list_pending_outbox_events(10) == []


def test_postgres_text_and_ready_state_roll_back_as_one_transaction(
    postgres_db: PostgresDB,
) -> None:
    capture = postgres_db.create_capture("https://example.com/article")
    postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = postgres_db.complete_capture(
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
    postgres_db.begin_extraction(stored.content_id)
    postgres_db.connection.execute(
        """
        CREATE FUNCTION reject_ready_fn() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION 'ready rejected'; END;
        $$ LANGUAGE plpgsql
        """
    )
    postgres_db.connection.execute(
        """
        CREATE TRIGGER reject_ready BEFORE UPDATE ON capture_jobs
        FOR EACH ROW WHEN (NEW.state = 'ready')
        EXECUTE FUNCTION reject_ready_fn()
        """
    )

    with pytest.raises(psycopg.errors.RaiseException, match="ready rejected"):
        postgres_db.complete_extraction(stored.content_id, "Article")

    assert postgres_db.get_extracted_text(stored.content_id) is None
    current = postgres_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.EXTRACTING


def test_postgres_duplicate_and_missing_capture_edges(postgres_db: PostgresDB) -> None:
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/article",
        final_url="https://example.com/article",
        content_sha256="f" * 64,
        content="<main>Article</main>",
    )
    first = postgres_db.create_capture(observation.requested_url)
    postgres_db.transition_capture(first.id, CaptureState.NAVIGATING)
    assert postgres_db.complete_capture(first.id, observation) is not None
    duplicate = postgres_db.create_capture(observation.requested_url)
    postgres_db.transition_capture(duplicate.id, CaptureState.NAVIGATING)

    assert postgres_db.complete_capture(duplicate.id, observation) is None
    assert postgres_db.get_capture(999) is None
    with pytest.raises(KeyError, match="999"):
        postgres_db.transition_capture(999, CaptureState.FAILED)
    with pytest.raises(KeyError, match="999"):
        postgres_db.complete_capture(999, observation)
    assert postgres_db.begin_extraction(999) is None
    assert postgres_db.fail_extraction(999, error_code="missing", message="Missing") is None
    assert postgres_db.enqueue_extraction(999) is None


def test_postgres_failed_extraction_can_be_durably_requeued(postgres_db: PostgresDB) -> None:
    capture = postgres_db.create_capture("https://example.com/article")
    postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = postgres_db.complete_capture(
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
    postgres_db.begin_extraction(stored.content_id)
    failed = postgres_db.fail_extraction(
        stored.content_id, error_code="ParserError", message="Text extraction failed."
    )
    assert failed is not None and failed.state is CaptureState.FAILED

    event_id = postgres_db.enqueue_extraction(stored.content_id)

    assert event_id is not None
    current = postgres_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.CAPTURED
    assert postgres_db.begin_extraction(stored.content_id).state is CaptureState.EXTRACTING


def test_postgres_requeue_state_and_outbox_roll_back_together(postgres_db: PostgresDB) -> None:
    capture = postgres_db.create_capture("https://example.com/article")
    postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = postgres_db.complete_capture(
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
    postgres_db.begin_extraction(stored.content_id)
    postgres_db.fail_extraction(
        stored.content_id, error_code="ParserError", message="Text extraction failed."
    )
    postgres_db.connection.execute(
        """
        CREATE FUNCTION reject_requeue_fn() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION 'requeue rejected'; END;
        $$ LANGUAGE plpgsql
        """
    )
    postgres_db.connection.execute(
        """
        CREATE TRIGGER reject_requeue BEFORE INSERT ON outbox_events
        FOR EACH ROW EXECUTE FUNCTION reject_requeue_fn()
        """
    )

    with pytest.raises(psycopg.errors.RaiseException, match="requeue rejected"):
        postgres_db.enqueue_extraction(stored.content_id)

    current = postgres_db.get_capture(capture.id)
    assert current is not None and current.state is CaptureState.FAILED


def test_postgres_schema_upgrade_backfills_legacy_scraps_with_truthful_state(
    postgres_connection_kwargs: dict[str, object],
    postgres_schema: str,
) -> None:
    connection = _reset_to_empty_schema(postgres_connection_kwargs, postgres_schema)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE scraps (
                    id SERIAL PRIMARY KEY, url TEXT NOT NULL, content TEXT NOT NULL,
                    timestamp TIMESTAMPTZ NOT NULL, size INTEGER NOT NULL,
                    md5_hash TEXT NOT NULL, UNIQUE(url, md5_hash)
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE extracted_texts (
                    id SERIAL PRIMARY KEY,
                    scrap_id INTEGER NOT NULL UNIQUE REFERENCES scraps(id) ON DELETE CASCADE,
                    text_content TEXT NOT NULL
                )
                """
            )
            cursor.execute(
                "INSERT INTO scraps (url, content, timestamp, size, md5_hash) "
                "VALUES ('https://example.com/pending', 'pending', now(), 7, 'pending') "
                "RETURNING id"
            )
            captured_row = cursor.fetchone()
            cursor.execute(
                "INSERT INTO scraps (url, content, timestamp, size, md5_hash) "
                "VALUES ('https://example.com/ready', 'ready', now(), 5, 'ready') "
                "RETURNING id"
            )
            ready_row = cursor.fetchone()
            assert captured_row is not None and ready_row is not None
            captured_id, ready_id = int(captured_row[0]), int(ready_row[0])
            cursor.execute(
                "INSERT INTO extracted_texts (scrap_id, text_content) VALUES (%s, 'ready')",
                (ready_id,),
            )

        migrate_all(connection)
        upgraded = PostgresDB(connection=connection)
        captured = upgraded.get_capture_for_scrap(captured_id)
        ready = upgraded.get_capture_for_scrap(ready_id)
        assert captured is not None and captured.state is CaptureState.CAPTURED
        assert ready is not None and ready.state is CaptureState.READY
        assert [event.to_state for event in upgraded.get_capture_transitions(ready.id)] == [
            CaptureState.READY
        ]
    finally:
        connection.close()


def test_postgres_schema_upgrade_adds_unresolved_resources_to_existing_capture_jobs(
    postgres_connection_kwargs: dict[str, object],
    postgres_schema: str,
) -> None:
    """A database created before the column must receive it through the migration.

    ``CREATE TABLE IF NOT EXISTS`` is a no-op against an existing table, so the
    only path by which a deployed database gains ``unresolved_resources`` is the
    ADD COLUMN migration. This builds the pre-migration shape by hand, then opens
    the adapter over it and asserts the column arrived.
    """
    connection = _reset_to_empty_schema(postgres_connection_kwargs, postgres_schema)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE capture_jobs (
                    id SERIAL PRIMARY KEY,
                    requested_url TEXT NOT NULL,
                    final_url TEXT,
                    state TEXT NOT NULL,
                    outcome TEXT,
                    title TEXT NOT NULL DEFAULT '',
                    elapsed_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
                    content_sha256 TEXT,
                    error_code TEXT,
                    message TEXT,
                    scrap_id INTEGER,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                )
                """
            )
        migrate_all(connection)
        upgraded = PostgresDB(connection=connection)
        capture = upgraded.create_capture("https://example.com/evidence")

        columns = _columns_of(upgraded, "capture_jobs")
        assert "unresolved_resources" in columns, (
            "the ADD COLUMN migration did not reach a database created before the column"
        )
        assert capture.unresolved_resources == ()
    finally:
        connection.close()


def _reset_to_empty_schema(
    connection_kwargs: dict[str, object], schema: str
) -> psycopg.Connection[Any]:
    """Return an owner connection to a deliberately unmigrated test schema."""
    connection = psycopg.connect(
        dbname=connection_kwargs["db_name"],
        user=connection_kwargs["user"],
        password=connection_kwargs["password"],
        host=connection_kwargs["host"],
        port=connection_kwargs["port"],
        autocommit=True,
    )
    with connection.cursor() as cursor:
        cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        cursor.execute(f'CREATE SCHEMA "{schema}"')
        cursor.execute(f'SET search_path TO "{schema}"')
    return connection


def _awaiting_human_capture(database: PostgresDB) -> int:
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


def test_postgres_interaction_session_round_trip_and_single_open_session(
    postgres_db: PostgresDB,
) -> None:
    capture_id = _awaiting_human_capture(postgres_db)
    expires_at = datetime(2026, 8, 6, 19, 0, tzinfo=UTC)

    requested = postgres_db.create_interaction_session("session-1", capture_id, expires_at)
    active = postgres_db.transition_interaction_session(requested.id, InteractionState.ACTIVE)

    assert requested.state is InteractionState.REQUESTED
    assert active.state is InteractionState.ACTIVE
    assert postgres_db.get_interaction_session("session-1") == active
    assert postgres_db.get_open_interaction_session(capture_id) == active
    with pytest.raises(ValueError, match="open interaction session"):
        postgres_db.create_interaction_session("session-2", capture_id, expires_at)


def test_postgres_interaction_schema_never_persists_viewer_credentials(
    postgres_db: PostgresDB,
) -> None:
    columns = _columns_of(postgres_db, "interaction_sessions")

    assert {"id", "capture_id", "state", "expires_at"} <= columns
    assert "viewer_url" not in columns
    assert "access_token" not in columns


def test_postgres_manual_resolution_commits_capture_outbox_and_session_atomically(
    postgres_db: PostgresDB,
) -> None:
    capture_id = _awaiting_human_capture(postgres_db)
    expires_at = datetime.now(UTC) + timedelta(minutes=10)
    postgres_db.create_interaction_session("session-1", capture_id, expires_at)
    postgres_db.transition_interaction_session("session-1", InteractionState.ACTIVE)
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/challenge",
        final_url="https://example.com/article",
        title="Article",
        elapsed_seconds=3.5,
        content_sha256="a" * 64,
        content="<main>Human-authorized article</main>",
    )

    stored = postgres_db.complete_interaction_session("session-1", observation)

    assert stored is not None
    capture = postgres_db.get_capture(capture_id)
    session = postgres_db.get_interaction_session("session-1")
    assert capture is not None and capture.state is CaptureState.CAPTURED
    assert capture.scrap_id == stored.content_id
    assert session is not None and session.state is InteractionState.RESOLVED
    assert session.closed_at is not None
    assert postgres_db.get_html_content(stored.content_id) == observation.content
    assert postgres_db.list_pending_outbox_events(10)[-1].id == stored.outbox_event_id


def test_postgres_manual_resolution_rejoins_on_the_extraction_topic(
    postgres_db: PostgresDB,
) -> None:
    """The third extraction producer, on the human-remediation path.

    A capture rescued by an operator must rejoin the same extraction queue as
    every automatic capture; routing it elsewhere would leave exactly the pages
    a human had to fight for without searchable text.
    """
    capture_id = _awaiting_human_capture(postgres_db)
    postgres_db.create_interaction_session(
        "session-1", capture_id, datetime.now(UTC) + timedelta(minutes=10)
    )
    postgres_db.transition_interaction_session("session-1", InteractionState.ACTIVE)

    stored = postgres_db.complete_interaction_session(
        "session-1",
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://example.com/challenge",
            final_url="https://example.com/article",
            content_sha256="e" * 64,
            content="<main>Human-authorized article</main>",
        ),
    )

    assert stored is not None
    published = postgres_db.list_pending_outbox_events(10)[-1]
    assert published.id == stored.outbox_event_id
    assert published.topic == SCRAPE_QUEUE_TOPIC


def test_postgres_manual_resolution_rolls_back_every_record_when_outbox_fails(
    postgres_db: PostgresDB,
) -> None:
    capture_id = _awaiting_human_capture(postgres_db)
    postgres_db.create_interaction_session(
        "session-1", capture_id, datetime.now(UTC) + timedelta(minutes=10)
    )
    postgres_db.transition_interaction_session("session-1", InteractionState.ACTIVE)
    postgres_db.connection.execute(
        """
        CREATE FUNCTION reject_manual_outbox_fn() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION 'manual outbox rejected'; END;
        $$ LANGUAGE plpgsql
        """
    )
    postgres_db.connection.execute(
        """
        CREATE TRIGGER reject_manual_outbox BEFORE INSERT ON outbox_events
        FOR EACH ROW EXECUTE FUNCTION reject_manual_outbox_fn()
        """
    )
    observation = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/challenge",
        final_url="https://example.com/article",
        content_sha256="b" * 64,
        content="<main>Article</main>",
    )

    with pytest.raises(psycopg.errors.RaiseException, match="manual outbox rejected"):
        postgres_db.complete_interaction_session("session-1", observation)

    capture = postgres_db.get_capture(capture_id)
    session = postgres_db.get_interaction_session("session-1")
    assert capture is not None and capture.state is CaptureState.AWAITING_HUMAN
    assert session is not None and session.state is InteractionState.ACTIVE
    assert postgres_db.count_scraps() == 0


@pytest.mark.parametrize("terminal_state", [InteractionState.EXPIRED, InteractionState.CANCELLED])
def test_postgres_terminal_interaction_failure_closes_session_and_capture(
    postgres_db: PostgresDB, terminal_state: InteractionState
) -> None:
    capture_id = _awaiting_human_capture(postgres_db)
    postgres_db.create_interaction_session(
        "session-1", capture_id, datetime.now(UTC) + timedelta(minutes=10)
    )
    postgres_db.transition_interaction_session("session-1", InteractionState.ACTIVE)

    session = postgres_db.fail_interaction_session(
        "session-1",
        terminal_state,
        error_code=f"interaction_{terminal_state.value}",
        message=f"Interaction {terminal_state.value}.",
    )

    capture = postgres_db.get_capture(capture_id)
    assert session.state is terminal_state
    assert session.closed_at is not None
    assert capture is not None and capture.state is CaptureState.FAILED
    assert capture.error_code == f"interaction_{terminal_state.value}"
