"""Collection persistence: membership, exclusions, and the effective set.

The union rule lives in the domain, but the *query* that resolves it lives
here, and the two must agree. These tests pin the SQL against the same cases
`tests/domain/test_collection.py` pins the pure rule against.
"""

from typing import Any

import pytest

from src.db.collection_repositories import (
    DuplicateCollectionName,
    build_collection_repository,
    collection_schema_exists,
    ensure_collection_schema,
)
from src.db.postgres_db import PostgresDB
from src.domain.collection import InvalidCollection, MembershipKind
from src.domain.scoping import ScopeKind, UrlScope


@pytest.fixture
def repo(postgres_db: PostgresDB) -> Any:
    ensure_collection_schema(postgres_db)
    return build_collection_repository(postgres_db)


def _scrap(postgres_db: PostgresDB, url: str) -> int:
    scrap_id = postgres_db.store_scrap(url, f"<html>{url}</html>")
    assert scrap_id is not None
    return scrap_id


class TestSchema:
    def test_schema_creation_is_idempotent(self, postgres_db: PostgresDB) -> None:
        ensure_collection_schema(postgres_db)
        ensure_collection_schema(postgres_db)
        assert collection_schema_exists(postgres_db) is True

    def test_existence_check_observes_the_preinstalled_schema(
        self, postgres_db: PostgresDB
    ) -> None:
        """The runtime probe observes migration output without mutating it."""
        assert collection_schema_exists(postgres_db) is True


class TestCrud:
    def test_add_and_get_round_trip(self, repo: Any) -> None:
        made = repo.add(name="research", description="a theme", scope=None)
        assert made.id is not None
        got = repo.get(made.id)
        assert got is not None
        assert (got.name, got.description) == ("research", "a theme")
        assert got.scope is None

    def test_scope_round_trips_as_a_value_object(self, repo: Any) -> None:
        scope = UrlScope(ScopeKind.DOMAIN, "techcrunch.com")
        made = repo.add(name="tc", description=None, scope=scope)
        got = repo.get(made.id)
        assert got is not None and got.scope == scope

    def test_names_are_unique(self, repo: Any) -> None:
        repo.add(name="dupe", description=None, scope=None)
        with pytest.raises(DuplicateCollectionName):
            repo.add(name="dupe", description=None, scope=None)

    def test_blank_name_is_rejected_before_storage(self, repo: Any) -> None:
        with pytest.raises(InvalidCollection):
            repo.add(name="   ", description=None, scope=None)

    def test_get_missing_returns_none(self, repo: Any) -> None:
        assert repo.get(404) is None

    def test_list_is_ordered_by_name(self, repo: Any) -> None:
        for name in ("zeta", "alpha", "mid"):
            repo.add(name=name, description=None, scope=None)
        assert [c.name for c in repo.list_all()] == ["alpha", "mid", "zeta"]

    def test_rename_persists(self, repo: Any) -> None:
        made = repo.add(name="before", description=None, scope=None)
        repo.rename(made.id, "after")
        got = repo.get(made.id)
        assert got is not None and got.name == "after"

    def test_delete_removes_the_collection(self, repo: Any) -> None:
        made = repo.add(name="gone", description=None, scope=None)
        assert repo.delete(made.id) is True
        assert repo.get(made.id) is None

    def test_delete_missing_reports_false(self, repo: Any) -> None:
        assert repo.delete(404) is False


class TestManualMembership:
    def test_pinned_member_appears(self, repo: Any, postgres_db: PostgresDB) -> None:
        collection = repo.add(name="manual", description=None, scope=None)
        scrap_id = _scrap(postgres_db, "https://x.com/a")
        repo.add_member(collection.id, scrap_id)
        assert [row.scrap_id for row in repo.list_members(collection.id)] == [scrap_id]

    def test_adding_twice_is_idempotent(self, repo: Any, postgres_db: PostgresDB) -> None:
        collection = repo.add(name="manual", description=None, scope=None)
        scrap_id = _scrap(postgres_db, "https://x.com/a")
        repo.add_member(collection.id, scrap_id)
        repo.add_member(collection.id, scrap_id)
        assert len(repo.list_members(collection.id)) == 1

    def test_removing_a_pin_drops_it(self, repo: Any, postgres_db: PostgresDB) -> None:
        collection = repo.add(name="manual", description=None, scope=None)
        scrap_id = _scrap(postgres_db, "https://x.com/a")
        repo.add_member(collection.id, scrap_id)
        assert repo.remove_member(collection.id, scrap_id) is True
        assert repo.list_members(collection.id) == []

    def test_deleting_a_scrap_removes_its_membership(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        """Membership must not outlive its capture."""
        collection = repo.add(name="manual", description=None, scope=None)
        scrap_id = _scrap(postgres_db, "https://x.com/a")
        repo.add_member(collection.id, scrap_id)
        postgres_db.delete_scrap(scrap_id)
        assert repo.list_members(collection.id) == []

    def test_deleting_a_collection_removes_its_memberships(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        collection = repo.add(name="manual", description=None, scope=None)
        scrap_id = _scrap(postgres_db, "https://x.com/a")
        repo.add_member(collection.id, scrap_id)
        repo.delete(collection.id)
        assert repo.list_members(collection.id) == []


class TestRuleAndHybridMembership:
    """The SQL must resolve `(rule ∪ pins) - exclusions` exactly as the domain does."""

    def test_rule_admits_matching_captures_without_pinning(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        collection = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        inside = _scrap(postgres_db, "https://example.com/a")
        _scrap(postgres_db, "https://other.com/a")
        assert [row.scrap_id for row in repo.list_members(collection.id)] == [inside]

    def test_subdomains_are_admitted_by_a_domain_rule(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        collection = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        sub = _scrap(postgres_db, "https://news.example.com/a")
        assert [row.scrap_id for row in repo.list_members(collection.id)] == [sub]

    def test_pin_adds_a_capture_the_rule_would_reject(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        collection = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        outside = _scrap(postgres_db, "https://other.com/a")
        repo.add_member(collection.id, outside)
        assert outside in [row.scrap_id for row in repo.list_members(collection.id)]

    def test_exclusion_removes_a_rule_matched_capture(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        collection = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        unwanted = _scrap(postgres_db, "https://example.com/spam")
        repo.exclude_member(collection.id, unwanted)
        assert repo.list_members(collection.id) == []

    def test_exclusion_beats_an_explicit_pin(self, repo: Any, postgres_db: PostgresDB) -> None:
        collection = repo.add(name="manual", description=None, scope=None)
        scrap_id = _scrap(postgres_db, "https://x.com/a")
        repo.add_member(collection.id, scrap_id)
        repo.exclude_member(collection.id, scrap_id)
        assert repo.list_members(collection.id) == []

    def test_reinstating_clears_the_exclusion(self, repo: Any, postgres_db: PostgresDB) -> None:
        collection = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        scrap_id = _scrap(postgres_db, "https://example.com/a")
        repo.exclude_member(collection.id, scrap_id)
        assert repo.reinstate_member(collection.id, scrap_id) is True
        assert [row.scrap_id for row in repo.list_members(collection.id)] == [scrap_id]

    def test_a_manual_collection_never_absorbs_everything(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        """A NULL scope must not degrade into 'match all'."""
        collection = repo.add(name="manual", description=None, scope=None)
        _scrap(postgres_db, "https://example.com/a")
        _scrap(postgres_db, "https://other.com/b")
        assert repo.list_members(collection.id) == []


class TestCountsAndKind:
    def test_count_matches_the_member_list(self, repo: Any, postgres_db: PostgresDB) -> None:
        collection = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        _scrap(postgres_db, "https://example.com/a")
        _scrap(postgres_db, "https://example.com/b")
        assert repo.count_members(collection.id) == len(repo.list_members(collection.id)) == 2

    def test_kind_reports_hybrid_once_a_rule_collection_is_edited(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        collection = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        assert repo.membership_kind(collection.id) is MembershipKind.RULE
        repo.add_member(collection.id, _scrap(postgres_db, "https://other.com/a"))
        assert repo.membership_kind(collection.id) is MembershipKind.HYBRID

    def test_kind_reports_manual_for_a_scopeless_collection(self, repo: Any) -> None:
        collection = repo.add(name="manual", description=None, scope=None)
        assert repo.membership_kind(collection.id) is MembershipKind.MANUAL


class TestPrefilterIsConservative:
    """The SQL narrowing may over-admit, but must never under-admit.

    `list_members` narrows candidate rows in SQL before the domain decides.
    That is only safe while the narrowing is a superset of what the domain
    accepts -- otherwise it silently becomes a second, disagreeing matcher.
    These cases pin the two ways it could go wrong.
    """

    def test_a_pin_outside_the_scope_survives_narrowing(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        """Regression: narrowing on the scope alone dropped pinned outsiders."""
        collection = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        inside = _scrap(postgres_db, "https://example.com/a")
        outside = _scrap(postgres_db, "https://unrelated.test/z")
        repo.add_member(collection.id, outside)
        assert sorted(row.scrap_id for row in repo.list_members(collection.id)) == sorted(
            [inside, outside]
        )

    def test_a_substring_match_is_still_rejected_by_the_domain(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        """The LIKE prefilter admits this row; the domain must reject it.

        `example.com` appears in the path, not the hostname, so a SQL-only
        implementation would wrongly include it.
        """
        collection = repo.add(
            name="tc", description=None, scope=UrlScope(ScopeKind.DOMAIN, "example.com")
        )
        _scrap(postgres_db, "https://other.test/redirect?to=example.com/a")
        assert repo.list_members(collection.id) == []

    def test_pattern_scopes_resolve_through_the_python_regex(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        """PATTERN has no safe SQL equivalent, so it must fall back cleanly."""
        collection = repo.add(
            name="re",
            description=None,
            scope=UrlScope(ScopeKind.PATTERN, r"/category/[a-z]+/$"),
        )
        hit = _scrap(postgres_db, "https://example.com/category/startups/")
        _scrap(postgres_db, "https://example.com/category/123/")
        assert [row.scrap_id for row in repo.list_members(collection.id)] == [hit]

    def test_exact_scope_matches_only_the_whole_url(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        collection = repo.add(
            name="one",
            description=None,
            scope=UrlScope(ScopeKind.EXACT, "https://example.com/a"),
        )
        hit = _scrap(postgres_db, "https://example.com/a")
        _scrap(postgres_db, "https://example.com/a/deeper")
        assert [row.scrap_id for row in repo.list_members(collection.id)] == [hit]

    def test_an_exclusion_removes_only_that_member(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        """Regression: excluding one member emptied the whole collection.

        For a PATTERN scope the SQL prefilter is empty, and the empty string was
        conflated with "no rule filter needed" -- so once any hand edit existed
        the candidate set collapsed to just the edited rows, discarding every
        other rule match. Caught on live data (6 members -> 0 after one
        exclusion), not by the earlier single-member cases.
        """
        collection = repo.add(
            name="re", description=None, scope=UrlScope(ScopeKind.PATTERN, r"/category/")
        )
        keep_a = _scrap(postgres_db, "https://example.com/category/a/")
        keep_b = _scrap(postgres_db, "https://example.com/category/b/")
        drop = _scrap(postgres_db, "https://example.com/category/c/")
        repo.exclude_member(collection.id, drop)
        assert sorted(row.scrap_id for row in repo.list_members(collection.id)) == sorted(
            [keep_a, keep_b]
        )

    def test_a_pin_does_not_shrink_a_pattern_collection(
        self, repo: Any, postgres_db: PostgresDB
    ) -> None:
        """The same collapse, reached by pinning instead of excluding."""
        collection = repo.add(
            name="re2", description=None, scope=UrlScope(ScopeKind.PATTERN, r"/category/")
        )
        matched = _scrap(postgres_db, "https://example.com/category/a/")
        outsider = _scrap(postgres_db, "https://example.com/other/")
        repo.add_member(collection.id, outsider)
        assert sorted(row.scrap_id for row in repo.list_members(collection.id)) == sorted(
            [matched, outsider]
        )
