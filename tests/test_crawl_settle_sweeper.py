"""The crawl settle sweeper: closing crawls no extraction event will ever close.

``expand_crawl`` decides completion, and it only ever runs when a capture
finishes text extraction. That makes completion unreachable for exactly the
crawls that need it most: a crawl whose seed capture failed never reaches
extraction, so nothing evaluates its frontier and the row sits at RUNNING
forever. Crawl #18 (openai.com) sat that way for four hours with a single
FAILED capture and a green "running" badge.

These tests define the sweeper that closes the gap, and the terminal-state
rule that distinguishes a crawl which finished from one which never started.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from src.application.crawl import settle_stalled_crawls
from src.domain.capture_job import CaptureState
from src.domain.crawl_job import CrawlJob, CrawlState, InvalidCrawlTransition
from src.domain.scoping import ScopeKind, UrlScope


def _crawl(crawl_id: int = 1, state: CrawlState = CrawlState.RUNNING) -> CrawlJob:
    now = datetime.now(UTC)
    return CrawlJob(
        id=crawl_id,
        seed_url="https://example.com/",
        max_depth=3,
        scope=UrlScope(kind=ScopeKind.DOMAIN, value="example.com"),
        max_pages=1000,
        state=state,
        created_at=now,
        updated_at=now,
    )


class FakeCrawlStore:
    """In-memory stand-in exposing only what the sweeper depends on."""

    def __init__(
        self,
        crawls: list[CrawlJob],
        *,
        unfinished: dict[int, bool] | None = None,
        counts: dict[int, dict[str, int]] | None = None,
    ) -> None:
        self._crawls = {c.id: c for c in crawls}
        self._unfinished = unfinished or {}
        self._counts = counts or {}
        self.transitions: list[tuple[int, CrawlState]] = []

    def list_all(self) -> list[CrawlJob]:
        return list(self._crawls.values())

    def get(self, crawl_id: int) -> CrawlJob | None:
        return self._crawls.get(crawl_id)

    def has_unfinished_work(self, crawl_id: int) -> bool:
        return self._unfinished.get(crawl_id, False)

    def state_counts(self, crawl_id: int) -> dict[str, int]:
        return self._counts.get(crawl_id, {})

    def set_state(self, crawl_id: int, state: CrawlState) -> CrawlJob | None:
        current = self._crawls[crawl_id]
        if current.state is not CrawlState.RUNNING:
            raise InvalidCrawlTransition(f"{current.state} -> {state}")
        self.transitions.append((crawl_id, state))
        self._crawls[crawl_id] = replace(current, state=state)
        return self._crawls[crawl_id]


# --- The original failure: crawl #18, a seed that never rendered -------------


def test_crawl_whose_only_capture_failed_settles_as_failed() -> None:
    """The openai.com case: seed FAILED, nothing else admitted, RUNNING forever.

    COMPLETED would be a lie — no page was ever captured. The crawl produced
    nothing, so its terminal state is FAILED.
    """
    store = FakeCrawlStore(
        [_crawl(18)],
        unfinished={18: False},
        counts={18: {CaptureState.FAILED.value: 1}},
    )

    settled = settle_stalled_crawls(store)

    assert store.transitions == [(18, CrawlState.FAILED)]
    assert settled == 1


def test_crawl_with_at_least_one_ready_capture_settles_as_completed() -> None:
    """Partial failure is still success: some pages were captured."""
    store = FakeCrawlStore(
        [_crawl(17)],
        unfinished={17: False},
        counts={17: {CaptureState.READY.value: 867, CaptureState.FAILED.value: 8}},
    )

    settle_stalled_crawls(store)

    assert store.transitions == [(17, CrawlState.COMPLETED)]


# --- The invariant the sweeper must not break --------------------------------


def test_crawl_with_unfinished_work_is_left_running() -> None:
    """A live frontier is not the sweeper's business."""
    store = FakeCrawlStore(
        [_crawl(20)],
        unfinished={20: True},
        counts={20: {CaptureState.QUEUED.value: 1770, CaptureState.READY.value: 226}},
    )

    assert settle_stalled_crawls(store) == 0
    assert store.transitions == []


def test_crawl_parked_on_a_human_challenge_is_left_running() -> None:
    """AWAITING_HUMAN is resolvable work, not a dead end.

    ``has_unfinished_work`` already counts it as outstanding; the sweeper must
    respect that rather than reaping crawls an operator can still rescue.
    """
    store = FakeCrawlStore(
        [_crawl(16)],
        unfinished={16: True},
        counts={16: {CaptureState.READY.value: 991, CaptureState.AWAITING_HUMAN.value: 4}},
    )

    assert settle_stalled_crawls(store) == 0
    assert store.transitions == []


@pytest.mark.parametrize("state", [CrawlState.COMPLETED, CrawlState.CANCELLED, CrawlState.FAILED])
def test_terminal_crawls_are_never_revisited(state: CrawlState) -> None:
    store = FakeCrawlStore([_crawl(5, state=state)], unfinished={5: False})

    assert settle_stalled_crawls(store) == 0
    assert store.transitions == []


def test_crawl_with_no_admitted_urls_is_left_alone() -> None:
    """An empty frontier means the seed enqueue is still in flight.

    Settling here would kill a crawl one millisecond after it started.
    """
    store = FakeCrawlStore([_crawl(21)], unfinished={21: False}, counts={21: {}})

    assert settle_stalled_crawls(store) == 0
    assert store.transitions == []


def test_unlinked_frontier_rows_do_not_count_as_success() -> None:
    """A reserved-but-never-enqueued row is not a captured page."""
    store = FakeCrawlStore(
        [_crawl(22)],
        unfinished={22: False},
        counts={22: {"unlinked": 3, CaptureState.FAILED.value: 1}},
    )

    settle_stalled_crawls(store)

    assert store.transitions == [(22, CrawlState.FAILED)]


# --- Concurrency and failure isolation ---------------------------------------


def test_losing_the_transition_race_is_not_an_error() -> None:
    """A worker or operator settling first must not fail the sweep."""
    store = FakeCrawlStore(
        [_crawl(9)], unfinished={9: False}, counts={9: {CaptureState.READY.value: 2}}
    )
    store.set_state(9, CrawlState.CANCELLED)  # operator got there first

    assert settle_stalled_crawls(store) == 0


def test_one_failing_crawl_does_not_abort_the_whole_sweep() -> None:
    """Per-crawl isolation: a bad row must not strand every later crawl."""
    store = FakeCrawlStore(
        [_crawl(1), _crawl(2)],
        unfinished={1: False, 2: False},
        counts={1: {CaptureState.READY.value: 1}, 2: {CaptureState.READY.value: 1}},
    )
    original = store.has_unfinished_work

    def explode(crawl_id: int) -> bool:
        if crawl_id == 1:
            raise RuntimeError("boom")
        return original(crawl_id)

    store.has_unfinished_work = explode  # type: ignore[method-assign]

    assert settle_stalled_crawls(store) == 1
    assert store.transitions == [(2, CrawlState.COMPLETED)]


def test_sweep_reports_zero_on_an_empty_registry() -> None:
    assert settle_stalled_crawls(FakeCrawlStore([])) == 0


# --- Worker integration -------------------------------------------------------


def _run_worker_once(settle: MagicMock) -> MagicMock:
    """Drive the scheduler worker through at least one tick, then stop it."""
    import asyncio

    from src.workers.scheduler_worker import run_scheduler_worker

    scheduler = MagicMock()
    scheduler.run_due.return_value = 0
    database = MagicMock()

    async def drive() -> None:
        stop: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        async def stopper() -> None:
            await asyncio.sleep(0.05)
            if not stop.done():
                stop.set_result(None)

        task = asyncio.ensure_future(stopper())
        try:
            await run_scheduler_worker(
                scheduler,
                database=database,
                stop=stop,
                poll_interval=0.01,
                settle_crawls=settle,
            )
        finally:
            task.cancel()

    asyncio.run(drive())
    return database


def test_scheduler_worker_sweeps_crawls_each_tick() -> None:
    """The sweeper needs a periodic host; the scheduler worker is it."""
    settle = MagicMock(return_value=1)

    _run_worker_once(settle)

    assert settle.call_count >= 1


def test_a_failing_crawl_sweep_does_not_kill_the_worker() -> None:
    """A sweep fault is logged and retried next tick, never fatal."""
    database = _run_worker_once(MagicMock(side_effect=RuntimeError("boom")))

    database.close.assert_called_once()


def test_settle_is_a_noop_without_the_crawl_schema() -> None:
    """A deployment that never crawled has no crawl tables to sweep."""
    from unittest.mock import patch

    from src.workers.scheduler_worker import settle_crawls_for

    with patch("src.workers.scheduler_worker.crawl_schema_exists", return_value=False):
        assert settle_crawls_for(MagicMock()) == 0


def test_settle_sweeps_when_the_crawl_schema_exists() -> None:
    from unittest.mock import patch

    from src.workers.scheduler_worker import settle_crawls_for

    with (
        patch("src.workers.scheduler_worker.crawl_schema_exists", return_value=True),
        patch("src.workers.scheduler_worker.build_crawl_repository") as build,
        patch("src.workers.scheduler_worker.settle_stalled_crawls", return_value=3) as sweep,
    ):
        assert settle_crawls_for(MagicMock()) == 3
    sweep.assert_called_once_with(build.return_value)


# --- End-to-end against the real repository -----------------------------------


def test_a_failed_seed_crawl_settles_as_failed_end_to_end(new_database) -> None:
    """The full crawl #18 reproduction: real schema, real repository, real sweep.

    The unit tests above pin the decision logic against a fake store; this one
    proves the production query path agrees — that ``has_unfinished_work`` and
    ``state_counts`` really do report a lone failed seed as settle-able.
    """
    from src.db.crawl_repositories import (
        PostgresCrawlRepository,
        ensure_crawl_schema,
    )
    from src.workers.scheduler_worker import settle_crawls_for

    database = new_database()
    try:
        ensure_crawl_schema(database)
        repo = PostgresCrawlRepository(database.connection)
        crawl = repo.add(
            seed_url="https://www.openai.com/",
            max_depth=3,
            scope=UrlScope(kind=ScopeKind.DOMAIN, value="openai.com"),
            max_pages=1000,
        )
        capture, _ = database.enqueue_capture("https://www.openai.com/")
        frontier_id = repo.reserve_url(crawl.id, "https://www.openai.com/", 0, None)
        repo.attach_capture(frontier_id, capture.id)
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        database.transition_capture(capture.id, CaptureState.FAILED)

        assert settle_crawls_for(database) == 1
        assert repo.get(crawl.id).state is CrawlState.FAILED
    finally:
        database.close()


def test_a_partly_successful_crawl_settles_as_completed_end_to_end(new_database) -> None:
    from src.db.crawl_repositories import (
        PostgresCrawlRepository,
        ensure_crawl_schema,
    )
    from src.workers.scheduler_worker import settle_crawls_for

    database = new_database()
    try:
        ensure_crawl_schema(database)
        repo = PostgresCrawlRepository(database.connection)
        crawl = repo.add(
            seed_url="https://example.com/",
            max_depth=1,
            scope=UrlScope(kind=ScopeKind.DOMAIN, value="example.com"),
            max_pages=10,
        )
        for index, terminal in enumerate((CaptureState.READY, CaptureState.FAILED)):
            url = f"https://example.com/{index}"
            capture, _ = database.enqueue_capture(url)
            frontier_id = repo.reserve_url(crawl.id, url, 0, None)
            repo.attach_capture(frontier_id, capture.id)
            database.transition_capture(capture.id, CaptureState.NAVIGATING)
            if terminal is CaptureState.READY:
                database.transition_capture(capture.id, CaptureState.CAPTURED)
                database.transition_capture(capture.id, CaptureState.EXTRACTING)
            database.transition_capture(capture.id, terminal)

        assert settle_crawls_for(database) == 1
        assert repo.get(crawl.id).state is CrawlState.COMPLETED
    finally:
        database.close()


def test_a_crawl_parked_on_a_human_survives_the_real_sweep(new_database) -> None:
    """The usp.br / anthropic.com case must not be reaped by the sweep."""
    from src.db.crawl_repositories import (
        PostgresCrawlRepository,
        ensure_crawl_schema,
    )
    from src.workers.scheduler_worker import settle_crawls_for

    database = new_database()
    try:
        ensure_crawl_schema(database)
        repo = PostgresCrawlRepository(database.connection)
        crawl = repo.add(
            seed_url="https://usp.br/",
            max_depth=3,
            scope=UrlScope(kind=ScopeKind.DOMAIN, value="usp.br"),
            max_pages=1000,
        )
        capture, _ = database.enqueue_capture("https://usp.br/a")
        frontier_id = repo.reserve_url(crawl.id, "https://usp.br/a", 0, None)
        repo.attach_capture(frontier_id, capture.id)
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        database.transition_capture(capture.id, CaptureState.AWAITING_HUMAN)

        assert settle_crawls_for(database) == 0
        assert repo.get(crawl.id).state is CrawlState.RUNNING
    finally:
        database.close()
