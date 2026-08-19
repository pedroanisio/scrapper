"""Completeness guard for the PostgreSQL IDatabase implementation.

IDatabase is a typing.Protocol, and listing it as a base class does not make
Python reject an incomplete implementation the way an ABC would. A missing
member can otherwise survive until a production call reaches it.

These tests reflect over every protocol member and require the sole production
adapter to expose a callable implementation. Signature compatibility remains
mypy's responsibility.
"""

from __future__ import annotations

import inspect
from typing import Protocol, get_type_hints

from src.db.database import IDatabase
from src.db.postgres_db import PostgresDB


def _protocol_members(protocol: type) -> list[str]:
    """Return the public members the protocol declares."""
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
    """Guard the guard: an empty member list would make completeness vacuous."""
    assert PROTOCOL_MEMBERS, "no members discovered on IDatabase"
    for expected in ("store_scrap", "get_scrap_by_url", "close"):
        assert expected in PROTOCOL_MEMBERS


def test_postgres_implements_every_protocol_member() -> None:
    """PostgreSQL must provide every member IDatabase declares."""
    missing = [name for name in PROTOCOL_MEMBERS if getattr(PostgresDB, name, None) is None]
    assert not missing, f"PostgresDB is missing IDatabase members: {missing}"


def test_postgres_protocol_members_are_callable() -> None:
    """Declared methods must not be shadowed by non-callable attributes."""
    not_callable = [
        name
        for name in PROTOCOL_MEMBERS
        if (attribute := getattr(PostgresDB, name, None)) is not None
        and not callable(attribute)
        and not isinstance(attribute, property)
    ]
    assert not not_callable, f"PostgresDB has non-callable members: {not_callable}"
