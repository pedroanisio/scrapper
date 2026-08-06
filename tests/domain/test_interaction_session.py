from datetime import UTC, datetime, timedelta

import pytest

from src.domain.interaction_session import (
    InteractionSession,
    InteractionState,
    InvalidInteractionTransition,
    validate_interaction_transition,
)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (InteractionState.REQUESTED, InteractionState.ACTIVE),
        (InteractionState.REQUESTED, InteractionState.FAILED),
        (InteractionState.ACTIVE, InteractionState.RESOLVED),
        (InteractionState.ACTIVE, InteractionState.EXPIRED),
        (InteractionState.ACTIVE, InteractionState.CANCELLED),
        (InteractionState.ACTIVE, InteractionState.FAILED),
    ],
)
def test_interaction_state_machine_accepts_bounded_lifecycle(
    source: InteractionState, target: InteractionState
) -> None:
    validate_interaction_transition(source, target)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (InteractionState.REQUESTED, InteractionState.RESOLVED),
        (InteractionState.RESOLVED, InteractionState.ACTIVE),
        (InteractionState.EXPIRED, InteractionState.RESOLVED),
        (InteractionState.CANCELLED, InteractionState.ACTIVE),
        (InteractionState.FAILED, InteractionState.ACTIVE),
    ],
)
def test_interaction_state_machine_rejects_skips_and_terminal_reentry(
    source: InteractionState, target: InteractionState
) -> None:
    with pytest.raises(InvalidInteractionTransition, match=f"{source}.*{target}"):
        validate_interaction_transition(source, target)


def test_interaction_session_expiry_uses_injected_time() -> None:
    now = datetime(2026, 8, 6, 18, 0, tzinfo=UTC)
    session = InteractionSession(
        id="session-1",
        capture_id=7,
        state=InteractionState.ACTIVE,
        created_at=now,
        updated_at=now,
        expires_at=now + timedelta(minutes=10),
    )

    assert session.is_expired(now + timedelta(minutes=9, seconds=59)) is False
    assert session.is_expired(now + timedelta(minutes=10)) is True


def test_only_requested_or_active_sessions_are_open() -> None:
    now = datetime(2026, 8, 6, 18, 0, tzinfo=UTC)

    for state in InteractionState:
        session = InteractionSession(
            id="session-1",
            capture_id=7,
            state=state,
            created_at=now,
            updated_at=now,
            expires_at=now + timedelta(minutes=10),
        )
        assert session.is_open is (state in {InteractionState.REQUESTED, InteractionState.ACTIVE})
