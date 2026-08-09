"""Durable capture workflow and outbox value objects."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from src.services.capture import CaptureOutcome


class CaptureState(StrEnum):
    """Persisted stages of one capture and extraction workflow."""

    QUEUED = "queued"
    NAVIGATING = "navigating"
    CAPTURED = "captured"
    AWAITING_HUMAN = "awaiting_human"
    CHALLENGE = "challenge"
    EXTRACTING = "extracting"
    READY = "ready"
    FAILED = "failed"


def terminal_state_for(outcome: CaptureOutcome) -> CaptureState:
    """Map a failed capture outcome to the state the workflow must park in.

    One rule, one home. Both capture pipelines -- the queue-driven
    ``capture_and_store`` and the scheduler's ``refetch_and_store`` -- resolve
    the terminal state here instead of each carrying a copy.

    A detected challenge is not a failure but a pause: it parks at
    ``AWAITING_HUMAN`` so an operator can finish the navigation through the
    interaction workflow, which refuses to open a session for any other state.
    Every other non-captured outcome is terminal.
    """
    if outcome is CaptureOutcome.CAPTURED:
        raise ValueError(f"{outcome.value!r} is not a failure outcome")
    if outcome is CaptureOutcome.CHALLENGE_DETECTED:
        return CaptureState.AWAITING_HUMAN
    return CaptureState.FAILED


class InvalidCaptureTransition(ValueError):
    """Raised when a caller skips or reverses a workflow stage."""


_ALLOWED_TRANSITIONS: dict[CaptureState, frozenset[CaptureState]] = {
    CaptureState.QUEUED: frozenset({CaptureState.NAVIGATING}),
    CaptureState.NAVIGATING: frozenset(
        {
            CaptureState.CAPTURED,
            CaptureState.AWAITING_HUMAN,
            CaptureState.CHALLENGE,
            CaptureState.FAILED,
        }
    ),
    CaptureState.CAPTURED: frozenset({CaptureState.EXTRACTING}),
    # CHALLENGE is retained for persisted 2.1/2.2 rows. New challenge
    # observations enter AWAITING_HUMAN directly; operators can migrate a
    # legacy row by requesting an interaction session.
    CaptureState.CHALLENGE: frozenset({CaptureState.AWAITING_HUMAN}),
    CaptureState.AWAITING_HUMAN: frozenset({CaptureState.CAPTURED, CaptureState.FAILED}),
    CaptureState.EXTRACTING: frozenset({CaptureState.READY, CaptureState.FAILED}),
    CaptureState.READY: frozenset({CaptureState.CAPTURED}),
    CaptureState.FAILED: frozenset({CaptureState.CAPTURED}),
}


def validate_transition(source: CaptureState, target: CaptureState) -> None:
    """Validate a state edge before an adapter persists it."""
    if target not in _ALLOWED_TRANSITIONS[source]:
        raise InvalidCaptureTransition(f"Invalid capture transition: {source} -> {target}")


@dataclass(frozen=True)
class CaptureRecord:
    """Current durable state and sanitized capture evidence."""

    id: int
    requested_url: str
    final_url: str | None
    state: CaptureState
    outcome: CaptureOutcome | None
    title: str
    elapsed_seconds: float
    content_sha256: str | None
    error_code: str | None
    message: str | None
    scrap_id: int | None
    created_at: datetime | str
    updated_at: datetime | str
    unresolved_resources: tuple[str, ...] = ()
    http_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    # Object key of retained failure evidence, never the bytes: this record is
    # read on every capture poll, so the image lives in object storage and the
    # row only points at it.
    screenshot_key: str | None = None


@dataclass(frozen=True)
class CaptureTransition:
    """One append-only persisted capture state change."""

    id: int
    capture_id: int
    from_state: CaptureState | None
    to_state: CaptureState
    occurred_at: datetime | str
    error_code: str | None
    message: str | None


@dataclass(frozen=True)
class OutboxEvent:
    """A durable message awaiting at-least-once publication."""

    id: int
    topic: str
    payload: str
    attempts: int
    created_at: datetime | str
    published_at: datetime | str | None
    last_error: str | None


@dataclass(frozen=True)
class StoredCapture:
    """Identifiers committed by the capture-plus-outbox transaction."""

    content_id: int
    outbox_event_id: int


# Capture dispatch and text extraction are distinct stages with distinct
# consumers, so they must not share a topic: routing a capture job into the
# extraction queue would hand a not-yet-rendered job to the text extractor.
CAPTURE_QUEUE_TOPIC = "capture_queue"

# The extraction stage every capture path converges on, whether the page was
# rendered automatically, refetched by the scheduler, requeued by an operator,
# or rescued through a human interaction session.
#
# Producer and consumer share this symbol on purpose. A queue name is the one
# string where a typo is both silent and total: the outbox row commits, the
# dispatcher publishes to a queue nobody declared, and the affected captures
# simply never gain text -- no exception, no failing test. Binding all four
# call sites to one constant turns that class of typo into an ImportError at
# startup instead.
SCRAPE_QUEUE_TOPIC = "scrape_queue"


@dataclass(frozen=True)
class CaptureJob:
    """One dispatched capture request parsed from its outbox envelope."""

    event_id: int
    capture_id: int
    requested_url: str


def capture_job_payload(*, event_id: int, capture_id: int, requested_url: str) -> str:
    """Serialize a versioned capture-dispatch envelope."""
    return json.dumps(
        {
            "version": 1,
            "event_id": event_id,
            "capture_id": capture_id,
            "requested_url": requested_url,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def parse_capture_job(body: bytes) -> CaptureJob:
    """Parse a capture-dispatch envelope, rejecting anything malformed.

    Raises:
        ValueError: the payload is not a well-formed v1 capture envelope.
    """
    try:
        payload = json.loads(body.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid capture dispatch envelope.") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("version") != 1
        or not isinstance(payload.get("event_id"), int)
        or not isinstance(payload.get("capture_id"), int)
        or not isinstance(payload.get("requested_url"), str)
        or payload["event_id"] <= 0
        or payload["capture_id"] <= 0
        or not payload["requested_url"]
    ):
        raise ValueError("Invalid capture dispatch envelope.")
    return CaptureJob(
        event_id=payload["event_id"],
        capture_id=payload["capture_id"],
        requested_url=payload["requested_url"],
    )
