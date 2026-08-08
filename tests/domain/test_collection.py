"""Collection domain: a named grouping of captures.

Membership is deliberately hybrid. A collection may carry a rule (a `UrlScope`,
the same value object HXL extractors and every other per-site configuration
use) and may also carry hand-picked members. The effective set is the union,
minus explicit exclusions.

The exclusion axis is what makes the hybrid honest: without it, a rule-based
collection has no way to reject a single unwanted page except by narrowing the
rule until it stops describing intent.
"""

from datetime import UTC, datetime

import pytest

from src.domain.collection import (
    Collection,
    InvalidCollection,
    MembershipKind,
)
from src.domain.scoping import ScopeKind, UrlScope

NOW = datetime(2026, 8, 7, 12, 0, tzinfo=UTC)


def _collection(**overrides: object) -> Collection:
    defaults: dict[str, object] = {
        "id": 1,
        "name": "research",
        "description": None,
        "scope": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    defaults.update(overrides)
    return Collection(**defaults)  # type: ignore[arg-type]


class TestConstruction:
    def test_create_sets_equal_timestamps(self) -> None:
        made = Collection.create(name="research", now=NOW)
        assert made.created_at == made.updated_at == NOW
        assert made.id is None  # not yet persisted

    def test_name_is_required(self) -> None:
        with pytest.raises(InvalidCollection, match="name must not be blank"):
            Collection.create(name="   ", now=NOW)

    def test_name_is_trimmed(self) -> None:
        assert Collection.create(name="  research  ", now=NOW).name == "research"

    def test_scope_is_optional(self) -> None:
        assert Collection.create(name="manual", now=NOW).scope is None

    def test_rule_based_collection_carries_a_scope(self) -> None:
        scope = UrlScope(ScopeKind.DOMAIN, "techcrunch.com")
        assert Collection.create(name="tc", scope=scope, now=NOW).scope == scope


class TestMembershipMode:
    """A collection reports how it decides membership, for UI and API alike."""

    def test_manual_when_no_scope(self) -> None:
        assert _collection().membership_kind is MembershipKind.MANUAL

    def test_rule_based_when_scope_present(self) -> None:
        got = _collection(scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        assert got.membership_kind is MembershipKind.RULE

    def test_hybrid_is_reported_once_a_scope_collection_has_manual_edits(self) -> None:
        """The kind is a property of the DEFINITION plus its edits, so it is
        computed from both rather than stored and left to drift."""
        got = _collection(scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        assert got.membership_kind_with_edits(has_manual_edits=True) is MembershipKind.HYBRID
        assert got.membership_kind_with_edits(has_manual_edits=False) is MembershipKind.RULE

    def test_a_manual_collection_stays_manual_with_edits(self) -> None:
        assert _collection().membership_kind_with_edits(has_manual_edits=True) is (
            MembershipKind.MANUAL
        )


class TestRuleMatching:
    def test_a_scopeless_collection_never_matches_by_rule(self) -> None:
        """Manual collections must not silently absorb every capture."""
        assert _collection().matches_rule("https://example.com/a") is False

    def test_scope_decides_for_a_rule_based_collection(self) -> None:
        got = _collection(scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        assert got.matches_rule("https://example.com/a") is True
        assert got.matches_rule("https://other.com/a") is False


class TestRename:
    def test_rename_returns_a_new_value_and_bumps_updated_at(self) -> None:
        later = datetime(2026, 8, 8, tzinfo=UTC)
        renamed = _collection().rename("archive", now=later)
        assert renamed.name == "archive"
        assert renamed.updated_at == later
        assert renamed.created_at == NOW

    def test_rename_rejects_a_blank_name(self) -> None:
        with pytest.raises(InvalidCollection, match="name must not be blank"):
            _collection().rename("  ", now=NOW)


class TestEffectiveMembership:
    """The union rule, expressed once in the domain so every layer agrees."""

    def test_explicit_member_is_included_without_a_rule(self) -> None:
        assert _collection().includes(url="https://x.com/a", pinned=True, excluded=False) is True

    def test_rule_match_is_included_without_being_pinned(self) -> None:
        got = _collection(scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        assert got.includes(url="https://example.com/a", pinned=False, excluded=False) is True

    def test_exclusion_overrides_a_rule_match(self) -> None:
        got = _collection(scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        assert got.includes(url="https://example.com/a", pinned=False, excluded=True) is False

    def test_exclusion_overrides_an_explicit_pin(self) -> None:
        """Exclusion is the strongest signal: it is the only way to veto."""
        got = _collection(scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        assert got.includes(url="https://example.com/a", pinned=True, excluded=True) is False

    def test_unrelated_url_is_absent(self) -> None:
        got = _collection(scope=UrlScope(ScopeKind.DOMAIN, "example.com"))
        assert got.includes(url="https://other.com/a", pinned=False, excluded=False) is False
