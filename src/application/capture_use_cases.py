"""Capture-and-store use case shared by the REST API and the MCP server.

Both surfaces must run the identical durable workflow — create the capture
record, navigate, then land in a durable workflow state — so the sequencing
lives here rather than in either transport layer.
"""

from dataclasses import dataclass
from typing import Protocol

from src.db.database import IDatabase
from src.domain.capture_job import CaptureRecord, CaptureState
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.telemetry import capture_context, metrics


class CapturePort(Protocol):  # pragma: no cover - structural typing contract
    """The capture boundary: render one URL and return typed evidence."""

    def capture(self, url: str, *, capture_id: int | None = None) -> CaptureObservation: ...


@dataclass(frozen=True)
class CaptureAndStoreResult:
    """Terminal outcome of one capture: the durable record plus evidence."""

    capture: CaptureRecord
    observation: CaptureObservation
    content_id: int | None = None
    duplicate: bool = False


def capture_and_store(
    url: str,
    *,
    database: IDatabase,
    gateway: CapturePort,
    capture: CaptureRecord | None = None,
) -> CaptureAndStoreResult:
    """Capture ``url`` and persist it, always leaving a durable capture state.

    A detected challenge pauses at ``awaiting_human`` so an authorized operator
    can resolve it through the separate interaction workflow.

    Args:
        capture: An existing QUEUED record to advance. The asynchronous worker
            passes the record ``POST /scrape`` already committed, so the job is
            driven to completion instead of a second record being created for
            the same request. When omitted, a new capture is created.
    """
    if capture is None:
        capture = database.create_capture(url)
    with capture_context(capture.id):
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        observation = gateway.capture(url, capture_id=capture.id)
        metrics.observe(
            "capture_render_seconds",
            observation.elapsed_seconds,
            outcome=observation.outcome.value,
        )

    if observation.outcome is not CaptureOutcome.CAPTURED:
        terminal_state = (
            CaptureState.AWAITING_HUMAN
            if observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
            else CaptureState.FAILED
        )
        capture = database.transition_capture(
            capture.id,
            terminal_state,
            outcome=observation.outcome,
            final_url=observation.final_url,
            title=observation.title,
            elapsed_seconds=observation.elapsed_seconds,
            content_sha256=observation.content_sha256,
            unresolved_resources=observation.unresolved_resources,
            http_status=observation.http_status,
            etag=observation.etag,
            last_modified=observation.last_modified,
            error_code=observation.error_code,
            message=observation.message,
        )
        return CaptureAndStoreResult(capture=capture, observation=observation)

    stored = database.complete_capture(capture.id, observation)
    if stored is None:
        capture = database.transition_capture(
            capture.id,
            CaptureState.FAILED,
            outcome=observation.outcome,
            final_url=observation.final_url,
            title=observation.title,
            elapsed_seconds=observation.elapsed_seconds,
            content_sha256=observation.content_sha256,
            unresolved_resources=observation.unresolved_resources,
            http_status=observation.http_status,
            etag=observation.etag,
            last_modified=observation.last_modified,
            error_code="duplicate_content",
            message="Content already exists.",
        )
        return CaptureAndStoreResult(capture=capture, observation=observation, duplicate=True)

    stored_capture = database.get_capture(capture.id)
    assert stored_capture is not None  # complete_capture just persisted it
    return CaptureAndStoreResult(
        capture=stored_capture, observation=observation, content_id=stored.content_id
    )
