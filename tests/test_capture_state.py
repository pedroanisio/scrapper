import pytest

from src.domain.capture_job import CaptureState, InvalidCaptureTransition, validate_transition


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (CaptureState.QUEUED, CaptureState.NAVIGATING),
        (CaptureState.NAVIGATING, CaptureState.CAPTURED),
        (CaptureState.NAVIGATING, CaptureState.AWAITING_HUMAN),
        (CaptureState.NAVIGATING, CaptureState.FAILED),
        (CaptureState.CHALLENGE, CaptureState.AWAITING_HUMAN),
        (CaptureState.AWAITING_HUMAN, CaptureState.CAPTURED),
        (CaptureState.AWAITING_HUMAN, CaptureState.FAILED),
        (CaptureState.CAPTURED, CaptureState.EXTRACTING),
        (CaptureState.EXTRACTING, CaptureState.READY),
        (CaptureState.EXTRACTING, CaptureState.FAILED),
        (CaptureState.READY, CaptureState.CAPTURED),
        (CaptureState.FAILED, CaptureState.CAPTURED),
    ],
)
def test_capture_state_machine_accepts_declared_workflow(
    source: CaptureState, target: CaptureState
) -> None:
    validate_transition(source, target)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (CaptureState.QUEUED, CaptureState.READY),
        (CaptureState.NAVIGATING, CaptureState.EXTRACTING),
        (CaptureState.CHALLENGE, CaptureState.CAPTURED),
        (CaptureState.AWAITING_HUMAN, CaptureState.EXTRACTING),
        (CaptureState.CAPTURED, CaptureState.READY),
        (CaptureState.READY, CaptureState.NAVIGATING),
    ],
)
def test_capture_state_machine_rejects_skipped_or_terminal_transitions(
    source: CaptureState, target: CaptureState
) -> None:
    with pytest.raises(InvalidCaptureTransition, match=f"{source}.*{target}"):
        validate_transition(source, target)
