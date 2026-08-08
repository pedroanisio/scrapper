"""Collection use cases shared by the REST, MCP, and admin surfaces.

The point of this layer is that all three surfaces reject and accept the same
inputs. These tests drive it through a fake store, so they pin the validation
and error contract without a database.
"""

from datetime import UTC, datetime
from typing import Any

import pytest

from src.application.collection import (
    CollectionNotFound,
    add_capture_to_collection,
    exclude_capture_from_collection,
    remove_capture_from_collection,
    resolve_collection_request,
)
from src.domain.collection import Collection, InvalidCollection, MembershipKind
from src.domain.scoping import ScopeKind, UrlScope

NOW = datetime(2026, 8, 8, tzinfo=UTC)


class FakeCollectionStore:
    """Structural stand-in for PostgresCollectionRepository."""

    def __init__(self) -> None:
        self.rows: dict[int, Collection] = {}
        self.pins: set[tuple[int, int]] = set()
        self.exclusions: set[tuple[int, int]] = set()
        self.next_id = 1

    def add(
        self, *, name: str, description: str | None = None, scope: UrlScope | None = None
    ) -> Collection:
        made = Collection(
            id=self.next_id,
            name=name.strip(),
            description=description,
            scope=scope,
            created_at=NOW,
            updated_at=NOW,
        )
        self.rows[self.next_id] = made
        self.next_id += 1
        return made

    def get(self, collection_id: int) -> Collection | None:
        return self.rows.get(collection_id)

    def add_member(self, collection_id: int, scrap_id: int) -> None:
        self.exclusions.discard((collection_id, scrap_id))
        self.pins.add((collection_id, scrap_id))

    def exclude_member(self, collection_id: int, scrap_id: int) -> None:
        self.pins.discard((collection_id, scrap_id))
        self.exclusions.add((collection_id, scrap_id))

    def remove_member(self, collection_id: int, scrap_id: int) -> bool:
        before = len(self.pins) + len(self.exclusions)
        self.pins.discard((collection_id, scrap_id))
        self.exclusions.discard((collection_id, scrap_id))
        return len(self.pins) + len(self.exclusions) < before

    def membership_kind(self, collection_id: int) -> MembershipKind | None:
        collection = self.get(collection_id)
        if collection is None:
            return None
        edited = any(cid == collection_id for cid, _ in self.pins | self.exclusions)
        return collection.membership_kind_with_edits(has_manual_edits=edited)


class FakeCaptureLookup:
    """Minimal scrap-existence probe, mirroring the adapter's method."""

    def __init__(self, known: set[int]) -> None:
        self.known = known

    def get_scrap_url(self, content_id: int) -> str | None:
        return f"https://example.com/{content_id}" if content_id in self.known else None


@pytest.fixture
def store() -> FakeCollectionStore:
    return FakeCollectionStore()


@pytest.fixture
def captures() -> FakeCaptureLookup:
    return FakeCaptureLookup({1, 2})


class TestResolveCollectionRequest:
    """One validation path, so REST/MCP/admin cannot diverge."""

    def test_returns_none_scope_for_a_manual_collection(self) -> None:
        assert resolve_collection_request(scope_kind=None, scope_value=None) is None

    def test_builds_a_scope_from_kind_and_value(self) -> None:
        got = resolve_collection_request(scope_kind="domain", scope_value="example.com")
        assert got == UrlScope(ScopeKind.DOMAIN, "example.com")

    def test_rejects_an_unknown_scope_kind(self) -> None:
        with pytest.raises(ValueError, match="unknown scope kind"):
            resolve_collection_request(scope_kind="nonsense", scope_value="x")

    def test_rejects_a_kind_without_a_value(self) -> None:
        """A half-specified rule is a caller error, not an empty rule."""
        with pytest.raises(ValueError, match="scope_value is required"):
            resolve_collection_request(scope_kind="domain", scope_value=None)

    def test_rejects_a_value_without_a_kind(self) -> None:
        with pytest.raises(ValueError, match="scope_kind is required"):
            resolve_collection_request(scope_kind=None, scope_value="example.com")

    def test_propagates_an_invalid_scope_value(self) -> None:
        with pytest.raises(ValueError):
            resolve_collection_request(scope_kind="domain", scope_value="not a hostname")


class TestMembershipUseCases:
    def test_add_pins_an_existing_capture(
        self, store: FakeCollectionStore, captures: FakeCaptureLookup
    ) -> None:
        collection = store.add(name="c")
        add_capture_to_collection(collection.id or 0, 1, store=store, captures=captures)
        assert (collection.id, 1) in store.pins

    def test_add_rejects_a_missing_collection(
        self, store: FakeCollectionStore, captures: FakeCaptureLookup
    ) -> None:
        with pytest.raises(CollectionNotFound, match="collection 404 not found"):
            add_capture_to_collection(404, 1, store=store, captures=captures)

    def test_add_rejects_a_missing_capture(
        self, store: FakeCollectionStore, captures: FakeCaptureLookup
    ) -> None:
        """A dangling member would violate the FK anyway; fail with a clear message."""
        collection = store.add(name="c")
        with pytest.raises(ValueError, match="capture 99 not found"):
            add_capture_to_collection(collection.id or 0, 99, store=store, captures=captures)

    def test_exclude_vetoes_a_capture(
        self, store: FakeCollectionStore, captures: FakeCaptureLookup
    ) -> None:
        collection = store.add(name="c", scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        exclude_capture_from_collection(collection.id or 0, 1, store=store, captures=captures)
        assert (collection.id, 1) in store.exclusions

    def test_exclude_replaces_a_pin(
        self, store: FakeCollectionStore, captures: FakeCaptureLookup
    ) -> None:
        collection = store.add(name="c")
        cid = collection.id or 0
        add_capture_to_collection(cid, 1, store=store, captures=captures)
        exclude_capture_from_collection(cid, 1, store=store, captures=captures)
        assert (cid, 1) not in store.pins
        assert (cid, 1) in store.exclusions

    def test_remove_clears_a_hand_edit(
        self, store: FakeCollectionStore, captures: FakeCaptureLookup
    ) -> None:
        collection = store.add(name="c")
        cid = collection.id or 0
        add_capture_to_collection(cid, 1, store=store, captures=captures)
        assert remove_capture_from_collection(cid, 1, store=store) is True
        assert (cid, 1) not in store.pins

    def test_remove_reports_false_when_there_was_no_edit(self, store: FakeCollectionStore) -> None:
        collection = store.add(name="c")
        assert remove_capture_from_collection(collection.id or 0, 1, store=store) is False

    def test_remove_rejects_a_missing_collection(self, store: FakeCollectionStore) -> None:
        with pytest.raises(CollectionNotFound):
            remove_capture_from_collection(404, 1, store=store)


class TestKindReporting:
    def test_editing_a_rule_collection_makes_it_hybrid(
        self, store: FakeCollectionStore, captures: FakeCaptureLookup
    ) -> None:
        collection = store.add(name="c", scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        cid = collection.id or 0
        assert store.membership_kind(cid) is MembershipKind.RULE
        add_capture_to_collection(cid, 1, store=store, captures=captures)
        assert store.membership_kind(cid) is MembershipKind.HYBRID


class TestDomainErrorsSurface:
    def test_a_blank_name_raises_the_domain_error(self, store: FakeCollectionStore) -> None:
        """Construction validation stays in the domain, not duplicated here."""
        with pytest.raises(InvalidCollection):
            Collection.create(name="  ", now=NOW)

    def test_store_is_only_structurally_required(self, store: Any) -> None:
        """The use cases depend on a Protocol, never the concrete repository."""
        from src.application.collection import CollectionStore

        assert isinstance(store, CollectionStore)
