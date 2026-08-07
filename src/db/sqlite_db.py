import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from src.domain.capture_job import (
    CAPTURE_QUEUE_TOPIC,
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
from .migrations import CORE_SQLITE_MIGRATIONS, apply_sqlite_migrations


class SQLiteDB(IDatabase, BaseDB):
    """SQLite persistence adapter for local and single-process deployments."""

    def __init__(self, db_name: str | Path = "scraped_data.db") -> None:
        self.db_name = Path(db_name)
        # API handlers run sync DB calls in a threadpool, so the connection must
        # be usable off its creation thread. Safe only when the sqlite3 module is
        # built serialized (threadsafety == 3, the CPython default).
        self.connection = sqlite3.connect(self.db_name, check_same_thread=sqlite3.threadsafety != 3)
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.create_table()

    def ping(self) -> None:
        """Raise when the configured database cannot execute a trivial query."""
        self.connection.execute("SELECT 1").fetchone()

    def create_table(self) -> None:
        with self.connection:
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS scraps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT NOT NULL,
                    content TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    md5_hash TEXT NOT NULL,
                    UNIQUE(url, md5_hash)
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS extracted_texts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scrap_id INTEGER NOT NULL UNIQUE
                        REFERENCES scraps(id) ON DELETE CASCADE,
                    text_content TEXT NOT NULL
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS capture_jobs (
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
                    scrap_id INTEGER UNIQUE REFERENCES scraps(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS capture_transitions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    capture_id INTEGER NOT NULL
                        REFERENCES capture_jobs(id) ON DELETE CASCADE,
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    error_code TEXT,
                    message TEXT
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    published_at TEXT,
                    last_error TEXT
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS interaction_sessions (
                    id TEXT PRIMARY KEY,
                    capture_id INTEGER NOT NULL
                        REFERENCES capture_jobs(id) ON DELETE CASCADE,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    closed_at TEXT,
                    error_code TEXT,
                    message TEXT
                )
                """
            )
            self.connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS one_open_interaction_per_capture
                ON interaction_sessions(capture_id)
                WHERE state IN ('requested', 'active')
                """
            )
            self.connection.execute(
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
            self.connection.execute(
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
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS extractors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    scope_kind TEXT NOT NULL,
                    scope_value TEXT NOT NULL,
                    rule_source TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS extraction_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scrap_id INTEGER NOT NULL
                        REFERENCES scraps(id) ON DELETE CASCADE,
                    extractor_id INTEGER NOT NULL
                        REFERENCES extractors(id) ON DELETE CASCADE,
                    rule_hash TEXT NOT NULL,
                    records TEXT,
                    errors TEXT NOT NULL,
                    dropped INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(scrap_id, extractor_id)
                )
                """
            )
        apply_sqlite_migrations(self.connection, "core", CORE_SQLITE_MIGRATIONS)

    def store_scrap(self, url: str, content: str) -> int | None:
        try:
            with self.connection:
                cursor = self.connection.execute(
                    """
                    INSERT INTO scraps (url, content, timestamp, size, md5_hash)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        url,
                        content,
                        datetime.now(UTC).isoformat(),
                        len(content),
                        self.generate_content_hash(content),
                    ),
                )
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            return None

    @staticmethod
    def _capture_from_row(row: tuple[object, ...]) -> CaptureRecord:
        return CaptureRecord(
            id=int(cast(int, row[0])),
            requested_url=str(row[1]),
            final_url=str(row[2]) if row[2] is not None else None,
            state=CaptureState(str(row[3])),
            outcome=CaptureOutcome(str(row[4])) if row[4] is not None else None,
            title=str(row[5]),
            elapsed_seconds=float(cast(float, row[6])),
            content_sha256=str(row[7]) if row[7] is not None else None,
            error_code=str(row[8]) if row[8] is not None else None,
            message=str(row[9]) if row[9] is not None else None,
            scrap_id=int(cast(int, row[10])) if row[10] is not None else None,
            created_at=str(row[11]),
            updated_at=str(row[12]),
            unresolved_resources=tuple(json.loads(str(row[13]))) if len(row) > 13 else (),
            http_status=int(cast(int, row[14])) if len(row) > 14 and row[14] is not None else None,
            etag=str(row[15]) if len(row) > 15 and row[15] is not None else None,
            last_modified=str(row[16]) if len(row) > 16 and row[16] is not None else None,
        )

    def create_capture(self, requested_url: str) -> CaptureRecord:
        now = datetime.now(UTC).isoformat()
        with self.connection:
            cursor = self.connection.execute(
                """
                INSERT INTO capture_jobs (requested_url, state, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (requested_url, CaptureState.QUEUED, now, now),
            )
            assert cursor.lastrowid is not None
            capture_id = cursor.lastrowid
            self.connection.execute(
                """
                INSERT INTO capture_transitions
                    (capture_id, from_state, to_state, occurred_at)
                VALUES (?, NULL, ?, ?)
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
        now = datetime.now(UTC).isoformat()
        with self.connection:
            cursor = self.connection.execute(
                """
                INSERT INTO capture_jobs (requested_url, state, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (requested_url, CaptureState.QUEUED, now, now),
            )
            assert cursor.lastrowid is not None
            capture_id = cursor.lastrowid
            self.connection.execute(
                """
                INSERT INTO capture_transitions
                    (capture_id, from_state, to_state, occurred_at)
                VALUES (?, NULL, ?, ?)
                """,
                (capture_id, CaptureState.QUEUED, now),
            )
            outbox = self.connection.execute(
                "INSERT INTO outbox_events (topic, payload, created_at) VALUES (?, '', ?)",
                (CAPTURE_QUEUE_TOPIC, now),
            )
            assert outbox.lastrowid is not None
            outbox_event_id = outbox.lastrowid
            self.connection.execute(
                "UPDATE outbox_events SET payload = ? WHERE id = ?",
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
        row = self.connection.execute(
            "SELECT * FROM capture_jobs WHERE id = ?", (capture_id,)
        ).fetchone()
        return self._capture_from_row(row) if row else None

    def get_capture_for_scrap(self, content_id: int) -> CaptureRecord | None:
        row = self.connection.execute(
            "SELECT * FROM capture_jobs WHERE scrap_id = ?", (content_id,)
        ).fetchone()
        return self._capture_from_row(row) if row else None

    def get_latest_capture_for_url(self, requested_url: str) -> CaptureRecord | None:
        """Return the latest reusable capture evidence for conditional refetching."""
        row = self.connection.execute(
            """
            SELECT * FROM capture_jobs
            WHERE requested_url = ? AND scrap_id IS NOT NULL
            ORDER BY id DESC LIMIT 1
            """,
            (requested_url,),
        ).fetchone()
        return self._capture_from_row(row) if row else None

    def get_capture_transitions(self, capture_id: int) -> list[CaptureTransition]:
        rows = self.connection.execute(
            """
            SELECT id, capture_id, from_state, to_state, occurred_at, error_code, message
            FROM capture_transitions WHERE capture_id = ? ORDER BY id
            """,
            (capture_id,),
        ).fetchall()
        return [
            CaptureTransition(
                id=int(row[0]),
                capture_id=int(row[1]),
                from_state=CaptureState(row[2]) if row[2] is not None else None,
                to_state=CaptureState(row[3]),
                occurred_at=str(row[4]),
                error_code=str(row[5]) if row[5] is not None else None,
                message=str(row[6]) if row[6] is not None else None,
            )
            for row in rows
        ]

    @staticmethod
    def _interaction_from_row(row: tuple[object, ...]) -> InteractionSession:
        return InteractionSession(
            id=str(row[0]),
            capture_id=int(cast(int, row[1])),
            state=InteractionState(str(row[2])),
            created_at=str(row[3]),
            updated_at=str(row[4]),
            expires_at=str(row[5]),
            closed_at=str(row[6]) if row[6] is not None else None,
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
        now = datetime.now(UTC).isoformat()
        try:
            with self.connection:
                self.connection.execute(
                    """
                    INSERT INTO interaction_sessions (
                        id, capture_id, state, created_at, updated_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        capture_id,
                        InteractionState.REQUESTED,
                        now,
                        now,
                        expires_at.isoformat(),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            if self.get_open_interaction_session(capture_id) is not None:
                raise ValueError("Capture already has an open interaction session") from exc
            raise
        session = self.get_interaction_session(session_id)
        assert session is not None
        return session

    def get_interaction_session(self, session_id: str) -> InteractionSession | None:
        row = self.connection.execute(
            """
            SELECT id, capture_id, state, created_at, updated_at, expires_at,
                   closed_at, error_code, message
            FROM interaction_sessions WHERE id = ?
            """,
            (session_id,),
        ).fetchone()
        return self._interaction_from_row(row) if row else None

    def get_open_interaction_session(self, capture_id: int) -> InteractionSession | None:
        row = self.connection.execute(
            """
            SELECT id, capture_id, state, created_at, updated_at, expires_at,
                   closed_at, error_code, message
            FROM interaction_sessions
            WHERE capture_id = ? AND state IN (?, ?)
            ORDER BY created_at DESC LIMIT 1
            """,
            (capture_id, InteractionState.REQUESTED, InteractionState.ACTIVE),
        ).fetchone()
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
        now = datetime.now(UTC).isoformat()
        open_states = {InteractionState.REQUESTED, InteractionState.ACTIVE}
        closed_at = now if state not in open_states else None
        with self.connection:
            self.connection.execute(
                """
                UPDATE interaction_sessions
                SET state = ?, updated_at = ?, closed_at = ?, error_code = ?, message = ?
                WHERE id = ?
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
        now = datetime.now(UTC).isoformat()
        with self.connection:
            cursor = self.connection.execute(
                """
                INSERT OR IGNORE INTO scraps (url, content, timestamp, size, md5_hash)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    observation.requested_url,
                    observation.content,
                    now,
                    len(observation.content),
                    self.generate_content_hash(observation.content),
                ),
            )
            if cursor.rowcount == 0:
                return None
            assert cursor.lastrowid is not None
            content_id = cursor.lastrowid
            self.connection.execute(
                """
                UPDATE capture_jobs
                SET final_url = ?, state = ?, outcome = ?, title = ?, elapsed_seconds = ?,
                    content_sha256 = ?, unresolved_resources = ?, http_status = ?, etag = ?,
                    last_modified = ?, error_code = NULL,
                    message = NULL, scrap_id = ?, updated_at = ?
                WHERE id = ?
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
            self.connection.execute(
                """
                INSERT INTO capture_transitions
                    (capture_id, from_state, to_state, occurred_at)
                VALUES (?, ?, ?, ?)
                """,
                (capture.id, capture.state, CaptureState.CAPTURED, now),
            )
            outbox = self.connection.execute(
                "INSERT INTO outbox_events (topic, payload, created_at) VALUES (?, '', ?)",
                ("scrape_queue", now),
            )
            assert outbox.lastrowid is not None
            outbox_event_id = outbox.lastrowid
            self.connection.execute(
                "UPDATE outbox_events SET payload = ? WHERE id = ?",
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
            self.connection.execute(
                """
                UPDATE interaction_sessions
                SET state = ?, updated_at = ?, closed_at = ?, error_code = NULL, message = NULL
                WHERE id = ?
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
        now = datetime.now(UTC).isoformat()
        with self.connection:
            self.connection.execute(
                """
                UPDATE interaction_sessions
                SET state = ?, updated_at = ?, closed_at = ?, error_code = ?, message = ?
                WHERE id = ?
                """,
                (state, now, now, error_code, message, session_id),
            )
            self.connection.execute(
                """
                UPDATE capture_jobs
                SET state = ?, error_code = ?, message = ?, updated_at = ?
                WHERE id = ?
                """,
                (CaptureState.FAILED, error_code, message, now, capture.id),
            )
            self.connection.execute(
                """
                INSERT INTO capture_transitions
                    (capture_id, from_state, to_state, occurred_at, error_code, message)
                VALUES (?, ?, ?, ?, ?, ?)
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
        error_code: str | None = None,
        message: str | None = None,
    ) -> CaptureRecord:
        current = self.get_capture(capture_id)
        if current is None:
            raise KeyError(f"Capture {capture_id} does not exist")
        validate_transition(current.state, state)
        now = datetime.now(UTC).isoformat()
        with self.connection:
            self.connection.execute(
                """
                UPDATE capture_jobs
                SET state = ?, outcome = COALESCE(?, outcome),
                    final_url = COALESCE(?, final_url), title = COALESCE(?, title),
                    elapsed_seconds = COALESCE(?, elapsed_seconds),
                    content_sha256 = COALESCE(?, content_sha256),
                    unresolved_resources = COALESCE(?, unresolved_resources),
                    http_status = COALESCE(?, http_status), etag = COALESCE(?, etag),
                    last_modified = COALESCE(?, last_modified),
                    error_code = ?, message = ?, updated_at = ?
                WHERE id = ?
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
                    error_code,
                    message,
                    now,
                    capture_id,
                ),
            )
            self.connection.execute(
                """
                INSERT INTO capture_transitions
                    (capture_id, from_state, to_state, occurred_at, error_code, message)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (capture_id, current.state, state, now, error_code, message),
            )
        updated = self.get_capture(capture_id)
        assert updated is not None
        return updated

    def complete_capture(
        self, capture_id: int, observation: CaptureObservation
    ) -> StoredCapture | None:
        current = self.get_capture(capture_id)
        if current is None:
            raise KeyError(f"Capture {capture_id} does not exist")
        validate_transition(current.state, CaptureState.CAPTURED)
        assert observation.content is not None
        now = datetime.now(UTC).isoformat()
        with self.connection:
            cursor = self.connection.execute(
                """
                INSERT OR IGNORE INTO scraps (url, content, timestamp, size, md5_hash)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    observation.requested_url,
                    observation.content,
                    now,
                    len(observation.content),
                    self.generate_content_hash(observation.content),
                ),
            )
            if cursor.rowcount == 0:
                return None
            assert cursor.lastrowid is not None
            content_id = cursor.lastrowid
            self.connection.execute(
                """
                UPDATE capture_jobs
                SET final_url = ?, state = ?, outcome = ?, title = ?, elapsed_seconds = ?,
                    content_sha256 = ?, unresolved_resources = ?, http_status = ?, etag = ?,
                    last_modified = ?, error_code = NULL,
                    message = NULL, scrap_id = ?, updated_at = ?
                WHERE id = ?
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
                    capture_id,
                ),
            )
            self.connection.execute(
                """
                INSERT INTO capture_transitions
                    (capture_id, from_state, to_state, occurred_at)
                VALUES (?, ?, ?, ?)
                """,
                (capture_id, current.state, CaptureState.CAPTURED, now),
            )
            outbox = self.connection.execute(
                """
                INSERT INTO outbox_events (topic, payload, created_at)
                VALUES ('scrape_queue', '', ?)
                """,
                (now,),
            )
            assert outbox.lastrowid is not None
            outbox_event_id = outbox.lastrowid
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
            self.connection.execute(
                "UPDATE outbox_events SET payload = ? WHERE id = ?",
                (payload, outbox_event_id),
            )
        return StoredCapture(content_id=content_id, outbox_event_id=outbox_event_id)

    def list_pending_outbox_events(self, limit: int) -> list[OutboxEvent]:
        rows = self.connection.execute(
            """
            SELECT id, topic, payload, attempts, created_at, published_at, last_error
            FROM outbox_events WHERE published_at IS NULL ORDER BY id LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [OutboxEvent(*row) for row in rows]

    def mark_outbox_published(self, event_id: int) -> None:
        with self.connection:
            self.connection.execute(
                """
                UPDATE outbox_events
                SET published_at = ?, attempts = attempts + 1, last_error = NULL
                WHERE id = ? AND published_at IS NULL
                """,
                (datetime.now(UTC).isoformat(), event_id),
            )

    def mark_outbox_failed(self, event_id: int, error_code: str) -> None:
        with self.connection:
            self.connection.execute(
                """
                UPDATE outbox_events SET attempts = attempts + 1, last_error = ?
                WHERE id = ? AND published_at IS NULL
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
        now = datetime.now(UTC).isoformat()
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO extracted_texts (scrap_id, text_content)
                VALUES (?, ?)
                ON CONFLICT(scrap_id) DO UPDATE SET text_content = excluded.text_content
                """,
                (content_id, text_content),
            )
            self.connection.execute(
                """
                UPDATE capture_jobs
                SET state = ?, error_code = NULL, message = NULL, updated_at = ?
                WHERE id = ?
                """,
                (CaptureState.READY, now, capture.id),
            )
            self.connection.execute(
                """
                INSERT INTO capture_transitions
                    (capture_id, from_state, to_state, occurred_at)
                VALUES (?, ?, ?, ?)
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
        now = datetime.now(UTC).isoformat()
        with self.connection:
            if requires_transition:
                self.connection.execute(
                    """
                    UPDATE capture_jobs
                    SET state = ?, error_code = NULL, message = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (CaptureState.CAPTURED, now, capture.id),
                )
                self.connection.execute(
                    """
                    INSERT INTO capture_transitions
                        (capture_id, from_state, to_state, occurred_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (capture.id, capture.state, CaptureState.CAPTURED, now),
                )
            cursor = self.connection.execute(
                "INSERT INTO outbox_events (topic, payload, created_at) VALUES (?, '', ?)",
                ("scrape_queue", now),
            )
            assert cursor.lastrowid is not None
            event_id = cursor.lastrowid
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
            self.connection.execute(
                "UPDATE outbox_events SET payload = ? WHERE id = ?", (payload, event_id)
            )
        return event_id

    def store_extracted_text(self, content_id: int, text_content: str) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO extracted_texts (scrap_id, text_content)
                VALUES (?, ?)
                ON CONFLICT(scrap_id) DO UPDATE SET text_content = excluded.text_content
                """,
                (content_id, text_content),
            )

    def _scalar(self, query: str, parameters: tuple[object, ...]) -> object | None:
        row = self.connection.execute(query, parameters).fetchone()
        return row[0] if row else None

    def get_html_content(self, content_id: int) -> str | None:
        result = self._scalar("SELECT content FROM scraps WHERE id = ?", (content_id,))
        return str(result) if result is not None else None

    def get_scrap_url(self, content_id: int) -> str | None:
        result = self._scalar("SELECT url FROM scraps WHERE id = ?", (content_id,))
        return str(result) if result is not None else None

    def get_all_scraps(self, page: int, per_page: int) -> list[ScrapRow]:
        offset = (page - 1) * per_page
        return self.connection.execute(
            "SELECT * FROM scraps ORDER BY id LIMIT ? OFFSET ?", (per_page, offset)
        ).fetchall()

    def get_scrap_by_url(self, url: str, page: int, per_page: int) -> list[ScrapRow]:
        offset = (page - 1) * per_page
        return self.connection.execute(
            "SELECT * FROM scraps WHERE url = ? ORDER BY id LIMIT ? OFFSET ?",
            (url, per_page, offset),
        ).fetchall()

    def search_scrap_by_url(self, url: str, page: int, per_page: int) -> list[ScrapRow]:
        offset = (page - 1) * per_page
        return self.connection.execute(
            "SELECT * FROM scraps WHERE url LIKE ? ORDER BY id LIMIT ? OFFSET ?",
            (f"%{url}%", per_page, offset),
        ).fetchall()

    def count_scraps(self, url_contains: str | None = None) -> int:
        if url_contains is None:
            result = self._scalar("SELECT COUNT(*) FROM scraps", ())
        else:
            result = self._scalar(
                "SELECT COUNT(*) FROM scraps WHERE url LIKE ?", (f"%{url_contains}%",)
            )
        return cast(int, result or 0)

    def count_extracted_texts(self) -> int:
        result = self._scalar("SELECT COUNT(*) FROM extracted_texts", ())
        return cast(int, result or 0)

    def get_scrap_by_id(self, content_id: int) -> ScrapRow | None:
        row = self.connection.execute(
            "SELECT id, url, content, timestamp, size, md5_hash FROM scraps WHERE id = ?",
            (content_id,),
        ).fetchone()
        return cast(ScrapRow, row) if row else None

    def delete_scrap(self, content_id: int) -> bool:
        with self.connection:
            cursor = self.connection.execute("DELETE FROM scraps WHERE id = ?", (content_id,))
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
            LIMIT ? OFFSET ?
            """
        offset = (page - 1) * per_page
        if url_contains is None:
            rows = self.connection.execute(query.format(where=""), (per_page, offset)).fetchall()
        else:
            rows = self.connection.execute(
                query.format(where="WHERE s.url LIKE ?"),
                (f"%{url_contains}%", per_page, offset),
            ).fetchall()
        return [(row[0], row[1], row[2], row[3], CaptureState(str(row[4]))) for row in rows]

    def get_text_content_by_url(self, url: str) -> str | None:
        result = self._scalar(
            """
            SELECT et.text_content
            FROM scraps AS s
            JOIN extracted_texts AS et ON s.id = et.scrap_id
            WHERE s.url = ?
            ORDER BY s.id DESC
            LIMIT 1
            """,
            (url,),
        )
        return str(result) if result is not None else None

    def get_extracted_text(self, content_id: int) -> str | None:
        result = self._scalar(
            "SELECT text_content FROM extracted_texts WHERE scrap_id = ?", (content_id,)
        )
        return str(result) if result is not None else None

    def list_all_content(self) -> list[ContentRow]:
        return self.connection.execute("SELECT id, url, content FROM scraps ORDER BY id").fetchall()

    def get_all_extracted_texts(self) -> list[ContentRow]:
        return self.connection.execute(
            """
            SELECT et.scrap_id, s.url, et.text_content
            FROM extracted_texts AS et
            JOIN scraps AS s ON et.scrap_id = s.id
            ORDER BY et.scrap_id
            """
        ).fetchall()

    def close(self) -> None:
        self.connection.close()
