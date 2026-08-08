"""Collection orchestration shared by the REST, MCP, and admin surfaces.

Kept out of any transport layer so all three surfaces validate identically: a
scope that REST rejects must be rejected by MCP and the admin form too. The
membership *rule* stays in :mod:`src.domain.collection`; this module only
sequences the checks a caller must pass before an edit is persisted.

Existence checks are deliberate rather than left to the database. A pin for a
missing capture would violate the ``scraps`` foreign key and surface as an
opaque ``IntegrityError``; failing here names the id that was wrong.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from src.domain.collection import Collection, MembershipKind
from src.domain.scoping import ScopeKind, UrlScope


class CollectionApplicationError(Exception):
    """Base class for application-level failures in the collection context."""


class CollectionNotFound(CollectionApplicationError):
    """No collection exists with the requested id.

    Self-describing for the same reason the extraction errors are: the MCP tool
    layer surfaces ``str(exc)`` verbatim, with no context prefix of its own.
    """

    def __init__(self, collection_id: int | str) -> None:
        super().__init__(f"collection {collection_id} not found")


@runtime_checkable
class CollectionStore(Protocol):  # pragma: no cover - structural typing contract
    """The subset of the collection repository these use cases depend on."""

    def get(self, collection_id: int) -> Collection | None: ...
    def add_member(self, collection_id: int, scrap_id: int) -> None: ...
    def exclude_member(self, collection_id: int, scrap_id: int) -> None: ...
    def remove_member(self, collection_id: int, scrap_id: int) -> bool: ...
    def membership_kind(self, collection_id: int) -> MembershipKind | None: ...


@runtime_checkable
class CaptureLookup(Protocol):  # pragma: no cover - structural typing contract
    """Just enough of the database adapter to confirm a capture exists."""

    def get_scrap_url(self, content_id: int) -> str | None: ...


def resolve_collection_request(
    *, scope_kind: str | None, scope_value: str | None
) -> UrlScope | None:
    """Validate an optional membership rule, shared by every surface.

    Returns ``None`` for a purely curated collection. A half-specified rule --
    one bound without the other -- is a caller error rather than an empty rule,
    because silently ignoring it would produce a manual collection the caller
    believes is rule-based.
    """
    if scope_kind is None and scope_value is None:
        return None
    if scope_kind is None:
        raise ValueError("scope_kind is required when scope_value is given")
    if scope_value is None:
        raise ValueError("scope_value is required when scope_kind is given")
    try:
        kind = ScopeKind(scope_kind)
    except ValueError as exc:
        valid = ", ".join(k.value for k in ScopeKind)
        raise ValueError(f"unknown scope kind {scope_kind!r}; expected one of: {valid}") from exc
    return UrlScope(kind, scope_value)


def _require_collection(collection_id: int, *, store: CollectionStore) -> Collection:
    collection = store.get(collection_id)
    if collection is None:
        raise CollectionNotFound(collection_id)
    return collection


def _require_capture(scrap_id: int, *, captures: CaptureLookup) -> None:
    if captures.get_scrap_url(scrap_id) is None:
        raise ValueError(f"capture {scrap_id} not found")


def add_capture_to_collection(
    collection_id: int, scrap_id: int, *, store: CollectionStore, captures: CaptureLookup
) -> None:
    """Pin a capture into a collection, clearing any prior exclusion."""
    _require_collection(collection_id, store=store)
    _require_capture(scrap_id, captures=captures)
    store.add_member(collection_id, scrap_id)


def exclude_capture_from_collection(
    collection_id: int, scrap_id: int, *, store: CollectionStore, captures: CaptureLookup
) -> None:
    """Veto a capture, whether a rule or a pin admitted it."""
    _require_collection(collection_id, store=store)
    _require_capture(scrap_id, captures=captures)
    store.exclude_member(collection_id, scrap_id)


def remove_capture_from_collection(
    collection_id: int, scrap_id: int, *, store: CollectionStore
) -> bool:
    """Drop a hand edit, returning the capture to rule control.

    No capture existence check: removing an edit for an already-deleted scrap is
    a legitimate cleanup, and the row may be gone via ``ON DELETE CASCADE``.
    """
    _require_collection(collection_id, store=store)
    return store.remove_member(collection_id, scrap_id)
