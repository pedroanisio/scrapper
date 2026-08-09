import json
import logging
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg import Connection

from src.domain.capture_job import (
    CAPTURE_QUEUE_TOPIC,
    SCRAPE_QUEUE_TOPIC,
    CaptureRecord,
    CaptureState,
    CaptureTransition,
    OutboxEvent,
    StoredCapture,
    capture_job_payload,
    validate_transition,
)
from src.domain.interaction_session import (
    InteractionSession,
    InteractionState,
    validate_interaction_transition,
)
from src.services.capture import CaptureObservation, CaptureOutcome

from .base_db import BaseDB
from .database import ContentRow, IDatabase, ScrapRow, ScrapSummaryRow
from .migrations import CORE_POSTGRES_MIGRATIONS, apply_postgres_migrations

logger = logging.getLogger(__name__)

#: Column order for ``_capture_from_row``, which decodes positionally.
#:
#: Spelled out instead of ``SELECT *`` so the projection is nominal rather than
#: physical. Under ``SELECT *`` the decoder's integer indexes track the table's
#: *physical* column order, which is bootstrap DDL order followed by migration
#: registration order -- so inserting a migration ahead of another silently
#: shifted every later field to the wrong slot, decoding a timestamp as a URL
#: with nothing to catch it. Naming the columns makes order irrelevant.
_CAPTURE_COLUMNS = (
    "id, requested_url, final_url, state, outcome, title, elapsed_seconds, "
    "content_sha256, error_code, message, scrap_id, created_at, updated_at, "
    "unresolved_resources, http_status, etag, last_modified, screenshot_key"
)

#: Column order for the ``ScrapRow`` tuple, pinned for the same reason.
_SCRAP_COLUMNS = "id, url, content, timestamp, size, md5_hash"

#: State columns whose values must belong to a domain enum, and whether the
#: column is nullable. ``capture_transitions.from_state`` is null for a
#: capture's opening transition, which has no origin state.
_STATE_CONSTRAINTS: tuple[
    tuple[str, str, type[CaptureState] | type[InteractionState], bool], ...
] = (
    ("capture_jobs", "state", CaptureState, False),
    ("capture_transitions", "from_state", CaptureState, True),
    ("capture_transitions", "to_state", CaptureState, False),
    ("interaction_sessions", "state", InteractionState, False),
)


def _state_check_sql(table: str, column: str, values: list[str], nullable: bool) -> str:
    """Build the idempotent DDL that pins one state column to its enum.

    A ``CHECK`` is used rather than a native ``CREATE TYPE`` enum on purpose:
    adding a member to a Postgres enum is a migration that cannot run in every
    transaction context, while dropping and re-adding a ``CHECK`` is a single
    idempotent statement. Re-created on every boot from the current enum, so a
    new member widens the constraint automatically instead of silently rejecting
    a state the domain now considers legal.

    The values are enum members, not caller input, and are quoted here because
    ``ALTER TABLE`` cannot take a bound parameter in a constraint expression.
    """
    allowed = ", ".join(f"'{value}'" for value in values)
    null_branch = f"{column} IS NULL OR " if nullable else ""
    name = f"{table}_{column}_is_a_known_state"
    return (
        f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}; "
        f"ALTER TABLE {table} ADD CONSTRAINT {name} "
        f"CHECK ({null_branch}{column} IN ({allowed}))"
    )


#: Upper bound on one bulk maintenance sweep. High enough to clear any realistic
#: backlog in a single action, low enough that a runaway cannot hold a
#: transaction open across the whole table.
_BULK_LIMIT = 10_000


class PostgresDB(IDatabase, BaseDB):
    """PostgreSQL persistence adapter."""

    def __init__(
        self,
        db_name: str = "scraped_data",
        user: str = "user",
        password: str = "password",
        host: str = "localhost",
        port: int = 5432,
        *,
        connection: Connection[Any] | None = None,
        schema: str | None = None,
    ) -> None:
        # autocommit=True: without it, any read opens an implicit transaction,
        # transaction() blocks degrade to savepoints inside it, and close()
        # rolls everything back. Writes stay atomic via transaction().
        self.connection = connection or psycopg.connect(
            dbname=db_name,
            user=user,
            password=password,
            host=host,
            port=port,
            autocommit=True,
        )
        # An explicit schema namespaces every unqualified table this adapter
        # creates and queries. The test suite uses it to give each test its own
        # tables inside one shared container; production leaves it unset and
        # gets the connection's default search_path.
        if schema is not None:
            with self.connection.cursor() as cursor:
                cursor.execute(f'SET search_path TO "{schema}"')
        self.create_table()

    def ping(self) -> None:
        """Raise when the configured database cannot execute a trivial query."""
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()

    def create_table(self) -> None:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    CREATE TABLE IF NOT EXISTS scraps (
                        id SERIAL PRIMARY KEY,
                        url TEXT NOT NULL,
                        content TEXT NOT NULL,
                        timestamp TIMESTAMPTZ NOT NULL,
                        size INTEGER NOT NULL,
                        md5_hash TEXT NOT NULL,
                        UNIQUE(url, md5_hash)
                    )
                    """
            )
            cursor.execute(
                """
                    CREATE TABLE IF NOT EXISTS extracted_texts (
                        id SERIAL PRIMARY KEY,
                        scrap_id INTEGER NOT NULL UNIQUE
                            REFERENCES scraps(id) ON DELETE CASCADE,
                        text_content TEXT NOT NULL
                    )
                    """
            )
            cursor.execute(
                """
                    CREATE TABLE IF NOT EXISTS extractors (
                        id SERIAL PRIMARY KEY,
                        name TEXT NOT NULL UNIQUE,
                        scope_kind TEXT NOT NULL,
                        scope_value TEXT NOT NULL,
                        rule_source TEXT NOT NULL,
                        enabled BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at TIMESTAMPTZ NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL
                    )
                    """
            )
            cursor.execute(
                """
                    CREATE TABLE IF NOT EXISTS extraction_results (
                        id SERIAL PRIMARY KEY,
                        scrap_id INTEGER NOT NULL
                            REFERENCES scraps(id) ON DELETE CASCADE,
                        extractor_id INTEGER NOT NULL
                            REFERENCES extractors(id) ON DELETE CASCADE,
                        rule_hash TEXT NOT NULL,
                        records JSONB,
                        errors JSONB NOT NULL,
                        dropped INTEGER NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        UNIQUE(scrap_id, extractor_id)
                    )
                """
            )
            cursor.execute(
                """
                    CREATE TABLE IF NOT EXISTS capture_jobs (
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
                        scrap_id INTEGER UNIQUE REFERENCES scraps(id) ON DELETE SET NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL
                    )
                    """
            )
            cursor.execute(
                """
                    CREATE TABLE IF NOT EXISTS capture_transitions (
                        id SERIAL PRIMARY KEY,
                        capture_id INTEGER NOT NULL
                            REFERENCES capture_jobs(id) ON DELETE CASCADE,
                        from_state TEXT,
                        to_state TEXT NOT NULL,
                        occurred_at TIMESTAMPTZ NOT NULL,
                        error_code TEXT,
                        message TEXT
                    )
                    """
            )
            cursor.execute(
                """
                    CREATE TABLE IF NOT EXISTS outbox_events (
                        id SERIAL PRIMARY KEY,
                        topic TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        created_at TIMESTAMPTZ NOT NULL,
                        published_at TIMESTAMPTZ,
                        last_error TEXT
                    )
                    """
            )
            cursor.execute(
                """
                    CREATE TABLE IF NOT EXISTS interaction_sessions (
                        id TEXT PRIMARY KEY,
                        capture_id INTEGER NOT NULL
                            REFERENCES capture_jobs(id) ON DELETE CASCADE,
                        state TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL,
                        expires_at TIMESTAMPTZ NOT NULL,
                        closed_at TIMESTAMPTZ,
                        error_code TEXT,
                        message TEXT
                    )
                    """
            )
            cursor.execute(
                """
                    CREATE UNIQUE INDEX IF NOT EXISTS one_open_interaction_per_capture
                    ON interaction_sessions(capture_id)
                    WHERE state IN ('requested', 'active')
                    """
            )
            cursor.execute(
                """
                    INSERT INTO capture_jobs (
                        requested_url, final_url, state, outcome, content_sha256,
                        scrap_id, created_at, updated_at
                    )
                    SELECT
                        s.url,
                        s.url,
                        CASE WHEN EXISTS (
                            SELECT 1 FROM extracted_texts AS et WHERE et.scrap_id = s.id
                        ) THEN 'ready' ELSE 'captured' END,
                        'captured',
                        s.md5_hash,
                        s.id,
                        s.timestamp,
                        s.timestamp
                    FROM scraps AS s
                    WHERE NOT EXISTS (
                        SELECT 1 FROM capture_jobs AS cj WHERE cj.scrap_id = s.id
                    )
                    """
            )
            cursor.execute(
                """
                    INSERT INTO capture_transitions (
                        capture_id, from_state, to_state, occurred_at
                    )
                    SELECT cj.id, NULL, cj.state, cj.created_at
                    FROM capture_jobs AS cj
                    WHERE NOT EXISTS (
                        SELECT 1 FROM capture_transitions AS ct WHERE ct.capture_id = cj.id
                    )
                    """
            )
        apply_postgres_migrations(self.connection, "core", CORE_POSTGRES_MIGRATIONS)
        self._enforce_state_constraints()

    def _enforce_state_constraints(self) -> None:
        """Pin every state column to its domain enum at the database level.

        Runs after the migration ladder so the columns exist, and after the
        backfill inserts above so no pre-existing row can violate the constraint
        being added. Each statement is idempotent (drop-then-add), which is what
        makes this safe to run on every boot and safe for the several Compose
        services that construct an adapter concurrently.

        Deliberately not a versioned migration: the allowed set is derived from
        the Python enum, so it must be re-evaluated whenever the enum changes
        rather than frozen at the version that introduced it. A ladder entry
        would pin the member list as it stood that day.
        """
        with self.connection.transaction(), self.connection.cursor() as cursor:
            for table, column, enum, nullable in _STATE_CONSTRAINTS:
                cursor.execute(
                    _state_check_sql(table, column, [member.value for member in enum], nullable)
                )

    def store_scrap(self, url: str, content: str) -> int | None:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    INSERT INTO scraps (url, content, timestamp, size, md5_hash)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (url, md5_hash) DO NOTHING
                    RETURNING id
                    """,
                (
                    url,
                    content,
                    datetime.now(UTC),
                    len(content),
                    self.generate_content_hash(content),
                ),
            )
            row = cursor.fetchone()
        return int(row[0]) if row else None

    @staticmethod
    def _capture_from_row(row: tuple[Any, ...]) -> CaptureRecord:
        return CaptureRecord(
            id=int(row[0]),
            requested_url=str(row[1]),
            final_url=str(row[2]) if row[2] is not None else None,
            state=CaptureState(str(row[3])),
            outcome=CaptureOutcome(str(row[4])) if row[4] is not None else None,
            title=str(row[5]),
            elapsed_seconds=float(row[6]),
            content_sha256=str(row[7]) if row[7] is not None else None,
            error_code=str(row[8]) if row[8] is not None else None,
            message=str(row[9]) if row[9] is not None else None,
            scrap_id=int(row[10]) if row[10] is not None else None,
            created_at=row[11],
            updated_at=row[12],
            unresolved_resources=tuple(row[13]) if len(row) > 13 and row[13] else (),
            http_status=int(row[14]) if len(row) > 14 and row[14] is not None else None,
            etag=str(row[15]) if len(row) > 15 and row[15] is not None else None,
            last_modified=str(row[16]) if len(row) > 16 and row[16] is not None else None,
            screenshot_key=str(row[17]) if len(row) > 17 and row[17] is not None else None,
        )

    def create_capture(self, requested_url: str) -> CaptureRecord:
        now = datetime.now(UTC)
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    INSERT INTO capture_jobs (requested_url, state, created_at, updated_at)
                    VALUES (%s, %s, %s, %s)
                    RETURNING id
                    """,
                (requested_url, CaptureState.QUEUED, now, now),
            )
            row = cursor.fetchone()
            assert row is not None
            capture_id = int(row[0])
            cursor.execute(
                """
                    INSERT INTO capture_transitions
                        (capture_id, from_state, to_state, occurred_at)
                    VALUES (%s, NULL, %s, %s)
                    """,
                (capture_id, CaptureState.QUEUED, now),
            )
        capture = self.get_capture(capture_id)
        assert capture is not None
        return capture

    def enqueue_capture(self, requested_url: str) -> tuple[CaptureRecord, int]:
        """Create a queued capture and its dispatch event in one transaction.

        The capture row and the outbox event commit together so a job is never
        visible as QUEUED without a matching event to drive it (and vice versa).
        """
        now = datetime.now(UTC)
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    INSERT INTO capture_jobs (requested_url, state, created_at, updated_at)
                    VALUES (%s, %s, %s, %s)
                    RETURNING id
                    """,
                (requested_url, CaptureState.QUEUED, now, now),
            )
            row = cursor.fetchone()
            assert row is not None
            capture_id = int(row[0])
            cursor.execute(
                """
                    INSERT INTO capture_transitions
                        (capture_id, from_state, to_state, occurred_at)
                    VALUES (%s, NULL, %s, %s)
                    """,
                (capture_id, CaptureState.QUEUED, now),
            )
            cursor.execute(
                """
                    INSERT INTO outbox_events (topic, payload, created_at)
                    VALUES (%s, '', %s)
                    RETURNING id
                    """,
                (CAPTURE_QUEUE_TOPIC, now),
            )
            outbox_row = cursor.fetchone()
            assert outbox_row is not None
            outbox_event_id = int(outbox_row[0])
            cursor.execute(
                "UPDATE outbox_events SET payload = %s WHERE id = %s",
                (
                    capture_job_payload(
                        event_id=outbox_event_id,
                        capture_id=capture_id,
                        requested_url=requested_url,
                    ),
                    outbox_event_id,
                ),
            )
        capture = self.get_capture(capture_id)
        assert capture is not None
        return capture, outbox_event_id

    def get_capture(self, capture_id: int) -> CaptureRecord | None:
        row = self._fetchone(
            f"SELECT {_CAPTURE_COLUMNS} FROM capture_jobs WHERE id = %s", (capture_id,)
        )
        return self._capture_from_row(row) if row else None

    def list_captures_in_state(self, state: CaptureState, limit: int) -> list[CaptureRecord]:
        """Return the oldest captures sitting in one state.

        Oldest-first because the maintenance question is always "what has been
        stuck longest", not "what happened most recently".
        """
        rows = self._fetchall(
            f"SELECT {_CAPTURE_COLUMNS} FROM capture_jobs "
            "WHERE state = %s ORDER BY updated_at ASC LIMIT %s",
            (state, limit),
        )
        return [self._capture_from_row(row) for row in rows]

    def count_captures_in_state(self, state: CaptureState) -> int:
        """Count every capture in one state.

        Distinct from ``len(list_captures_in_state(...))``: that is bounded by a
        display limit, so it would under-report a backlog larger than the page
        an operator is looking at.
        """
        row = self._fetchone("SELECT COUNT(*) FROM capture_jobs WHERE state = %s", (state,))
        return int(row[0]) if row else 0

    def fail_captures_awaiting_human(self, *, error_code: str, message: str) -> int:
        """Fail every capture parked on a human challenge; return how many.

        ``AWAITING_HUMAN`` is the one non-terminal state with no automatic
        escape: a capture waits there until a person clears the challenge. That
        is right for a page worth rescuing, but a crawl can park dozens, and
        clearing each by hand only to let the crawl settle is not a workflow.

        A parked capture may or may not have an open interaction session, and
        the two need different paths. With a session, ``fail_interaction_session``
        settles the session and its capture in one transaction — failing the
        capture alone would leave an ``active`` row behind, and the partial
        unique index that permits one open session per capture would then block
        every future attempt on that page forever. Without a session, the plain
        validated transition is enough.

        Rows are handled independently so one failure cannot hide the rest,
        matching ``reap_expired_sessions``. The result stays recoverable:
        ``FAILED -> CAPTURED`` remains legal, so a capture abandoned by mistake
        can be requeued rather than re-crawled.
        """
        failed = 0
        for capture in self.list_captures_in_state(CaptureState.AWAITING_HUMAN, limit=_BULK_LIMIT):
            try:
                session = self.get_open_interaction_session(capture.id)
                if session is None:
                    self.transition_capture(
                        capture.id,
                        CaptureState.FAILED,
                        error_code=error_code,
                        message=message,
                    )
                else:
                    # A session still at REQUESTED never reached ACTIVE, and
                    # CANCELLED is reachable only from ACTIVE. Recording FAILED
                    # is the honest outcome for a session whose browser never
                    # came up, and it frees the capture either way.
                    intent = (
                        InteractionState.FAILED
                        if session.state is InteractionState.REQUESTED
                        else InteractionState.CANCELLED
                    )
                    self.fail_interaction_session(
                        session.id,
                        intent,
                        error_code=error_code,
                        message=message,
                    )
            except Exception:
                logger.exception("Failed to abandon capture %s", capture.id)
                continue
            failed += 1
        return failed

    def get_capture_for_scrap(self, content_id: int) -> CaptureRecord | None:
        row = self._fetchone(
            f"SELECT {_CAPTURE_COLUMNS} FROM capture_jobs WHERE scrap_id = %s", (content_id,)
        )
        return self._capture_from_row(row) if row else None

    def get_latest_capture_for_url(self, requested_url: str) -> CaptureRecord | None:
        """Return the latest reusable capture evidence for conditional refetching."""
        row = self._fetchone(
            f"""
                SELECT {_CAPTURE_COLUMNS} FROM capture_jobs
                WHERE requested_url = %s AND scrap_id IS NOT NULL
                ORDER BY id DESC LIMIT 1
            """,
            (requested_url,),
        )
        return self._capture_from_row(row) if row else None

    def get_capture_transitions(self, capture_id: int) -> list[CaptureTransition]:
        rows = self._fetchall(
            """
                SELECT id, capture_id, from_state, to_state, occurred_at, error_code, message
                FROM capture_transitions WHERE capture_id = %s ORDER BY id
                """,
            (capture_id,),
        )
        return [
            CaptureTransition(
                id=int(row[0]),
                capture_id=int(row[1]),
                from_state=CaptureState(row[2]) if row[2] is not None else None,
                to_state=CaptureState(row[3]),
                occurred_at=row[4],
                error_code=str(row[5]) if row[5] is not None else None,
                message=str(row[6]) if row[6] is not None else None,
            )
            for row in rows
        ]

    @staticmethod
    def _interaction_from_row(row: tuple[Any, ...]) -> InteractionSession:
        return InteractionSession(
            id=str(row[0]),
            capture_id=int(row[1]),
            state=InteractionState(str(row[2])),
            created_at=row[3],
            updated_at=row[4],
            expires_at=row[5],
            closed_at=row[6],
            error_code=str(row[7]) if row[7] is not None else None,
            message=str(row[8]) if row[8] is not None else None,
        )

    def create_interaction_session(
        self, session_id: str, capture_id: int, expires_at: datetime
    ) -> InteractionSession:
        capture = self.get_capture(capture_id)
        if capture is None:
            raise KeyError(f"Capture {capture_id} does not exist")
        if capture.state is not CaptureState.AWAITING_HUMAN:
            raise ValueError("Capture is not awaiting human interaction")
        now = datetime.now(UTC)
        try:
            with self.connection.transaction(), self.connection.cursor() as cursor:
                cursor.execute(
                    """
                        INSERT INTO interaction_sessions (
                            id, capture_id, state, created_at, updated_at, expires_at
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                    (
                        session_id,
                        capture_id,
                        InteractionState.REQUESTED,
                        now,
                        now,
                        expires_at,
                    ),
                )
        except psycopg.IntegrityError as exc:
            if self.get_open_interaction_session(capture_id) is not None:
                raise ValueError("Capture already has an open interaction session") from exc
            raise
        session = self.get_interaction_session(session_id)
        assert session is not None
        return session

    def get_interaction_session(self, session_id: str) -> InteractionSession | None:
        row = self._fetchone(
            """
                SELECT id, capture_id, state, created_at, updated_at, expires_at,
                       closed_at, error_code, message
                FROM interaction_sessions WHERE id = %s
                """,
            (session_id,),
        )
        return self._interaction_from_row(row) if row else None

    def list_open_interaction_sessions(self) -> list[InteractionSession]:
        """Return every session still holding a capture, newest first.

        The partial unique index means one open row blocks all further
        interaction on its capture, so the operator desk needs to see these
        without already knowing a session id.
        """
        rows = self._fetchall(
            """
                SELECT id, capture_id, state, created_at, updated_at, expires_at,
                       closed_at, error_code, message
                FROM interaction_sessions
                WHERE state IN (%s, %s)
                ORDER BY created_at DESC
                """,
            (InteractionState.REQUESTED, InteractionState.ACTIVE),
        )
        return [self._interaction_from_row(row) for row in rows]

    def get_open_interaction_session(self, capture_id: int) -> InteractionSession | None:
        row = self._fetchone(
            """
                SELECT id, capture_id, state, created_at, updated_at, expires_at,
                       closed_at, error_code, message
                FROM interaction_sessions
                WHERE capture_id = %s AND state IN (%s, %s)
                ORDER BY created_at DESC LIMIT 1
                """,
            (capture_id, InteractionState.REQUESTED, InteractionState.ACTIVE),
        )
        return self._interaction_from_row(row) if row else None

    def transition_interaction_session(
        self,
        session_id: str,
        state: InteractionState,
        *,
        error_code: str | None = None,
        message: str | None = None,
    ) -> InteractionSession:
        current = self.get_interaction_session(session_id)
        if current is None:
            raise KeyError(f"Interaction session {session_id} does not exist")
        validate_interaction_transition(current.state, state)
        now = datetime.now(UTC)
        open_states = {InteractionState.REQUESTED, InteractionState.ACTIVE}
        closed_at = now if state not in open_states else None
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    UPDATE interaction_sessions
                    SET state = %s, updated_at = %s, closed_at = %s,
                        error_code = %s, message = %s
                    WHERE id = %s
                    """,
                (state, now, closed_at, error_code, message, session_id),
            )
        updated = self.get_interaction_session(session_id)
        assert updated is not None
        return updated

    def complete_interaction_session(
        self, session_id: str, observation: CaptureObservation
    ) -> StoredCapture | None:
        session = self.get_interaction_session(session_id)
        if session is None:
            raise KeyError(f"Interaction session {session_id} does not exist")
        validate_interaction_transition(session.state, InteractionState.RESOLVED)
        capture = self.get_capture(session.capture_id)
        if capture is None:
            raise KeyError(f"Capture {session.capture_id} does not exist")
        validate_transition(capture.state, CaptureState.CAPTURED)
        if observation.outcome is not CaptureOutcome.CAPTURED or observation.content is None:
            raise ValueError("Manual resolution requires captured page content")
        now = datetime.now(UTC)
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    INSERT INTO scraps (url, content, timestamp, size, md5_hash)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (url, md5_hash) DO NOTHING
                    RETURNING id
                    """,
                (
                    observation.requested_url,
                    observation.content,
                    now,
                    len(observation.content),
                    self.generate_content_hash(observation.content),
                ),
            )
            scrap_row = cursor.fetchone()
            if scrap_row is None:
                return None
            content_id = int(scrap_row[0])
            cursor.execute(
                """
                    UPDATE capture_jobs
                    SET final_url = %s, state = %s, outcome = %s, title = %s,
                        elapsed_seconds = %s, content_sha256 = %s,
                        unresolved_resources = %s::jsonb, http_status = %s, etag = %s,
                        last_modified = %s, error_code = NULL,
                        message = NULL, scrap_id = %s, updated_at = %s
                    WHERE id = %s
                    """,
                (
                    observation.final_url,
                    CaptureState.CAPTURED,
                    observation.outcome,
                    observation.title,
                    observation.elapsed_seconds,
                    observation.content_sha256,
                    json.dumps(observation.unresolved_resources),
                    observation.http_status,
                    observation.etag,
                    observation.last_modified,
                    content_id,
                    now,
                    capture.id,
                ),
            )
            cursor.execute(
                """
                    INSERT INTO capture_transitions
                        (capture_id, from_state, to_state, occurred_at)
                    VALUES (%s, %s, %s, %s)
                    """,
                (capture.id, capture.state, CaptureState.CAPTURED, now),
            )
            cursor.execute(
                """
                    INSERT INTO outbox_events (topic, payload, created_at)
                    VALUES (%s, '', %s)
                    RETURNING id
                    """,
                (SCRAPE_QUEUE_TOPIC, now),
            )
            outbox_row = cursor.fetchone()
            assert outbox_row is not None
            outbox_event_id = int(outbox_row[0])
            cursor.execute(
                "UPDATE outbox_events SET payload = %s WHERE id = %s",
                (
                    json.dumps(
                        {
                            "version": 1,
                            "event_id": outbox_event_id,
                            "capture_id": capture.id,
                            "content_id": content_id,
                        },
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                    outbox_event_id,
                ),
            )
            cursor.execute(
                """
                    UPDATE interaction_sessions
                    SET state = %s, updated_at = %s, closed_at = %s,
                        error_code = NULL, message = NULL
                    WHERE id = %s
                    """,
                (InteractionState.RESOLVED, now, now, session_id),
            )
        return StoredCapture(content_id=content_id, outbox_event_id=outbox_event_id)

    def fail_interaction_session(
        self,
        session_id: str,
        state: InteractionState,
        *,
        error_code: str,
        message: str,
    ) -> InteractionSession:
        if state not in {
            InteractionState.EXPIRED,
            InteractionState.CANCELLED,
            InteractionState.FAILED,
        }:
            raise ValueError("Interaction failure requires a terminal failure state")
        session = self.get_interaction_session(session_id)
        if session is None:
            raise KeyError(f"Interaction session {session_id} does not exist")
        validate_interaction_transition(session.state, state)
        capture = self.get_capture(session.capture_id)
        if capture is None:
            raise KeyError(f"Capture {session.capture_id} does not exist")
        validate_transition(capture.state, CaptureState.FAILED)
        now = datetime.now(UTC)
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    UPDATE interaction_sessions
                    SET state = %s, updated_at = %s, closed_at = %s,
                        error_code = %s, message = %s
                    WHERE id = %s
                    """,
                (state, now, now, error_code, message, session_id),
            )
            cursor.execute(
                """
                    UPDATE capture_jobs
                    SET state = %s, error_code = %s, message = %s, updated_at = %s
                    WHERE id = %s
                    """,
                (CaptureState.FAILED, error_code, message, now, capture.id),
            )
            cursor.execute(
                """
                    INSERT INTO capture_transitions
                        (capture_id, from_state, to_state, occurred_at, error_code, message)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                (
                    capture.id,
                    capture.state,
                    CaptureState.FAILED,
                    now,
                    error_code,
                    message,
                ),
            )
        updated = self.get_interaction_session(session_id)
        assert updated is not None
        return updated

    def transition_capture(
        self,
        capture_id: int,
        state: CaptureState,
        *,
        outcome: CaptureOutcome | None = None,
        final_url: str | None = None,
        title: str | None = None,
        elapsed_seconds: float | None = None,
        content_sha256: str | None = None,
        unresolved_resources: tuple[str, ...] | None = None,
        http_status: int | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        screenshot_key: str | None = None,
        error_code: str | None = None,
        message: str | None = None,
    ) -> CaptureRecord:
        current = self.get_capture(capture_id)
        if current is None:
            raise KeyError(f"Capture {capture_id} does not exist")
        validate_transition(current.state, state)
        now = datetime.now(UTC)
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    UPDATE capture_jobs
                    SET state = %s, outcome = COALESCE(%s, outcome),
                        final_url = COALESCE(%s, final_url), title = COALESCE(%s, title),
                        elapsed_seconds = COALESCE(%s, elapsed_seconds),
                        content_sha256 = COALESCE(%s, content_sha256),
                        unresolved_resources = COALESCE(%s::jsonb, unresolved_resources),
                        http_status = COALESCE(%s, http_status), etag = COALESCE(%s, etag),
                        last_modified = COALESCE(%s, last_modified),
                        screenshot_key = COALESCE(%s, screenshot_key),
                        error_code = %s, message = %s, updated_at = %s
                    WHERE id = %s
                    """,
                (
                    state,
                    outcome,
                    final_url,
                    title,
                    elapsed_seconds,
                    content_sha256,
                    json.dumps(unresolved_resources) if unresolved_resources is not None else None,
                    http_status,
                    etag,
                    last_modified,
                    screenshot_key,
                    error_code,
                    message,
                    now,
                    capture_id,
                ),
            )
            cursor.execute(
                """
                    INSERT INTO capture_transitions
                        (capture_id, from_state, to_state, occurred_at, error_code, message)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                (capture_id, current.state, state, now, error_code, message),
            )
        updated = self.get_capture(capture_id)
        assert updated is not None
        return updated

    def complete_capture(
        self,
        capture_id: int,
        observation: CaptureObservation,
        *,
        screenshot_key: str | None = None,
    ) -> StoredCapture | None:
        current = self.get_capture(capture_id)
        if current is None:
            raise KeyError(f"Capture {capture_id} does not exist")
        validate_transition(current.state, CaptureState.CAPTURED)
        assert observation.content is not None
        now = datetime.now(UTC)
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    INSERT INTO scraps (url, content, timestamp, size, md5_hash)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (url, md5_hash) DO NOTHING
                    RETURNING id
                    """,
                (
                    observation.requested_url,
                    observation.content,
                    now,
                    len(observation.content),
                    self.generate_content_hash(observation.content),
                ),
            )
            scrap_row = cursor.fetchone()
            if scrap_row is None:
                return None
            content_id = int(scrap_row[0])
            cursor.execute(
                """
                    UPDATE capture_jobs
                    SET final_url = %s, state = %s, outcome = %s, title = %s,
                        elapsed_seconds = %s, content_sha256 = %s,
                        unresolved_resources = %s::jsonb, http_status = %s, etag = %s,
                        last_modified = %s, screenshot_key = COALESCE(%s, screenshot_key),
                        error_code = NULL,
                        message = NULL, scrap_id = %s, updated_at = %s
                    WHERE id = %s
                    """,
                (
                    observation.final_url,
                    CaptureState.CAPTURED,
                    observation.outcome,
                    observation.title,
                    observation.elapsed_seconds,
                    observation.content_sha256,
                    json.dumps(observation.unresolved_resources),
                    observation.http_status,
                    observation.etag,
                    observation.last_modified,
                    screenshot_key,
                    content_id,
                    now,
                    capture_id,
                ),
            )
            cursor.execute(
                """
                    INSERT INTO capture_transitions
                        (capture_id, from_state, to_state, occurred_at)
                    VALUES (%s, %s, %s, %s)
                    """,
                (capture_id, current.state, CaptureState.CAPTURED, now),
            )
            cursor.execute(
                """
                    INSERT INTO outbox_events (topic, payload, created_at)
                    VALUES (%s, '', %s)
                    RETURNING id
                    """,
                (SCRAPE_QUEUE_TOPIC, now),
            )
            outbox_row = cursor.fetchone()
            assert outbox_row is not None
            outbox_event_id = int(outbox_row[0])
            payload = json.dumps(
                {
                    "version": 1,
                    "event_id": outbox_event_id,
                    "capture_id": capture_id,
                    "content_id": content_id,
                },
                separators=(",", ":"),
                sort_keys=True,
            )
            cursor.execute(
                "UPDATE outbox_events SET payload = %s WHERE id = %s",
                (payload, outbox_event_id),
            )
        return StoredCapture(content_id=content_id, outbox_event_id=outbox_event_id)

    def list_pending_outbox_events(self, limit: int) -> list[OutboxEvent]:
        rows = self._fetchall(
            """
                SELECT id, topic, payload, attempts, created_at, published_at, last_error
                FROM outbox_events WHERE published_at IS NULL ORDER BY id LIMIT %s
                """,
            (limit,),
        )
        return [OutboxEvent(*row) for row in rows]

    def count_pending_outbox_events(self) -> int:
        """Count unpublished events so the desk can show dispatcher backlog."""
        row = self._fetchone("SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL", ())
        return int(row[0]) if row else 0

    def delete_published_outbox_events(self) -> int:
        """Drop already-published events and report how many were removed.

        Published rows are pure history: the dispatcher only ever selects
        ``published_at IS NULL``, so nothing reads them again and the table
        would otherwise grow without bound.
        """
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute("DELETE FROM outbox_events WHERE published_at IS NOT NULL")
            return int(cursor.rowcount)

    def mark_outbox_published(self, event_id: int) -> None:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    UPDATE outbox_events
                    SET published_at = %s, attempts = attempts + 1, last_error = NULL
                    WHERE id = %s AND published_at IS NULL
                    """,
                (datetime.now(UTC), event_id),
            )

    def mark_outbox_failed(self, event_id: int, error_code: str) -> None:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    UPDATE outbox_events SET attempts = attempts + 1, last_error = %s
                    WHERE id = %s AND published_at IS NULL
                    """,
                (error_code, event_id),
            )

    def begin_extraction(self, content_id: int) -> CaptureRecord | None:
        capture = self.get_capture_for_scrap(content_id)
        if capture is None:
            return None
        if capture.state in {CaptureState.READY, CaptureState.FAILED}:
            capture = self.transition_capture(capture.id, CaptureState.CAPTURED)
        if capture.state is CaptureState.CAPTURED:
            capture = self.transition_capture(capture.id, CaptureState.EXTRACTING)
        return capture

    def complete_extraction(self, content_id: int, text_content: str) -> CaptureRecord | None:
        capture = self.get_capture_for_scrap(content_id)
        if capture is None:
            self.store_extracted_text(content_id, text_content)
            return None
        validate_transition(capture.state, CaptureState.READY)
        now = datetime.now(UTC)
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    INSERT INTO extracted_texts (scrap_id, text_content)
                    VALUES (%s, %s)
                    ON CONFLICT (scrap_id)
                    DO UPDATE SET text_content = excluded.text_content
                    """,
                (content_id, text_content),
            )
            cursor.execute(
                """
                    UPDATE capture_jobs
                    SET state = %s, error_code = NULL, message = NULL, updated_at = %s
                    WHERE id = %s
                    """,
                (CaptureState.READY, now, capture.id),
            )
            cursor.execute(
                """
                    INSERT INTO capture_transitions
                        (capture_id, from_state, to_state, occurred_at)
                    VALUES (%s, %s, %s, %s)
                    """,
                (capture.id, capture.state, CaptureState.READY, now),
            )
        return self.get_capture(capture.id)

    def fail_extraction(
        self, content_id: int, *, error_code: str, message: str
    ) -> CaptureRecord | None:
        capture = self.get_capture_for_scrap(content_id)
        if capture is None:
            return None
        return self.transition_capture(
            capture.id, CaptureState.FAILED, error_code=error_code, message=message
        )

    def enqueue_extraction(self, content_id: int) -> int | None:
        capture = self.get_capture_for_scrap(content_id)
        if capture is None:
            return None
        requires_transition = capture.state is not CaptureState.CAPTURED
        if requires_transition:
            validate_transition(capture.state, CaptureState.CAPTURED)
        now = datetime.now(UTC)
        with self.connection.transaction(), self.connection.cursor() as cursor:
            if requires_transition:
                cursor.execute(
                    """
                        UPDATE capture_jobs
                        SET state = %s, error_code = NULL, message = NULL, updated_at = %s
                        WHERE id = %s
                        """,
                    (CaptureState.CAPTURED, now, capture.id),
                )
                cursor.execute(
                    """
                        INSERT INTO capture_transitions
                            (capture_id, from_state, to_state, occurred_at)
                        VALUES (%s, %s, %s, %s)
                        """,
                    (capture.id, capture.state, CaptureState.CAPTURED, now),
                )
            cursor.execute(
                """
                    INSERT INTO outbox_events (topic, payload, created_at)
                    VALUES (%s, '', %s)
                    RETURNING id
                    """,
                (SCRAPE_QUEUE_TOPIC, now),
            )
            row = cursor.fetchone()
            assert row is not None
            event_id = int(row[0])
            payload = json.dumps(
                {
                    "version": 1,
                    "event_id": event_id,
                    "capture_id": capture.id,
                    "content_id": content_id,
                },
                separators=(",", ":"),
                sort_keys=True,
            )
            cursor.execute(
                "UPDATE outbox_events SET payload = %s WHERE id = %s", (payload, event_id)
            )
        return event_id

    def store_extracted_text(self, content_id: int, text_content: str) -> None:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    INSERT INTO extracted_texts (scrap_id, text_content)
                    VALUES (%s, %s)
                    ON CONFLICT (scrap_id)
                    DO UPDATE SET text_content = excluded.text_content
                    """,
                (content_id, text_content),
            )

    def _fetchone(self, query: str, parameters: tuple[object, ...]) -> tuple[Any, ...] | None:
        with self.connection.cursor() as cursor:
            cursor.execute(query, parameters)
            return cursor.fetchone()

    def _fetchall(self, query: str, parameters: tuple[object, ...]) -> list[Any]:
        with self.connection.cursor() as cursor:
            cursor.execute(query, parameters)
            return list(cursor.fetchall())

    def get_html_content(self, content_id: int) -> str | None:
        row = self._fetchone("SELECT content FROM scraps WHERE id = %s", (content_id,))
        return str(row[0]) if row else None

    def get_scrap_url(self, content_id: int) -> str | None:
        row = self._fetchone("SELECT url FROM scraps WHERE id = %s", (content_id,))
        return str(row[0]) if row else None

    def get_all_scraps(self, page: int, per_page: int) -> list[ScrapRow]:
        return self._fetchall(
            f"SELECT {_SCRAP_COLUMNS} FROM scraps ORDER BY id LIMIT %s OFFSET %s",
            (per_page, (page - 1) * per_page),
        )

    def get_scrap_by_url(self, url: str, page: int, per_page: int) -> list[ScrapRow]:
        return self._fetchall(
            f"SELECT {_SCRAP_COLUMNS} FROM scraps WHERE url = %s ORDER BY id LIMIT %s OFFSET %s",
            (url, per_page, (page - 1) * per_page),
        )

    def search_scrap_by_url(self, url: str, page: int, per_page: int) -> list[ScrapRow]:
        return self._fetchall(
            f"SELECT {_SCRAP_COLUMNS} FROM scraps WHERE url LIKE %s ORDER BY id LIMIT %s OFFSET %s",
            (f"%{url}%", per_page, (page - 1) * per_page),
        )

    def count_scraps(self, url_contains: str | None = None) -> int:
        if url_contains is None:
            row = self._fetchone("SELECT COUNT(*) FROM scraps", ())
        else:
            row = self._fetchone(
                "SELECT COUNT(*) FROM scraps WHERE url LIKE %s", (f"%{url_contains}%",)
            )
        return int(row[0]) if row else 0

    def count_extracted_texts(self) -> int:
        row = self._fetchone("SELECT COUNT(*) FROM extracted_texts", ())
        return int(row[0]) if row else 0

    def get_scrap_by_id(self, content_id: int) -> ScrapRow | None:
        row = self._fetchone(
            "SELECT id, url, content, timestamp, size, md5_hash FROM scraps WHERE id = %s",
            (content_id,),
        )
        return (row[0], row[1], row[2], row[3], row[4], row[5]) if row else None

    def delete_scrap(self, content_id: int) -> bool:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute("DELETE FROM scraps WHERE id = %s", (content_id,))
            return cursor.rowcount > 0

    def list_scrap_summaries(
        self, page: int, per_page: int, url_contains: str | None = None
    ) -> list[ScrapSummaryRow]:
        query = """
            SELECT s.id, s.url, s.timestamp, s.size,
                   COALESCE(
                       cj.state,
                       CASE WHEN EXISTS (
                           SELECT 1 FROM extracted_texts AS et WHERE et.scrap_id = s.id
                       ) THEN 'ready' ELSE 'captured' END
                   )
            FROM scraps AS s
            LEFT JOIN capture_jobs AS cj ON cj.scrap_id = s.id
            {where}
            ORDER BY s.id DESC
            LIMIT %s OFFSET %s
            """
        offset = (page - 1) * per_page
        if url_contains is None:
            rows = self._fetchall(query.format(where=""), (per_page, offset))
        else:
            rows = self._fetchall(
                query.format(where="WHERE s.url LIKE %s"),
                (f"%{url_contains}%", per_page, offset),
            )
        return [(row[0], row[1], row[2], row[3], CaptureState(str(row[4]))) for row in rows]

    def get_text_content_by_url(self, url: str) -> str | None:
        row = self._fetchone(
            """
            SELECT et.text_content
            FROM scraps AS s
            JOIN extracted_texts AS et ON s.id = et.scrap_id
            WHERE s.url = %s
            ORDER BY s.id DESC
            LIMIT 1
            """,
            (url,),
        )
        return str(row[0]) if row else None

    def get_extracted_text(self, content_id: int) -> str | None:
        row = self._fetchone(
            "SELECT text_content FROM extracted_texts WHERE scrap_id = %s", (content_id,)
        )
        return str(row[0]) if row else None

    def list_all_content(self) -> list[ContentRow]:
        return self._fetchall("SELECT id, url, content FROM scraps ORDER BY id", ())

    def get_all_extracted_texts(self) -> list[ContentRow]:
        return self._fetchall(
            """
            SELECT et.scrap_id, s.url, et.text_content
            FROM extracted_texts AS et
            JOIN scraps AS s ON et.scrap_id = s.id
            ORDER BY et.scrap_id
            """,
            (),
        )

    def close(self) -> None:
        self.connection.close()
