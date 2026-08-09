"""Crawl orchestration shared by the REST, MCP, and admin surfaces.

Two use cases, kept out of any transport layer so all three surfaces run the
identical durable workflow:

* :func:`start_crawl` creates the crawl, reserves the seed in the frontier, and
  enqueues the seed as an ordinary capture at depth 0.
* :func:`expand_crawl` runs off the extraction worker once a crawl page's HTML
  is stored: it discovers in-scope links and enqueues the new ones as children
  at the next depth, honoring the depth budget, the page cap, the scope filter,
  and cancellation. It is additive and failure-isolated exactly like structured
  HXL extraction — a crawl error never blocks text extraction or message
  acknowledgement.

Every child is a plain capture through the existing ``enqueue_capture``
boundary, so the per-registrable-domain crawl delay and concurrency lease pace
the whole crawl automatically; no crawl-specific politeness code exists.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol

from src.db.crawl_repositories import CrawlFrontier
from src.db.database import IDatabase
from src.domain.capture_job import CaptureRecord, CaptureState
from src.domain.crawl_job import CrawlJob, CrawlState, InvalidCrawlTransition
from src.domain.scoping import ScopeKind, UrlScope
from src.services.crawl_policy import registrable_domain
from src.services.link_extractor import discover_links, normalize_url

logger = logging.getLogger(__name__)


class CrawlStore(Protocol):  # pragma: no cover - structural typing contract
    """The subset of the crawl repository the use cases depend on."""

    def add(
        self,
        *,
        seed_url: str,
        max_depth: int,
        scope: UrlScope,
        max_pages: int,
        respect_robots: bool = ...,
    ) -> CrawlJob: ...
    def get(self, crawl_id: int) -> CrawlJob | None: ...
    def reserve_url(
        self, crawl_id: int, url: str, depth: int, parent_capture_id: int | None
    ) -> int | None: ...
    def attach_capture(self, frontier_id: int, capture_id: int) -> None: ...
    def count_urls(self, crawl_id: int) -> int: ...
    def get_frontier_for_capture(self, capture_id: int) -> CrawlFrontier | None: ...
    def has_unfinished_work(self, crawl_id: int) -> bool: ...
    def set_state(self, crawl_id: int, state: CrawlState) -> CrawlJob | None: ...


class CrawlSweepStore(Protocol):  # pragma: no cover - structural typing contract
    """The subset of the crawl repository the periodic settle sweep depends on."""

    def list_all(self) -> list[CrawlJob]: ...
    def has_unfinished_work(self, crawl_id: int) -> bool: ...
    def state_counts(self, crawl_id: int) -> dict[str, int]: ...
    def set_state(self, crawl_id: int, state: CrawlState) -> CrawlJob | None: ...


class RobotsGate(Protocol):  # pragma: no cover - structural typing contract
    """Decides whether a discovered URL may be fetched per the site's robots.txt."""

    def can_fetch(self, url: str) -> bool: ...


@dataclass(frozen=True)
class CrawlExpansion:
    """Outcome of expanding one rendered crawl page."""

    crawl_id: int | None
    children_enqueued: int
    truncated: bool
    robots_blocked: int = 0
    links_discovered: int = 0
    expanded: bool = False

    @classmethod
    def none(cls) -> CrawlExpansion:
        """A page that is not part of any expandable crawl."""
        return cls(crawl_id=None, children_enqueued=0, truncated=False)

    @property
    def is_dead_end(self) -> bool:
        """The page was expanded and contained no hyperlinks whatsoever.

        Distinct from enqueuing nothing: a page whose links were all out of
        scope or robots-blocked made a real decision, whereas a page with zero
        links is usually evidence the stored body is not the document we wanted
        (a bot interstitial, an error page, or a client-rendered shell).
        """
        return self.expanded and self.links_discovered == 0


def resolve_crawl_request(
    *,
    seed_url: str,
    max_depth: int,
    scope_kind: str | None,
    scope_value: str | None,
    max_pages: int | None,
    max_depth_limit: int,
    default_max_pages: int,
    max_pages_limit: int,
) -> tuple[UrlScope, int]:
    """Validate depth/page ceilings and resolve scope for a crawl request.

    Shared by the REST and MCP surfaces so both reject and default identically.
    Raises ``ValueError`` on any invalid input; scope defaults to the seed's
    registrable domain (a same-site crawl) when none is supplied.
    """
    if max_depth > max_depth_limit:
        raise ValueError(f"max_depth exceeds the configured limit of {max_depth_limit}")
    pages = max_pages if max_pages is not None else default_max_pages
    if pages < 1:
        raise ValueError("max_pages must be >= 1")
    if pages > max_pages_limit:
        raise ValueError(f"max_pages exceeds the configured limit of {max_pages_limit}")

    if scope_kind is not None or scope_value is not None:
        if scope_kind is None or scope_value is None:
            raise ValueError("scope_kind and scope_value must be supplied together")
        try:
            return UrlScope(ScopeKind(scope_kind), scope_value), pages
        except ValueError as exc:
            raise ValueError(f"invalid scope: {exc}") from exc

    domain = registrable_domain(seed_url)
    if not domain:
        raise ValueError("cannot derive a scope from the seed URL")
    return UrlScope(ScopeKind.DOMAIN, domain), pages


def start_crawl(
    *,
    seed_url: str,
    max_depth: int,
    scope: UrlScope,
    max_pages: int,
    database: IDatabase,
    crawl_repo: CrawlStore,
    respect_robots: bool = True,
) -> tuple[CrawlJob, CaptureRecord]:
    """Create a crawl and enqueue its seed as a depth-0 capture."""
    crawl = crawl_repo.add(
        seed_url=seed_url,
        max_depth=max_depth,
        scope=scope,
        max_pages=max_pages,
        respect_robots=respect_robots,
    )
    # The seed is stored normalized so its dedup key matches any later
    # discovery of the same URL; the capture keeps the caller's exact URL.
    seed_key = normalize_url(seed_url) or seed_url
    frontier_id = crawl_repo.reserve_url(crawl.id, seed_key, 0, None)
    capture, _ = database.enqueue_capture(seed_url)
    if frontier_id is not None:
        crawl_repo.attach_capture(frontier_id, capture.id)
    return crawl, capture


def _settle_if_finished(
    crawl_repo: CrawlStore,
    crawl: CrawlJob,
    has_pending_discovery: Callable[[int], bool] | None = None,
) -> None:
    """Transition a running crawl to COMPLETED once nothing is outstanding.

    This is the fast path: expansion is where the frontier is observed to stop
    growing, so a crawl that ends on a successful extraction settles here
    immediately. It is not the only path. Expansion runs only when a capture
    reaches text extraction, so a crawl whose last outstanding capture *failed*
    never gets here at all — see :func:`settle_stalled_crawls` for the sweep
    that closes those, and the terminal state it picks.

    Best-effort and idempotent: a concurrent cancel or a sibling worker that
    settles the same crawl first makes the transition invalid, and losing that
    race is not an error worth failing extraction over.
    """
    if (
        not crawl.is_active
        or (has_pending_discovery is not None and has_pending_discovery(crawl.id))
        or crawl_repo.has_unfinished_work(crawl.id)
    ):
        return
    # Already terminal — another worker or an operator got there first.
    with suppress(InvalidCrawlTransition):
        crawl_repo.set_state(crawl.id, CrawlState.COMPLETED)


def terminal_state_for(state_counts: dict[str, int]) -> CrawlState:
    """Choose the terminal state for a crawl whose frontier can no longer move.

    A crawl that captured at least one page did its job, however partially, and
    is COMPLETED. A crawl where every admitted URL failed produced nothing:
    reporting that as COMPLETED would tell the operator a crawl succeeded when
    no page was ever stored, which is precisely how crawl #18 (openai.com) — a
    single FAILED seed — would otherwise be closed.

    ``unlinked`` rows (reserved in the frontier but never attached to a
    capture) are not evidence of success and do not count as READY.
    """
    if state_counts.get(CaptureState.READY.value):
        return CrawlState.COMPLETED
    return CrawlState.FAILED


def settle_stalled_crawls(crawl_repo: CrawlSweepStore) -> int:
    """Close every running crawl whose frontier can no longer progress.

    The completion decision in :func:`_settle_if_finished` is reachable only
    from extraction, so a crawl that ends on a failure is never evaluated and
    sits at RUNNING indefinitely — crawl #18 held a green "running" badge for
    four hours behind a single failed seed. This sweep is the missing periodic
    observer: it applies the same "nothing outstanding" test to every running
    crawl, regardless of whether any extraction happened to occur.

    A crawl with no admitted URLs at all is left alone: an empty frontier means
    the seed enqueue is still in flight, and settling it would kill a crawl
    moments after it started.

    Returns the number of crawls settled. Per-crawl failures are logged and
    skipped so one unreadable row cannot strand every crawl behind it.
    """
    settled = 0
    for crawl in crawl_repo.list_all():
        if not crawl.is_active:
            continue
        try:
            if crawl_repo.has_unfinished_work(crawl.id):
                continue
            counts = crawl_repo.state_counts(crawl.id)
            if not counts:
                continue  # seed enqueue still in flight
            target = terminal_state_for(counts)
            with suppress(InvalidCrawlTransition):
                crawl_repo.set_state(crawl.id, target)
                settled += 1
                logger.info(
                    "Settled stalled crawl %s as %s (counts=%s)", crawl.id, target.value, counts
                )
        except Exception:  # noqa: BLE001 - one bad crawl must not strand the rest
            logger.exception("Failed to settle crawl %s", crawl.id)
    return settled


def expand_crawl(
    content_id: int,
    *,
    database: IDatabase,
    crawl_repo: CrawlStore,
    robots: RobotsGate | None = None,
    has_pending_discovery: Callable[[int], bool] | None = None,
) -> CrawlExpansion:
    """Discover in-scope links in a rendered crawl page and enqueue children.

    Returns immediately for any page that is not part of a live crawl or that
    sits at the depth budget. In-scope links disallowed by the site's
    robots.txt are skipped (counted as ``robots_blocked``) when the crawl opts
    into robots compliance. The page cap is re-checked before each child so a
    burst of links cannot overshoot it, and a hit cap is reported as
    ``truncated`` rather than silently dropping the remaining links.
    """
    capture = database.get_capture_for_scrap(content_id)
    if capture is None:
        return CrawlExpansion.none()
    frontier = crawl_repo.get_frontier_for_capture(capture.id)
    if frontier is None:
        return CrawlExpansion.none()
    crawl = crawl_repo.get(frontier.crawl_id)
    if crawl is None or not crawl.can_expand_from(frontier.depth):
        # A leaf at the depth budget, or a crawl already terminal. The leaf is
        # exactly the java.com case: its links are real but the budget refuses
        # them, and settling here is what stops that reading as "stalled".
        if crawl is not None:
            _settle_if_finished(crawl_repo, crawl, has_pending_discovery)
        return CrawlExpansion(crawl_id=frontier.crawl_id, children_enqueued=0, truncated=False)

    html = database.get_html_content(content_id)
    if html is None:
        _settle_if_finished(crawl_repo, crawl, has_pending_discovery)
        return CrawlExpansion(crawl_id=crawl.id, children_enqueued=0, truncated=False)

    gate = robots if crawl.respect_robots else None
    base_url = capture.final_url or capture.requested_url
    child_depth = frontier.depth + 1
    enqueued = 0
    robots_blocked = 0
    truncated = False
    links = discover_links(html, base_url)
    for link in links:
        if not crawl.scope.matches(link):
            continue
        if gate is not None and not gate.can_fetch(link):
            robots_blocked += 1
            continue
        if crawl_repo.count_urls(crawl.id) >= crawl.max_pages:
            truncated = True
            break
        frontier_id = crawl_repo.reserve_url(crawl.id, link, child_depth, capture.id)
        if frontier_id is None:
            continue  # already admitted to this crawl
        child, _ = database.enqueue_capture(link)
        crawl_repo.attach_capture(frontier_id, child.id)
        enqueued += 1
    # Children just enqueued are themselves unfinished work, so a crawl that
    # grew stays RUNNING; one that admitted nothing new may now be complete.
    _settle_if_finished(crawl_repo, crawl, has_pending_discovery)
    return CrawlExpansion(
        crawl_id=crawl.id,
        children_enqueued=enqueued,
        truncated=truncated,
        robots_blocked=robots_blocked,
        links_discovered=len(links),
        expanded=True,
    )
