"""PostgreSQL capture queue, transition, and completion operations."""

import json
import logging
from datetime import UTC, datetime
from typing import Any

from src.domain.capture_job import (
    CAPTURE_QUEUE_TOPIC,
    SCRAPE_QUEUE_TOPIC,
    CaptureRecord,
    CaptureState,
    CaptureTransition,
    StoredCapture,
    capture_job_payload,
    validate_transition,
)
from src.domain.interaction_session import InteractionState
from src.services.capture import CaptureObservation, CaptureOutcome

from .postgres_connection import PostgresConnectionMixin

logger = logging.getLogger(__name__)

#: Stable column order for positional capture decoding.
_CAPTURE_COLUMNS = (
    "id, requested_url, final_url, state, outcome, title, elapsed_seconds, "
    "content_sha256, error_code, message, scrap_id, created_at, updated_at, "
    "unresolved_resources, http_status, etag, last_modified, screenshot_key"
)

#: Bound one administrative maintenance sweep so it cannot monopolize a table.
_BULK_LIMIT = 10_000


class PostgresCaptureMixin(PostgresConnectionMixin):
    """Own capture queue state and its auditable transition ledger."""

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

    def claim_capture(self, capture_id: int) -> CaptureRecord | None:
        """Atomically acquire render ownership for one queued capture.

        RabbitMQ delivery is at-least-once, so two worker processes may receive
        the same capture before either has acknowledged it. The state predicate
        makes PostgreSQL choose exactly one winner; the matching transition is
        committed in the same transaction as that ownership change.
        """
        now = datetime.now(UTC)
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                f"""
                    UPDATE capture_jobs
                    SET state = %s, updated_at = %s
                    WHERE id = %s AND state = %s
                    RETURNING {_CAPTURE_COLUMNS}
                    """,
                (
                    CaptureState.NAVIGATING,
                    now,
                    capture_id,
                    CaptureState.QUEUED,
                ),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            cursor.execute(
                """
                    INSERT INTO capture_transitions
                        (capture_id, from_state, to_state, occurred_at)
                    VALUES (%s, %s, %s, %s)
                    """,
                (
                    capture_id,
                    CaptureState.QUEUED,
                    CaptureState.NAVIGATING,
                    now,
                ),
            )
        return self._capture_from_row(row)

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
