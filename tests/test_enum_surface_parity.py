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


def test_state_column_has_no_database_level_constraint() -> None:
    """Document the residual risk that finding #14 identifies and these tests do not close.

    Both adapters persist ``CaptureState`` into a plain ``TEXT`` column with no
    enum type or ``CHECK`` constraint, so any string is storable by a path that
    bypasses ``validate_transition``. Closing that properly is a schema change
    (a ``CHECK`` constraint or a native enum type) plus a migration for deployed
    databases — an architectural decision, not a test-only fix.

    This test asserts the gap is still real, so it fails once a constraint is
    added and this file must be updated to cover it.
    """
    sqlite_ddl = Path("src/db/sqlite_db.py").read_text(encoding="utf-8")
    postgres_ddl = Path("src/db/postgres_db.py").read_text(encoding="utf-8")
    for name, source in (("sqlite", sqlite_ddl), ("postgres", postgres_ddl)):
        assert "state TEXT NOT NULL" in source, (
            f"the {name} adapter no longer declares `state TEXT NOT NULL`; if a "
            "CHECK constraint or enum type was introduced, replace this "
            "placeholder with a real constraint test and update finding #14."
        )
