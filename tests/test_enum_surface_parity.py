"""Completeness guards for enums whose members are restated outside Python.

Closes drift-risk-map findings #13 and #14 (MODERATE).

**#13 — ``CaptureOutcome``**: the six members are restated in ``README.md`` and,
historically, in a route-level status map. ``tests/test_deployment.py`` already
asserts each value appears in the README, but it does so against a *hardcoded
list of six strings*. That guard cannot fail for the drift it is meant to catch:
adding a seventh member leaves the hardcoded tuple untouched, so the new outcome
is required to appear nowhere. The tests here iterate the enum itself, so the
enum is the source of truth and a new member forces a documentation update.

**#14 — ``CaptureState``**: persisted into a plain ``TEXT`` column in both
adapters with no DB-level enum or ``CHECK`` constraint, so the database will
accept any string. ``validate_transition`` guards the legal graph, but only on
paths that call it. These tests pin the transition graph to the enum — every
state must be reachable and every terminal state declared — so a new member
cannot be added without deciding how it is entered and left.

Neither test asserts prose correctness; both assert *enumerable completeness*,
which is what the hardcoded lists silently stopped doing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.domain.capture_job import CaptureState, validate_transition
from src.services.capture import CaptureOutcome

README = Path("README.md")


def test_capture_outcome_enum_is_not_empty() -> None:
    """Guard the guard: an empty enum would make every parametrised case vacuous."""
    assert list(CaptureOutcome), "CaptureOutcome has no members"
    assert CaptureOutcome.CAPTURED in CaptureOutcome, "expected a CAPTURED member"


@pytest.mark.parametrize("outcome", list(CaptureOutcome), ids=lambda item: item.value)
def test_every_capture_outcome_is_documented_in_readme(outcome: CaptureOutcome) -> None:
    """Each ``CaptureOutcome`` member must be documented as a backticked value.

    Derived from the enum rather than a hardcoded list, so adding a member makes
    this fail until the README is updated. That is the exact drift the existing
    hardcoded assertion in ``tests/test_deployment.py`` cannot catch.
    """
    readme = README.read_text(encoding="utf-8")
    assert f"`{outcome.value}`" in readme, (
        f"CaptureOutcome.{outcome.name} ({outcome.value!r}) is not documented in "
        f"{README}. Every outcome the API can return must be documented, or "
        "clients cannot dispatch on it."
    )


def test_capture_state_enum_is_not_empty() -> None:
    """Guard the guard for the state-graph assertions below."""
    assert list(CaptureState), "CaptureState has no members"
    assert CaptureState.QUEUED in CaptureState, "expected a QUEUED member"


def _legal_transitions() -> set[tuple[CaptureState, CaptureState]]:
    """Every ordered state pair that ``validate_transition`` permits.

    Probing the validator rather than importing its table keeps this honest: it
    measures the behaviour callers actually get.
    """
    legal: set[tuple[CaptureState, CaptureState]] = set()
    for source in CaptureState:
        for target in CaptureState:
            try:
                validate_transition(source, target)
            except Exception:
                continue
            legal.add((source, target))
    return legal


LEGAL_TRANSITIONS = _legal_transitions()


def test_transition_graph_is_not_degenerate() -> None:
    """The validator must permit some transitions and forbid some others.

    A validator that accepted everything (or nothing) would make the reachability
    assertions below meaningless.
    """
    assert LEGAL_TRANSITIONS, "validate_transition permits no transitions at all"
    total_pairs = len(list(CaptureState)) ** 2
    assert len(LEGAL_TRANSITIONS) < total_pairs, (
        "validate_transition permits every state pair, so it enforces nothing"
    )


@pytest.mark.parametrize("state", list(CaptureState), ids=lambda item: item.value)
def test_every_capture_state_is_reachable_or_initial(state: CaptureState) -> None:
    """No state may be orphaned: it is either the initial state or has an entry edge.

    A member added to the enum but wired into no transition is dead code that the
    ``TEXT`` column would nonetheless happily store, since there is no DB-level
    constraint. This forces the author to declare how the state is entered.
    """
    if state is CaptureState.QUEUED:
        pytest.skip("QUEUED is the documented initial state and needs no entry edge")
    entries = sorted(
        source.value
        for source, target in LEGAL_TRANSITIONS
        if target is state and source is not state
    )
    assert entries, (
        f"CaptureState.{state.name} ({state.value!r}) has no legal incoming transition, "
        "so nothing can ever put a capture into it. Wire it into validate_transition "
        "or remove it from the enum."
    )


@pytest.mark.parametrize("state", list(CaptureState), ids=lambda item: item.value)
def test_every_capture_state_progresses_or_is_terminal(state: CaptureState) -> None:
    """Each state either has an outgoing transition or is an accepted terminal state.

    Pins the terminal set explicitly. Adding a member that neither progresses nor
    is declared terminal fails here, rather than stranding captures in production.
    """
    terminal = {CaptureState.READY, CaptureState.FAILED}
    exits = sorted(
        target.value
        for source, target in LEGAL_TRANSITIONS
        if source is state and target is not state
    )
    if state in terminal:
        return
    assert exits, (
        f"CaptureState.{state.name} ({state.value!r}) has no outgoing transition and is "
        f"not one of the declared terminal states {sorted(item.value for item in terminal)}. "
        "A capture entering it can never leave."
    )


def test_every_state_column_is_constrained_at_the_database_level() -> None:
    """The residual risk this file used to merely document is now closed.

    The previous version of this test asserted that ``state TEXT NOT NULL`` was
    still unconstrained, deliberately failing once someone fixed it. That day
    arrived: ``PostgresDB._enforce_state_constraints`` now adds a ``CHECK`` per
    state column, generated from the enum, so a string the domain does not define
    is unstorable by *any* path -- including a direct SQL write, an import, or a
    new adapter method that never calls ``validate_transition``.

    Asserted here against the declaration table rather than a live database so
    the coupling is checked even without a container; the behavioural proof (an
    undefined state actually raising ``CheckViolation``, and every enum member
    remaining storable) lives in
    ``tests/db/test_schema_upgrade_parity.py::TestStateColumnsAreConstrainedByTheDatabase``.
    """
    from src.db.postgres_db import _STATE_CONSTRAINTS

    constrained = {(table, column) for table, column, _enum, _nullable in _STATE_CONSTRAINTS}

    assert ("capture_jobs", "state") in constrained, "the capture state column lost its constraint"
    assert ("capture_transitions", "to_state") in constrained
    assert ("interaction_sessions", "state") in constrained

    enums = {enum for _table, _column, enum, _nullable in _STATE_CONSTRAINTS}
    assert CaptureState in enums, "capture states are no longer pinned to the enum"

    # The allowed set must be derived, not transcribed: a hardcoded member list
    # would silently reject a state added to the enum later.
    source = Path("src/db/postgres_db.py").read_text(encoding="utf-8")
    assert "member.value for member in enum" in source, (
        "the CHECK constraint no longer generates its allowed values from the "
        "enum; a transcribed list would reject a newly added state"
    )
