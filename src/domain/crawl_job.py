"""Durable breadth-first crawl aggregate.

A crawl expands one seed URL into further captures by following in-scope links
found in already-rendered pages, up to a bounded depth and page count. Every
discovered URL becomes an ordinary capture flowing through the same durable
queue, politeness gate, and extraction pipeline as a single ``POST /scrape``;
the crawl only adds lineage (which crawl, what depth, which parent) and the
frontier bookkeeping that keeps expansion finite.

Termination is guaranteed, not merely likely. Every child is enqueued at a
strictly greater depth than its parent, depth is capped at ``max_depth``, each
page contributes finitely many links, and a per-crawl uniqueness constraint
enqueues any URL at most once. The number of captures is therefore bounded by
``min(max_pages, |in-scope URLs reachable within max_depth|)`` and the crawl
always halts. Four independent stop conditions enforce this: the depth budget,
the page cap, the scope filter, and manual cancellation.

This module is deliberately dependency-free. ``tests/test_architecture.py``
forbids framework and driver imports under ``src/domain``; the registrable
domain used to build a default same-site scope is computed by the caller (the
API/application layer) and passed in as a plain scope value, so the aggregate
never reaches into the services layer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from src.domain.scoping import UrlScope

__all__ = [
    "CrawlJob",
    "CrawlState",
    "InvalidCrawlJob",
    "InvalidCrawlTransition",
    "validate_crawl_transition",
]


class CrawlState(StrEnum):
    """Persisted lifecycle of one breadth-first crawl."""

    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class InvalidCrawlJob(ValueError):
    """Raised when a crawl's depth or page budget violates its invariants."""


class InvalidCrawlTransition(ValueError):
    """Raised when a crawl skips or re-enters a lifecycle stage."""


# A crawl only ever leaves RUNNING once, into exactly one terminal state.
_ALLOWED_CRAWL_TRANSITIONS: dict[CrawlState, frozenset[CrawlState]] = {
    CrawlState.RUNNING: frozenset({CrawlState.COMPLETED, CrawlState.CANCELLED, CrawlState.FAILED}),
    CrawlState.COMPLETED: frozenset(),
    CrawlState.CANCELLED: frozenset(),
    CrawlState.FAILED: frozenset(),
}


def validate_crawl_transition(source: CrawlState, target: CrawlState) -> None:
    """Validate one crawl lifecycle edge before an adapter persists it."""
    if target not in _ALLOWED_CRAWL_TRANSITIONS[source]:
        raise InvalidCrawlTransition(f"Invalid crawl transition: {source} -> {target}")


@dataclass(frozen=True)
class CrawlJob:
    """A bounded breadth-first crawl rooted at one seed URL.

    ``max_depth`` is the number of link-following hops permitted from the seed:
    the seed is captured at depth 0, its in-scope links at depth 1, and so on.
    ``max_depth == 0`` captures only the seed and follows no links.
    """

    id: int
    seed_url: str
    max_depth: int
    scope: UrlScope
    max_pages: int
    state: CrawlState
    created_at: datetime | str
    updated_at: datetime | str
    respect_robots: bool = True

    def __post_init__(self) -> None:
        if self.max_depth < 0:
            raise InvalidCrawlJob(f"max_depth must be >= 0, got {self.max_depth}")
        if self.max_pages < 1:
            raise InvalidCrawlJob(f"max_pages must be >= 1, got {self.max_pages}")

    @property
    def is_active(self) -> bool:
        """Return whether expansion may still enqueue new captures."""
        return self.state is CrawlState.RUNNING

    def can_expand_from(self, depth: int) -> bool:
        """Decide whether a page captured at ``depth`` may enqueue children.

        A page expands only while the crawl is running and its depth is still
        below the budget; a page at ``max_depth`` is a leaf.
        """
        return self.is_active and depth < self.max_depth
