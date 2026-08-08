"""Collections: named groupings of captures, curated or rule-defined.

A collection answers "which captures belong together?" for a human purpose the
crawl topology cannot express: a research theme, a competitor set, a reading
list. It is orthogonal to how a capture arrived — ad-hoc, scheduled, crawled,
or human-resolved captures all group the same way.

Membership is hybrid by design, because the two obvious models each fail alone:

- Purely manual curation cannot keep up with a site that publishes daily.
- A purely rule-based saved query cannot reject one bad page without narrowing
  the rule until it no longer describes the intent.

So a collection may carry a ``UrlScope`` rule, explicit pins, and explicit
exclusions. The effective set is ``(rule matches ∪ pins) - exclusions``, with
exclusion the strongest signal — the only way to veto. That union rule lives
here, in :meth:`Collection.includes`, so the API, admin, and repository cannot
each invent their own version of it.

The rule reuses ``UrlScope`` rather than a new matcher: extractors and every
other per-URL configuration already resolve scopes through the same value
object, so a collection scoped to ``techcrunch.com`` means exactly what an
extractor scoped to ``techcrunch.com`` means.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from src.domain.scoping import UrlScope

__all__ = [
    "Collection",
    "InvalidCollection",
    "MembershipKind",
]


class InvalidCollection(ValueError):
    """Raised when a collection's name or definition violates its invariants."""


class MembershipKind(StrEnum):
    """How a collection decides what belongs to it."""

    MANUAL = "manual"
    RULE = "rule"
    HYBRID = "hybrid"


@dataclass(frozen=True)
class Collection:
    """A named grouping of captures.

    ``scope`` is optional: without it the collection is purely curated, and it
    never matches by rule. With it, matching captures join automatically and
    hand edits layer on top.
    """

    id: int | None
    name: str
    description: str | None
    scope: UrlScope | None
    created_at: datetime | str
    updated_at: datetime | str

    def __post_init__(self) -> None:
        cleaned = self.name.strip()
        if not cleaned:
            raise InvalidCollection("name must not be blank")
        object.__setattr__(self, "name", cleaned)

    @classmethod
    def create(
        cls,
        *,
        name: str,
        now: datetime,
        description: str | None = None,
        scope: UrlScope | None = None,
    ) -> Collection:
        """Build an unpersisted collection whose timestamps start equal."""
        return cls(
            id=None,
            name=name,
            description=description,
            scope=scope,
            created_at=now,
            updated_at=now,
        )

    @property
    def membership_kind(self) -> MembershipKind:
        """Classify from the definition alone, ignoring any manual edits."""
        return MembershipKind.RULE if self.scope is not None else MembershipKind.MANUAL

    def membership_kind_with_edits(self, *, has_manual_edits: bool) -> MembershipKind:
        """Classify including hand edits.

        Computed rather than stored: a cached "is hybrid" flag would drift the
        moment a member is added or the last one removed.
        """
        if self.scope is None:
            return MembershipKind.MANUAL
        return MembershipKind.HYBRID if has_manual_edits else MembershipKind.RULE

    def matches_rule(self, url: str) -> bool:
        """Decide whether ``url`` is admitted by this collection's rule."""
        return self.scope is not None and self.scope.matches(url)

    def includes(self, *, url: str, pinned: bool, excluded: bool) -> bool:
        """Resolve effective membership: ``(rule ∪ pinned) - excluded``.

        Exclusion wins over a pin as well as over a rule match, so one veto
        expresses "not this one" whatever admitted the capture.
        """
        if excluded:
            return False
        return pinned or self.matches_rule(url)

    def rename(self, name: str, *, now: datetime) -> Collection:
        """Return a renamed copy; frozen aggregates evolve by replacement."""
        cleaned = name.strip()
        if not cleaned:
            raise InvalidCollection("name must not be blank")
        return replace(self, name=cleaned, updated_at=now)
