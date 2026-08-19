"""PostgreSQL human-interaction session operations."""

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from src.domain.capture_job import (
    SCRAPE_QUEUE_TOPIC,
    CaptureState,
    StoredCapture,
    validate_transition,
)
from src.domain.interaction_session import (
    InteractionSession,
    InteractionState,
    validate_interaction_transition,
)
from src.services.capture import CaptureObservation, CaptureOutcome

from .postgres_connection import PostgresConnectionMixin


class PostgresInteractionMixin(PostgresConnectionMixin):
    """Persist operator-assisted challenge sessions and their outcomes."""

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
