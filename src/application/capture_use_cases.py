"""Capture-and-store use case shared by the REST API and the MCP server.

Both surfaces must run the identical durable workflow — create the capture
record, navigate, then land in a durable workflow state — so the sequencing
lives here rather than in either transport layer.
"""

from dataclasses import dataclass
from typing import Protocol

from src.db.database import IDatabase
from src.domain.capture_job import CaptureRecord, CaptureState, terminal_state_for
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.evidence_store import EvidenceSink, NullEvidenceStore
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
    evidence_store: EvidenceSink | None = None,
) -> CaptureAndStoreResult:
    """Capture ``url`` and persist it, always leaving a durable capture state.

    A detected challenge pauses at ``awaiting_human`` so an authorized operator
    can resolve it through the separate interaction workflow.

    Args:
        capture: An existing QUEUED record to advance. The asynchronous worker
            passes the record ``POST /scrape`` already committed, so the job is
            driven to completion instead of a second record being created for
            the same request. When omitted, a new capture is created.
        evidence_store: Where a failed capture's screenshot is filed. Only the
            returned object key reaches the capture row. Defaults to discarding
            evidence, so a deployment without object storage still captures.
    """
    sink: EvidenceSink = evidence_store if evidence_store is not None else NullEvidenceStore()
    if capture is None:
        capture = database.create_capture(url)
    if capture.state is CaptureState.QUEUED:
        capture = database.transition_capture(capture.id, CaptureState.NAVIGATING)
    elif capture.state is not CaptureState.NAVIGATING:
        raise ValueError(f"Capture {capture.id} is not renderable from state {capture.state}")
    with capture_context(capture.id):
        observation = gateway.capture(url, capture_id=capture.id)
        metrics.observe(
            "capture_render_seconds",
            observation.elapsed_seconds,
            outcome=observation.outcome.value,
        )

    if observation.outcome is not CaptureOutcome.CAPTURED:
        # File the failure evidence before the row that will point at it, so a
        # persisted key always resolves to a stored object.
        screenshot_key = sink.put_screenshot(capture_id=capture.id, payload=observation.screenshot)
        capture = database.transition_capture(
            capture.id,
            terminal_state_for(observation.outcome),
            outcome=observation.outcome,
            final_url=observation.final_url,
            title=observation.title,
            elapsed_seconds=observation.elapsed_seconds,
            content_sha256=observation.content_sha256,
            unresolved_resources=observation.unresolved_resources,
            http_status=observation.http_status,
            etag=observation.etag,
            last_modified=observation.last_modified,
            screenshot_key=screenshot_key,
            error_code=observation.error_code,
            message=observation.message,
        )
        return CaptureAndStoreResult(capture=capture, observation=observation)

    # A successful capture carries a screenshot only when the operator enabled
    # retention on success; the classifier has already dropped it otherwise.
    # Filing it before the row keeps a persisted key resolvable to an object.
    screenshot_key = sink.put_screenshot(capture_id=capture.id, payload=observation.screenshot)
    stored = database.complete_capture(capture.id, observation, screenshot_key=screenshot_key)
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
