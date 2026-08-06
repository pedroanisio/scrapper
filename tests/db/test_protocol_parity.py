"""Completeness guard for the ``IDatabase`` protocol implementations.

Closes drift-risk-map finding #2 (CRITICAL). ``IDatabase`` is a
:class:`typing.Protocol`, and listing it as a base class does **not** make
Python or ``mypy`` reject an incomplete implementation the way an ABC would: a
missing method surfaces only if the type checker happens to see a call site
that needs it. ``DatabaseFactory`` returns the declared type ``IDatabase``,
erasing which concrete adapter is in play, and the test suite defaults to
SQLite. A method added to the protocol and implemented in one adapter only
therefore passes CI and raises ``AttributeError`` in production.

This test reflects over the protocol's declared members and asserts both
adapters actually provide each one, so the gap becomes a test failure at
introduction time.

Signature compatibility is intentionally not asserted here — that is ``mypy``'s
job and it does run in CI. What ``mypy`` cannot do is notice a member that no
typed call site exercises, which is exactly the hole this closes.
"""

from __future__ import annotations

import inspect
from typing import Protocol, get_type_hints

import pytest

from src.db.database import IDatabase
from src.db.postgres_db import PostgresDB
from src.db.sqlite_db import SQLiteDB

ADAPTERS = (SQLiteDB, PostgresDB)


def _protocol_members(protocol: type) -> list[str]:
    """Return the public members ``protocol`` declares.

    ``__protocol_attrs__`` is a CPython implementation detail, so fall back to
    walking the class body when it is absent — a silently empty member list
    would make every assertion below vacuous.
    """
    attrs: set[str] = set(getattr(protocol, "__protocol_attrs__", set()))
    if not attrs:
        for name, value in vars(protocol).items():
            if name.startswith("_"):
                continue
            if inspect.isfunction(value) or isinstance(value, property):
                attrs.add(name)
        attrs.update(get_type_hints(protocol))
    excluded = set(vars(Protocol)) | {"__init__", "__subclasshook__"}
    return sorted(name for name in attrs if not name.startswith("_") and name not in excluded)


PROTOCOL_MEMBERS = _protocol_members(IDatabase)


def test_protocol_member_discovery_is_not_vacuous() -> None:
    """Guard the guard: an empty member list would make the parity tests pass trivially."""
    assert PROTOCOL_MEMBERS, "no members discovered on IDatabase; the reflection helper is broken"
    # Anchor on methods that must exist for the service to function at all.
    for expected in ("store_scrap", "get_scrap_by_url", "close"):
        assert expected in PROTOCOL_MEMBERS, (
            f"expected {expected} among discovered members, got {PROTOCOL_MEMBERS}"
        )


@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda cls: cls.__name__)
def test_adapter_implements_every_protocol_member(adapter: type) -> None:
    """Both adapters must provide every member ``IDatabase`` declares."""
    missing = [name for name in PROTOCOL_MEMBERS if getattr(adapter, name, None) is None]
    assert not missing, f"{adapter.__name__} is missing IDatabase members: {missing}"


@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda cls: cls.__name__)
def test_adapter_protocol_members_are_callable(adapter: type) -> None:
    """Declared methods must be callable, not shadowed by a non-callable attribute."""
    not_callable = [
        name
        for name in PROTOCOL_MEMBERS
        if (attribute := getattr(adapter, name, None)) is not None
        and not callable(attribute)
        and not isinstance(attribute, property)
    ]
    assert not not_callable, (
        f"{adapter.__name__} has non-callable IDatabase members: {not_callable}"
    )


def test_adapters_expose_the_same_public_database_surface() -> None:
    """Neither adapter may grow a public data-access method the other lacks.

    The drift-risk map flagged an unexplained method-count asymmetry between the
    adapters. Any public method present on one adapter and absent from the other
    is a divergence that callers holding an ``IDatabase`` cannot rely on, so it
    must be declared on the protocol (making it a parity requirement) or made
    private.
    """

    def public_methods(adapter: type) -> set[str]:
        return {
            name
            for name, value in inspect.getmembers(adapter, callable)
            if not name.startswith("_")
        }

    sqlite_only = sorted(public_methods(SQLiteDB) - public_methods(PostgresDB))
    postgres_only = sorted(public_methods(PostgresDB) - public_methods(SQLiteDB))
    assert not sqlite_only, f"public methods only on SQLiteDB: {sqlite_only}"
    assert not postgres_only, f"public methods only on PostgresDB: {postgres_only}"
