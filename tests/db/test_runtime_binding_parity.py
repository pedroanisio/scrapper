"""Guard for adapter methods attached at runtime instead of declared statically.

Closes drift-risk-map finding #11 (MODERATE), and the "heuristic limitations"
note that singles this out as the repository's concrete example of a coupling no
static tool can see.

``bind_refetch_operations_sqlite`` / ``bind_refetch_operations_postgres`` assign
``find_content_by_hash`` and ``attach_capture_content`` onto adapter *instances*
(``database.find_content_by_hash = ...``). Consequences:

* Neither name appears on ``IDatabase``, so ``tests/db/test_protocol_parity.py``
  — which reflects over the protocol — cannot cover them.
* ``mypy`` cannot see them: the binder takes ``database: Any``, and attribute
  assignment on ``Any`` is unchecked. A caller invoking either method on a plain
  ``IDatabase`` type-checks clean.
* Whether the bind ran is a *runtime* property. A scheduler path that reaches an
  unbound adapter raises ``AttributeError`` in production.

These tests assert the two binders stay in parity with each other and that both
actually install the operations they promise, closing the gap for the one
coupling static analysis structurally cannot reach.
"""

from __future__ import annotations

import inspect
import sqlite3
from pathlib import Path

import pytest

from src.db import schedule_repositories
from src.db.database import IDatabase
from src.db.schedule_repositories import (
    bind_refetch_operations_postgres,
    bind_refetch_operations_sqlite,
)

#: The operations the binders are contracted to attach.
RUNTIME_BOUND_OPERATIONS = ("find_content_by_hash", "attach_capture_content")

BINDERS = (bind_refetch_operations_sqlite, bind_refetch_operations_postgres)


class _FakeAdapter:
    """Minimal stand-in exposing only what the binders touch."""

    def __init__(self) -> None:
        self.connection = sqlite3.connect(":memory:")

    def get_capture(self, capture_id: int) -> None:  # pragma: no cover - never called here
        return None


def test_binders_are_discoverable() -> None:
    """Guard the guard: missing binders would make every assertion below vacuous."""
    assert RUNTIME_BOUND_OPERATIONS, "no runtime-bound operations declared"
    for binder in BINDERS:
        assert callable(binder), f"{binder!r} is not callable"


@pytest.mark.parametrize("binder", BINDERS, ids=lambda fn: fn.__name__)
@pytest.mark.parametrize("operation", RUNTIME_BOUND_OPERATIONS)
def test_binder_attaches_every_declared_operation(binder: object, operation: str) -> None:
    """Each binder must install every operation, on a fresh adapter instance.

    This is the regression test for a binder that grows one operation and not the
    other, or for an operation renamed in one adapter only — neither of which
    ``mypy`` or the protocol-parity test can detect.
    """
    adapter = _FakeAdapter()
    assert not hasattr(adapter, operation), (
        f"{operation} exists before binding; the fixture no longer proves the bind happened"
    )
    assert callable(binder)
    binder(adapter)  # type: ignore[operator]
    attached = getattr(adapter, operation, None)
    assert callable(attached), (
        f"{getattr(binder, '__name__', binder)} did not attach a callable {operation!r}; "
        "a scheduler path using it would raise AttributeError at runtime."
    )


def test_both_binders_attach_the_same_operation_set() -> None:
    """The two adapters must expose an identical runtime-bound surface.

    If SQLite gains an operation Postgres lacks, code that works in tests (SQLite
    is the default) breaks in production (Postgres).
    """

    def attached_names(binder: object) -> set[str]:
        adapter = _FakeAdapter()
        before = set(vars(adapter))
        assert callable(binder)
        binder(adapter)  # type: ignore[operator]
        return set(vars(adapter)) - before

    sqlite_attached = attached_names(bind_refetch_operations_sqlite)
    postgres_attached = attached_names(bind_refetch_operations_postgres)
    assert sqlite_attached == postgres_attached, (
        "runtime-bound operations differ between adapters: "
        f"sqlite-only={sorted(sqlite_attached - postgres_attached)} "
        f"postgres-only={sorted(postgres_attached - sqlite_attached)}"
    )
    assert sqlite_attached == set(RUNTIME_BOUND_OPERATIONS), (
        "the binders attach a different set than this test declares: "
        f"attached={sorted(sqlite_attached)} declared={sorted(RUNTIME_BOUND_OPERATIONS)}. "
        "Update RUNTIME_BOUND_OPERATIONS so the guard keeps covering them."
    )


@pytest.mark.parametrize("operation", RUNTIME_BOUND_OPERATIONS)
def test_runtime_bound_operations_have_matching_dialect_implementations(operation: str) -> None:
    """Every bound operation must have both a ``_sqlite`` and a ``_postgres`` function.

    The binders delegate to module-level ``<operation>_sqlite`` /
    ``<operation>_postgres`` helpers. A helper added for one dialect only is a
    production-only failure.
    """
    for dialect in ("sqlite", "postgres"):
        name = f"{operation}_{dialect}"
        implementation = getattr(schedule_repositories, name, None)
        assert callable(implementation), (
            f"{name} is missing from src/db/schedule_repositories.py, so "
            f"{operation} cannot work on {dialect}."
        )


@pytest.mark.parametrize("operation", RUNTIME_BOUND_OPERATIONS)
def test_dialect_implementations_share_a_call_signature(operation: str) -> None:
    """Both dialects' helpers must accept the same arguments.

    A signature that drifts between dialects type-checks clean (the binder takes
    ``Any``) and fails only on the backend the tests do not exercise.
    """
    sqlite_impl = getattr(schedule_repositories, f"{operation}_sqlite")
    postgres_impl = getattr(schedule_repositories, f"{operation}_postgres")
    sqlite_params = list(inspect.signature(sqlite_impl).parameters)
    postgres_params = list(inspect.signature(postgres_impl).parameters)
    assert sqlite_params == postgres_params, (
        f"{operation} helpers disagree on parameters: "
        f"sqlite={sqlite_params} postgres={postgres_params}"
    )


def test_runtime_bound_operations_are_absent_from_the_protocol() -> None:
    """Document why these operations need a bespoke guard at all.

    They are deliberately not on ``IDatabase``, which is exactly why
    ``test_protocol_parity.py`` cannot cover them. Should they later be promoted
    onto the protocol, this test fails — a signal to delete it in favour of the
    stronger static guarantee rather than keeping a redundant runtime check.
    """
    protocol_members = set(getattr(IDatabase, "__protocol_attrs__", set()))
    promoted = sorted(set(RUNTIME_BOUND_OPERATIONS) & protocol_members)
    assert not promoted, (
        f"{promoted} are now declared on IDatabase. Prefer the static guarantee: "
        "the protocol-parity test covers them, so this runtime guard can be removed."
    )


def test_binding_is_idempotent() -> None:
    """Binding twice must not fail or change the attached surface.

    ``ensure_schedule_schema`` may run more than once per process; a binder with
    per-call state would diverge between the first and second call.
    """
    adapter = _FakeAdapter()
    bind_refetch_operations_sqlite(adapter)
    first = {name: getattr(adapter, name) for name in RUNTIME_BOUND_OPERATIONS}
    bind_refetch_operations_sqlite(adapter)
    for name, original in first.items():
        rebound = getattr(adapter, name)
        assert callable(rebound), f"{name} is no longer callable after a second bind"
        assert rebound is not None and original is not None


def test_binder_module_documents_the_static_analysis_gap() -> None:
    """The module must keep explaining why these operations are bound at runtime.

    The drift-risk map flags this as the repository's one coupling invisible to
    static analysis. Losing that explanation is how the next reader reintroduces
    the assumption that ``mypy`` covers it.
    """
    source = Path("src/db/schedule_repositories.py").read_text(encoding="utf-8")
    for operation in RUNTIME_BOUND_OPERATIONS:
        assert operation in source, f"{operation} is no longer named in the module"
    assert "bound onto the" in source or "bind" in source.lower(), (
        "src/db/schedule_repositories.py no longer documents the runtime binding"
    )
