"""Guard for adapter methods attached at runtime instead of declared statically.

Closes drift-risk-map finding #11 (MODERATE), and the "heuristic limitations"
note that singles this out as the repository's concrete example of a coupling no
static tool can see.

``bind_refetch_operations_postgres`` assigns ``find_content_by_hash`` and
``attach_capture_content`` onto adapter *instances*
(``database.find_content_by_hash = ...``). Consequences:

* Neither name appears on ``IDatabase``, so ``tests/db/test_protocol_parity.py``
  — which reflects over the protocol — cannot cover them.
* ``mypy`` cannot see them: the binder takes ``database: Any``, and attribute
  assignment on ``Any`` is unchecked. A caller invoking either method on a plain
  ``IDatabase`` type-checks clean.
* Whether the bind ran is a *runtime* property. A scheduler path that reaches an
  unbound adapter raises ``AttributeError`` in production.

These tests assert the binder actually installs every operation it promises,
closing the gap for the one coupling static analysis structurally cannot reach.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from src.db import schedule_repositories
from src.db.schedule_repositories import bind_refetch_operations_postgres

#: The operations the binder is contracted to attach.
RUNTIME_BOUND_OPERATIONS = ("find_content_by_hash", "attach_capture_content")


class _FakeAdapter:
    """Minimal stand-in exposing only what the binder touches."""

    def __init__(self) -> None:
        self.connection: Any = None

    def get_capture(self, capture_id: int) -> None:  # pragma: no cover - never called here
        return None


def test_binder_is_discoverable() -> None:
    """Guard the guard: a missing binder would make every assertion below vacuous."""
    assert RUNTIME_BOUND_OPERATIONS, "no runtime-bound operations declared"
    assert callable(bind_refetch_operations_postgres)


@pytest.mark.parametrize("operation", RUNTIME_BOUND_OPERATIONS)
def test_binder_attaches_every_declared_operation(operation: str) -> None:
    """A declared operation that the binder forgets fails here, not in production."""
    adapter = _FakeAdapter()
    assert not hasattr(adapter, operation), f"{operation} must not exist before binding"

    bind_refetch_operations_postgres(adapter)

    assert hasattr(adapter, operation), (
        f"bind_refetch_operations_postgres did not attach {operation!r}; a scheduler "
        f"path reaching this adapter would raise AttributeError at runtime."
    )
    assert callable(getattr(adapter, operation))


@pytest.mark.parametrize("operation", RUNTIME_BOUND_OPERATIONS)
def test_every_bound_operation_has_a_module_level_implementation(operation: str) -> None:
    """The binder delegates to ``<operation>_postgres``; that function must exist."""
    name = f"{operation}_postgres"
    implementation = getattr(schedule_repositories, name, None)
    assert implementation is not None, (
        f"{name} is missing, so binding {operation!r} would attach a broken callable."
    )
    assert callable(implementation)
    # Every implementation takes the connection first; a signature that drifts from
    # that shape breaks the binder's call without any static signal.
    parameters = list(inspect.signature(implementation).parameters)
    assert parameters and parameters[0] == "connection", (
        f"{name} must take 'connection' first; got {parameters}"
    )
