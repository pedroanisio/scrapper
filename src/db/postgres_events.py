"""PostgreSQL outbox and extraction-state operations."""

import json
from datetime import UTC, datetime

from src.domain.capture_job import (
    SCRAPE_QUEUE_TOPIC,
    CaptureRecord,
    CaptureState,
    OutboxEvent,
    validate_transition,
)

from .postgres_connection import PostgresConnectionMixin


class PostgresEventMixin(PostgresConnectionMixin):
    """Coordinate durable dispatch and extraction lifecycle state."""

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
