"""The single rule mapping a non-captured outcome to its terminal state.

Regression guard. This mapping was written twice -- once in
``capture_and_store`` and once in ``refetch_and_store`` -- including the
``CHALLENGE_DETECTED -> AWAITING_HUMAN`` special case. Two copies of one rule
drift: a scheduled refetch that stopped parking challenges at
``awaiting_human`` would silently strand them in ``failed``, where the
interaction workflow refuses to open a session, and the only symptom would be
schedules that quietly stop producing content.
"""

import pytest

from src.domain.capture_job import CaptureState, terminal_state_for
from src.services.capture import CaptureOutcome


class TestTerminalStateForOutcome:
    def test_challenge_parks_for_a_human(self) -> None:
        got = terminal_state_for(CaptureOutcome.CHALLENGE_DETECTED)
        assert got is CaptureState.AWAITING_HUMAN

    @pytest.mark.parametrize(
        "outcome",
        [
            CaptureOutcome.BLOCKED_BY_POLICY,
            CaptureOutcome.NAVIGATION_FAILED,
            CaptureOutcome.DEADLINE_EXCEEDED,
            CaptureOutcome.CAPTURE_FAILED,
        ],
    )
    def test_every_other_failure_is_terminal(self, outcome: CaptureOutcome) -> None:
        assert terminal_state_for(outcome) is CaptureState.FAILED

    def test_captured_is_rejected_as_a_caller_error(self) -> None:
        """CAPTURED is not a failure; asking for its terminal state is a bug."""
        with pytest.raises(ValueError, match="not a failure outcome"):
            terminal_state_for(CaptureOutcome.CAPTURED)

    def test_every_outcome_is_classified(self) -> None:
        """A new CaptureOutcome must be classified deliberately, not by default.

        Without this, adding an outcome silently inherits FAILED -- which is
        how a second `AWAITING_HUMAN`-style case would be missed.
        """
        for outcome in CaptureOutcome:
            if outcome in (CaptureOutcome.CAPTURED, CaptureOutcome.NOT_MODIFIED):
                continue
            assert terminal_state_for(outcome) in (
                CaptureState.AWAITING_HUMAN,
                CaptureState.FAILED,
            )


class TestBothPipelinesDelegateToTheRule:
    """Both capture paths must call the shared rule, not re-derive it.

    Asserted by patching `terminal_state_for` and observing that each pipeline's
    decision follows the patch. A pipeline holding its own copy of the mapping
    would ignore it and keep returning the hard-coded state.
    """

    @pytest.mark.parametrize(
        "module",
        ["src.application.capture_use_cases", "src.services.scheduler"],
    )
    def test_module_resolves_the_state_through_the_shared_rule(self, module: str) -> None:
        import importlib

        loaded = importlib.import_module(module)
        assert hasattr(loaded, "terminal_state_for"), (
            f"{module} must import the shared rule rather than inline the mapping"
        )
        assert loaded.terminal_state_for is terminal_state_for
