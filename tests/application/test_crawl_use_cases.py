"""Tests for start_crawl and expand_crawl over a real SQLite pipeline."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.application.crawl import CrawlExpansion, expand_crawl, start_crawl
from src.db.crawl_repositories import build_crawl_repository, ensure_crawl_schema
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState
from src.domain.crawl_job import CrawlState
from src.domain.scoping import ScopeKind, UrlScope
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.link_extractor import normalize_url

SCOPE = UrlScope(ScopeKind.DOMAIN, "example.com")


@pytest.fixture
def db(new_database: Callable[[], PostgresDB], tmp_path: Path) -> Iterator[PostgresDB]:
    database = new_database()
    ensure_crawl_schema(database)
    yield database
    database.close()


def _repo(db: PostgresDB):  # type: ignore[no-untyped-def]
    return build_crawl_repository(db)


def _capture_page(db: PostgresDB, crawl_id: int, url: str, html: str, depth: int) -> int:
    """Drive a URL to CAPTURED with stored HTML and admit it to the frontier."""
    capture, _ = db.enqueue_capture(url)
    db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = db.complete_capture(
        capture.id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url=url,
            final_url=url,
            title="page",
            content=html,
        ),
    )
    assert stored is not None
    frontier_id = _repo(db).reserve_url(crawl_id, normalize_url(url) or url, depth, None)
    assert frontier_id is not None
    _repo(db).attach_capture(frontier_id, capture.id)
    return stored.content_id


# -- start_crawl -------------------------------------------------------------


class _FakeRobots:
    """A robots gate that blocks any URL whose path starts with a prefix."""

    def __init__(self, blocked_prefix: str) -> None:
        self.blocked_prefix = blocked_prefix

    def can_fetch(self, url: str) -> bool:
        from urllib.parse import urlsplit

        return not urlsplit(url).path.startswith(self.blocked_prefix)


def test_start_crawl_persists_respect_robots(db: PostgresDB) -> None:
    crawl, _ = start_crawl(
        seed_url="https://example.com/",
        max_depth=1,
        scope=SCOPE,
        max_pages=10,
        database=db,
        crawl_repo=_repo(db),
        respect_robots=False,
    )
    loaded = _repo(db).get(crawl.id)
    assert loaded is not None and loaded.respect_robots is False


def test_robots_disallowed_links_are_skipped(db: PostgresDB) -> None:
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=50)
    html = '<a href="/public/a">a</a><a href="/private/b">b</a>'
    content_id = _capture_page(db, crawl.id, "https://example.com/", html, depth=0)

    result = expand_crawl(
        content_id, database=db, crawl_repo=_repo(db), robots=_FakeRobots("/private")
    )

    assert result.children_enqueued == 1
    assert result.robots_blocked == 1
    urls = {r.url for r in _repo(db).list_captures(crawl.id, 1, 50) if r.depth == 1}
    assert urls == {"https://example.com/public/a"}


def test_robots_ignored_when_crawl_opts_out(db: PostgresDB) -> None:
    crawl = _repo(db).add(
        seed_url="https://example.com/",
        max_depth=2,
        scope=SCOPE,
        max_pages=50,
        respect_robots=False,
    )
    html = '<a href="/public/a">a</a><a href="/private/b">b</a>'
    content_id = _capture_page(db, crawl.id, "https://example.com/", html, depth=0)

    result = expand_crawl(
        content_id, database=db, crawl_repo=_repo(db), robots=_FakeRobots("/private")
    )

    assert result.children_enqueued == 2
    assert result.robots_blocked == 0


def test_start_crawl_enqueues_seed_at_depth_zero(db: PostgresDB) -> None:
    crawl, capture = start_crawl(
        seed_url="https://example.com/",
        max_depth=2,
        scope=SCOPE,
        max_pages=50,
        database=db,
        crawl_repo=_repo(db),
    )
    assert crawl.state is CrawlState.RUNNING
    assert capture.state is CaptureState.QUEUED
    frontier = _repo(db).get_frontier_for_capture(capture.id)
    assert frontier is not None and frontier.depth == 0
    assert _repo(db).count_urls(crawl.id) == 1


# -- expand_crawl ------------------------------------------------------------


def test_expand_enqueues_in_scope_children_and_filters_others(db: PostgresDB) -> None:
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=50)
    html = (
        '<a href="/a">a</a>'
        '<a href="https://example.com/b">b</a>'
        '<a href="https://other.com/x">off-scope</a>'
    )
    content_id = _capture_page(db, crawl.id, "https://example.com/", html, depth=0)

    result = expand_crawl(content_id, database=db, crawl_repo=_repo(db))

    assert result == CrawlExpansion(
        crawl_id=crawl.id,
        children_enqueued=2,
        truncated=False,
        links_discovered=3,
        expanded=True,
    )
    assert result.is_dead_end is False
    rows = _repo(db).list_captures(crawl.id, page=1, per_page=50)
    child_urls = {r.url for r in rows if r.depth == 1}
    assert child_urls == {"https://example.com/a", "https://example.com/b"}
    for row in rows:
        if row.depth == 1:
            assert row.capture_state == "queued"


def test_children_are_recorded_at_next_depth(db: PostgresDB) -> None:
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=3, scope=SCOPE, max_pages=50)
    content_id = _capture_page(db, crawl.id, "https://example.com/", '<a href="/x">x</a>', depth=1)
    expand_crawl(content_id, database=db, crawl_repo=_repo(db))
    rows = _repo(db).list_captures(crawl.id, page=1, per_page=50)
    child = next(r for r in rows if r.url == "https://example.com/x")
    assert child.depth == 2


def test_leaf_at_max_depth_does_not_expand(db: PostgresDB) -> None:
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=50)
    content_id = _capture_page(db, crawl.id, "https://example.com/p", '<a href="/y">y</a>', depth=1)
    result = expand_crawl(content_id, database=db, crawl_repo=_repo(db))
    assert result.children_enqueued == 0
    assert _repo(db).count_urls(crawl.id) == 1  # only the leaf itself


def test_cancelled_crawl_does_not_expand(db: PostgresDB) -> None:
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=50)
    content_id = _capture_page(db, crawl.id, "https://example.com/", '<a href="/a">a</a>', depth=0)
    _repo(db).set_state(crawl.id, CrawlState.CANCELLED)
    result = expand_crawl(content_id, database=db, crawl_repo=_repo(db))
    assert result.children_enqueued == 0


def test_duplicate_links_are_enqueued_once(db: PostgresDB) -> None:
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=50)
    # Pre-admit /a so expansion should skip it and only add /b.
    _repo(db).reserve_url(crawl.id, "https://example.com/a", 1, None)
    html = '<a href="/a">a</a><a href="/b">b</a><a href="/b">b again</a>'
    content_id = _capture_page(db, crawl.id, "https://example.com/", html, depth=0)
    result = expand_crawl(content_id, database=db, crawl_repo=_repo(db))
    assert result.children_enqueued == 1  # only /b, and only once


def test_page_cap_truncates_and_reports(db: PostgresDB) -> None:
    # max_pages=2: seed page fills one slot, so only one child fits.
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=2)
    html = '<a href="/a">a</a><a href="/b">b</a><a href="/c">c</a>'
    content_id = _capture_page(db, crawl.id, "https://example.com/", html, depth=0)
    result = expand_crawl(content_id, database=db, crawl_repo=_repo(db))
    assert result.truncated is True
    assert result.children_enqueued == 1
    assert _repo(db).count_urls(crawl.id) == 2


def test_non_crawl_capture_is_ignored(db: PostgresDB) -> None:
    # A plain capture never admitted to any crawl.
    capture, _ = db.enqueue_capture("https://example.com/solo")
    db.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = db.complete_capture(
        capture.id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://example.com/solo",
            final_url="https://example.com/solo",
            content="<a href='/x'>x</a>",
        ),
    )
    assert stored is not None
    result = expand_crawl(stored.content_id, database=db, crawl_repo=_repo(db))
    assert result == CrawlExpansion.none()


# -- defensive branches (mocked) --------------------------------------------


def test_missing_capture_returns_none() -> None:
    database = MagicMock()
    database.get_capture_for_scrap.return_value = None
    assert expand_crawl(1, database=database, crawl_repo=MagicMock()) == CrawlExpansion.none()


def test_missing_html_stops_expansion() -> None:
    from src.db.crawl_repositories import CrawlFrontier
    from src.domain.crawl_job import CrawlJob

    database = MagicMock()
    database.get_capture_for_scrap.return_value = MagicMock(id=1)
    database.get_html_content.return_value = None
    crawl_repo = MagicMock()
    crawl_repo.get_frontier_for_capture.return_value = CrawlFrontier(crawl_id=9, depth=0)
    crawl_repo.get.return_value = CrawlJob(
        id=9,
        seed_url="https://example.com/",
        max_depth=2,
        scope=SCOPE,
        max_pages=10,
        state=CrawlState.RUNNING,
        created_at="t",
        updated_at="t",
    )
    result = expand_crawl(5, database=database, crawl_repo=crawl_repo)
    assert result == CrawlExpansion(crawl_id=9, children_enqueued=0, truncated=False)
    database.enqueue_capture.assert_not_called()


def test_expansion_reports_a_page_that_contained_no_links_at_all(db: PostgresDB) -> None:
    """A dead-end page is the most diagnostic event in a crawl.

    A bot interstitial stored as a successful capture yields zero links, which
    strands the crawl at its seed. Reporting only children_enqueued=0 makes that
    indistinguishable from a page whose links were all out of scope.
    """
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=50)
    content_id = _capture_page(
        db, crawl.id, "https://example.com/", "<html><body>no anchors here</body></html>", 0
    )

    expansion = expand_crawl(content_id, database=db, crawl_repo=_repo(db))

    assert expansion.children_enqueued == 0
    assert expansion.links_discovered == 0
    assert expansion.is_dead_end is True


def test_expansion_distinguishes_out_of_scope_links_from_no_links(db: PostgresDB) -> None:
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=50)
    html = '<a href="https://elsewhere.test/a">a</a><a href="https://elsewhere.test/b">b</a>'
    content_id = _capture_page(db, crawl.id, "https://example.com/", html, 0)

    expansion = expand_crawl(content_id, database=db, crawl_repo=_repo(db))

    assert expansion.children_enqueued == 0
    assert expansion.links_discovered == 2
    # Links existed; scope rejected them. That is not a dead end.
    assert expansion.is_dead_end is False


# -- terminal completion -----------------------------------------------------
#
# CrawlState.COMPLETED existed in the domain and in the transition table from
# the start, but nothing ever assigned it: every crawl sat at RUNNING forever,
# and the admin compensated with a red "stalled" banner that misreported a
# finished crawl as broken. Completion is decided here, in the expansion path,
# because expansion is the only place that knows the frontier stopped growing.


def _drive_to_ready(db: PostgresDB, content_id: int) -> None:
    """Take a stored capture through extraction so it reaches READY."""
    db.begin_extraction(content_id)
    db.complete_extraction(content_id, "text")


def test_crawl_completes_when_the_depth_budget_is_exhausted(db: PostgresDB) -> None:
    """The java.com case: every URL reached READY at max_depth, so the crawl is
    done — not stalled. Links existed; the budget refused them."""
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=50)
    seed_content = _capture_page(
        db, crawl.id, "https://example.com/", '<a href="/a">a</a>', depth=0
    )
    _drive_to_ready(db, seed_content)
    expand_crawl(seed_content, database=db, crawl_repo=_repo(db))

    # Expansion already admitted /a and enqueued its capture, so drive that
    # existing capture through rendering rather than re-reserving the URL.
    child = next(
        r for r in _repo(db).list_captures(crawl.id, 1, 50) if r.url == "https://example.com/a"
    )
    assert child.capture_id is not None
    db.transition_capture(child.capture_id, CaptureState.NAVIGATING)
    stored = db.complete_capture(
        child.capture_id,
        CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://example.com/a",
            final_url="https://example.com/a",
            title="leaf",
            # The depth-1 child is a leaf: it has links, but the budget forbids them.
            content='<a href="/deeper">deeper</a>',
        ),
    )
    assert stored is not None
    _drive_to_ready(db, stored.content_id)
    expand_crawl(stored.content_id, database=db, crawl_repo=_repo(db))

    assert _repo(db).get(crawl.id).state is CrawlState.COMPLETED


def test_crawl_stays_running_while_a_sibling_capture_is_in_flight(db: PostgresDB) -> None:
    """Completion is only correct once nothing is outstanding."""
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=50)
    content_id = _capture_page(
        db, crawl.id, "https://example.com/", '<a href="/a">a</a><a href="/b">b</a>', depth=0
    )
    _drive_to_ready(db, content_id)

    expand_crawl(content_id, database=db, crawl_repo=_repo(db))

    # /a and /b are admitted and queued; the crawl is not finished.
    assert _repo(db).get(crawl.id).state is CrawlState.RUNNING


def test_crawl_blocked_on_a_challenge_stays_running(db: PostgresDB) -> None:
    """AWAITING_HUMAN is resumable (it may still transition to CAPTURED), so a
    crawl parked on an anti-bot challenge must not be reported complete."""
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=50)
    content_id = _capture_page(db, crawl.id, "https://example.com/", "<p>no links</p>", depth=0)
    _drive_to_ready(db, content_id)

    blocked, _ = db.enqueue_capture("https://example.com/blocked")
    db.transition_capture(blocked.id, CaptureState.NAVIGATING)
    db.transition_capture(blocked.id, CaptureState.AWAITING_HUMAN)
    frontier_id = _repo(db).reserve_url(crawl.id, "https://example.com/blocked", 1, None)
    assert frontier_id is not None
    _repo(db).attach_capture(frontier_id, blocked.id)

    expand_crawl(content_id, database=db, crawl_repo=_repo(db))

    assert _repo(db).get(crawl.id).state is CrawlState.RUNNING


def test_completion_does_not_override_a_cancelled_crawl(db: PostgresDB) -> None:
    """CANCELLED is terminal; completion must not resurrect or re-transition it."""
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=50)
    content_id = _capture_page(db, crawl.id, "https://example.com/", "<p>no links</p>", depth=0)
    _drive_to_ready(db, content_id)
    _repo(db).set_state(crawl.id, CrawlState.CANCELLED)

    expand_crawl(content_id, database=db, crawl_repo=_repo(db))

    assert _repo(db).get(crawl.id).state is CrawlState.CANCELLED


def test_crawl_completes_when_the_page_cap_is_hit_and_all_captures_settle(
    db: PostgresDB,
) -> None:
    """A truncated crawl is still finished once its admitted URLs all settle."""
    crawl = _repo(db).add(seed_url="https://example.com/", max_depth=3, scope=SCOPE, max_pages=1)
    content_id = _capture_page(
        db, crawl.id, "https://example.com/", '<a href="/a">a</a>', depth=0
    )
    _drive_to_ready(db, content_id)

    result = expand_crawl(content_id, database=db, crawl_repo=_repo(db))

    assert result.truncated is True
    assert _repo(db).get(crawl.id).state is CrawlState.COMPLETED
