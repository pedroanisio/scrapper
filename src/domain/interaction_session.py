"""Bounded human-interaction sessions linked to capture workflows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class InteractionState(StrEnum):
    """Persisted lifecycle of one operator-visible browser session."""

    REQUESTED = "requested"
    ACTIVE = "active"
    RESOLVED = "resolved"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    FAILED = "failed"


class InvalidInteractionTransition(ValueError):
    """Raised when an interaction session skips or re-enters a stage."""


_ALLOWED_INTERACTION_TRANSITIONS: dict[InteractionState, frozenset[InteractionState]] = {
    InteractionState.REQUESTED: frozenset({InteractionState.ACTIVE, InteractionState.FAILED}),
    InteractionState.ACTIVE: frozenset(
        {
            InteractionState.RESOLVED,
            InteractionState.EXPIRED,
            InteractionState.CANCELLED,
            InteractionState.FAILED,
        }
    ),
    InteractionState.RESOLVED: frozenset(),
    InteractionState.EXPIRED: frozenset(),
    InteractionState.CANCELLED: frozenset(),
    InteractionState.FAILED: frozenset(),
}


def validate_interaction_transition(source: InteractionState, target: InteractionState) -> None:
    """Validate one interaction-session state edge."""
    if target not in _ALLOWED_INTERACTION_TRANSITIONS[source]:
        raise InvalidInteractionTransition(f"Invalid interaction transition: {source} -> {target}")


@dataclass(frozen=True)
class InteractionSession:
    """Sanitized persisted metadata for an operator browser handoff.

    The one-time viewer URL is intentionally absent. It is returned only by
    the provisioning call and never written to the application database.
    """

    id: str
    capture_id: int
    state: InteractionState
    created_at: datetime | str
    updated_at: datetime | str
    expires_at: datetime | str
    closed_at: datetime | str | None = None
    error_code: str | None = None
    message: str | None = None

    @property
    def is_open(self) -> bool:
        """Return whether provisioning or operator interaction may continue."""
        return self.state in {InteractionState.REQUESTED, InteractionState.ACTIVE}

    def is_expired(self, now: datetime) -> bool:
        """Evaluate expiry against a caller-supplied clock value."""
        expires_at = (
            self.expires_at
            if isinstance(self.expires_at, datetime)
            else datetime.fromisoformat(self.expires_at)
        )
        return now >= expires_at
