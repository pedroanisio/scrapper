"""Application orchestration for bounded human browser interaction."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from src.db.database import IDatabase
from src.domain.capture_job import CaptureRecord, CaptureState
from src.domain.interaction_session import InteractionSession, InteractionState
from src.services.capture import CaptureOutcome
from src.services.interaction_client import InteractionGateway

logger = logging.getLogger(__name__)


class InteractionConflict(ValueError):
    """Raised when a capture already has an open operator session."""


class ChallengeStillPresent(RuntimeError):
    """Raised when the operator asks to resolve before the challenge clears."""


class InteractionExpired(RuntimeError):
    """Raised when an operator session exceeds its configured TTL."""


@dataclass(frozen=True)
class InteractionStartResult:
    """Persisted session metadata plus its non-persisted viewer URL."""

    session: InteractionSession
    viewer_url: str


@dataclass(frozen=True)
class InteractionResolveResult:
    """A manually authorized capture committed to the durable pipeline."""

    session: InteractionSession
    capture: CaptureRecord
    content_id: int


def start_interaction(
    capture_id: int,
    *,
    database: IDatabase,
    gateway: InteractionGateway,
    ttl_seconds: int,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    session_id_factory: Callable[[], str] = lambda: secrets.token_urlsafe(24),
) -> InteractionStartResult:
    """Provision one visible browser for a challenge-blocked capture."""
    capture = database.get_capture(capture_id)
    if capture is None:
        raise KeyError(f"Capture {capture_id} does not exist")
    if capture.state is CaptureState.CHALLENGE:
        capture = database.transition_capture(capture.id, CaptureState.AWAITING_HUMAN)
    if capture.state is not CaptureState.AWAITING_HUMAN:
        raise ValueError("Capture is not awaiting human interaction")
    if database.get_open_interaction_session(capture_id) is not None:
        raise InteractionConflict("Capture already has an active interaction session")

    session_id = session_id_factory()
    expires_at = now() + timedelta(seconds=ttl_seconds)
    database.create_interaction_session(session_id, capture_id, expires_at)
    try:
        provisioned = gateway.start(session_id, capture.requested_url, ttl_seconds=ttl_seconds)
        if provisioned.session_id != session_id:
            raise RuntimeError("interaction service returned a mismatched session")
        active = database.transition_interaction_session(session_id, InteractionState.ACTIVE)
    except Exception as exc:
        with suppress(Exception):
            gateway.close(session_id)
        database.transition_interaction_session(
            session_id,
            InteractionState.FAILED,
            error_code="interaction_provision_failed",
            message="Unable to provision interaction session.",
        )
        raise RuntimeError("Unable to provision interaction session.") from exc
    return InteractionStartResult(session=active, viewer_url=provisioned.viewer_url)


def resolve_interaction(
    session_id: str,
    *,
    database: IDatabase,
    gateway: InteractionGateway,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> InteractionResolveResult:
    """Import a cleared visible page into the normal capture/outbox pipeline."""
    session = database.get_interaction_session(session_id)
    if session is None:
        raise KeyError(f"Interaction session {session_id} does not exist")
    if session.state is not InteractionState.ACTIVE:
        raise ValueError("Interaction session is not active")
    if session.is_expired(now()):
        with suppress(Exception):
            gateway.close(session_id)
        database.fail_interaction_session(
            session_id,
            InteractionState.EXPIRED,
            error_code="interaction_expired",
            message="Interaction session expired.",
        )
        raise InteractionExpired("Interaction session expired.")

    observation = gateway.snapshot(session_id)
    if observation.outcome is CaptureOutcome.CHALLENGE_DETECTED and not observation.content:
        # Nothing to import: the visible browser is on a challenge page that has
        # no body yet. Keep the session open so the operator can keep working.
        raise ChallengeStillPresent("The challenge is still present in the visible browser.")
    if observation.outcome is CaptureOutcome.CHALLENGE_DETECTED and observation.content:
        # The operator reviewed the rendered page and chose to import it. Anti-bot
        # vendors leave challenge markers in the DOM after clearing, so refusing
        # here blocked the import on exactly the sites this flow exists for.
        # Trust the human; the classification stays in the logs.
        logger.info(
            "Importing operator-reviewed page for session %s despite residual challenge markers",
            session_id,
        )
        observation = replace(observation, outcome=CaptureOutcome.CAPTURED)
    if observation.outcome is not CaptureOutcome.CAPTURED:
        with suppress(Exception):
            gateway.close(session_id)
        database.fail_interaction_session(
            session_id,
            InteractionState.FAILED,
            error_code=observation.error_code or "interaction_capture_failed",
            message=observation.message or "Visible browser capture failed.",
        )
        raise RuntimeError("Visible browser capture failed.")

    stored = database.complete_interaction_session(session_id, observation)
    if stored is None:
        with suppress(Exception):
            gateway.close(session_id)
        database.fail_interaction_session(
            session_id,
            InteractionState.FAILED,
            error_code="duplicate_content",
            message="Content already exists.",
        )
        raise InteractionConflict("Content already exists.")
    with suppress(Exception):
        gateway.close(session_id)
    resolved = database.get_interaction_session(session_id)
    capture = database.get_capture(session.capture_id)
    assert resolved is not None and capture is not None
    return InteractionResolveResult(session=resolved, capture=capture, content_id=stored.content_id)


def cancel_interaction(
    session_id: str, *, database: IDatabase, gateway: InteractionGateway
) -> InteractionSession:
    """Cancel an active operator session and terminate its capture workflow."""
    session = database.get_interaction_session(session_id)
    if session is None:
        raise KeyError(f"Interaction session {session_id} does not exist")
    if session.state is not InteractionState.ACTIVE:
        raise ValueError("Interaction session is not active")
    with suppress(Exception):
        gateway.close(session_id)
    return database.fail_interaction_session(
        session_id,
        InteractionState.CANCELLED,
        error_code="interaction_cancelled",
        message="Interaction session was cancelled by an operator.",
    )
