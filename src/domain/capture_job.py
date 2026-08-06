"""Durable capture workflow and outbox value objects."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from src.services.capture import CaptureOutcome


class CaptureState(StrEnum):
    """Persisted stages of one capture and extraction workflow."""

    QUEUED = "queued"
    NAVIGATING = "navigating"
    CAPTURED = "captured"
    CHALLENGE = "challenge"
    EXTRACTING = "extracting"
    READY = "ready"
    FAILED = "failed"


class InvalidCaptureTransition(ValueError):
    """Raised when a caller skips or reverses a workflow stage."""


_ALLOWED_TRANSITIONS: dict[CaptureState, frozenset[CaptureState]] = {
    CaptureState.QUEUED: frozenset({CaptureState.NAVIGATING}),
    CaptureState.NAVIGATING: frozenset(
        {CaptureState.CAPTURED, CaptureState.CHALLENGE, CaptureState.FAILED}
    ),
    CaptureState.CAPTURED: frozenset({CaptureState.EXTRACTING}),
    CaptureState.CHALLENGE: frozenset(),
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
