"""Unit tests for the crawl aggregate: invariants, lifecycle, depth budget."""

from __future__ import annotations

import pytest

from src.domain.crawl_job import (
    CrawlJob,
    CrawlState,
    InvalidCrawlJob,
    InvalidCrawlTransition,
    validate_crawl_transition,
)
from src.domain.scoping import ScopeKind, UrlScope


def _job(
    *, max_depth: int = 2, max_pages: int = 100, state: CrawlState = CrawlState.RUNNING
) -> CrawlJob:
    return CrawlJob(
        id=1,
        seed_url="https://example.com/",
        max_depth=max_depth,
        scope=UrlScope(ScopeKind.DOMAIN, "example.com"),
        max_pages=max_pages,
        state=state,
        created_at="2026-08-06T00:00:00+00:00",
        updated_at="2026-08-06T00:00:00+00:00",
    )


def test_negative_depth_is_rejected() -> None:
    with pytest.raises(InvalidCrawlJob):
        _job(max_depth=-1)


def test_zero_pages_is_rejected() -> None:
    with pytest.raises(InvalidCrawlJob):
        _job(max_pages=0)


def test_depth_zero_is_valid_seed_only_crawl() -> None:
    job = _job(max_depth=0)
    assert job.can_expand_from(0) is False


@pytest.mark.parametrize(
    ("depth", "expected"),
    [(0, True), (1, True), (2, False), (3, False)],
)
def test_depth_budget_gates_expansion(depth: int, expected: bool) -> None:
    assert _job(max_depth=2).can_expand_from(depth) is expected


def test_terminal_crawl_never_expands() -> None:
    job = _job(state=CrawlState.CANCELLED)
    assert job.is_active is False
    assert job.can_expand_from(0) is False


@pytest.mark.parametrize(
    "target",
    [CrawlState.COMPLETED, CrawlState.CANCELLED, CrawlState.FAILED],
)
def test_running_may_reach_each_terminal_state(target: CrawlState) -> None:
    validate_crawl_transition(CrawlState.RUNNING, target)


def test_terminal_state_is_final() -> None:
    with pytest.raises(InvalidCrawlTransition):
        validate_crawl_transition(CrawlState.COMPLETED, CrawlState.RUNNING)


def test_running_cannot_reenter_running() -> None:
    with pytest.raises(InvalidCrawlTransition):
        validate_crawl_transition(CrawlState.RUNNING, CrawlState.RUNNING)
