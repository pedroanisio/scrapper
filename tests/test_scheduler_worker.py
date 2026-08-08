"""Tests for the scheduler worker loop.

Follows the project convention (tests/test_outbox.py, tests/test_worker.py):
plain synchronous tests driving the coroutine with ``asyncio.run``, since
pytest-asyncio is not a dependency and ``--strict-markers`` is enforced.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime

import pytest

from src.services.crawl_policy import PostgresCrawlLedger
from src.workers import scheduler_worker
from src.workers.scheduler_worker import run_scheduler_worker


class FakeScheduler:
    """Counts sweeps and can be told to fail the first N of them."""

    def __init__(self, *, fail_times: int = 0) -> None:
        self.sweeps = 0
        self.fail_times = fail_times
        self.limits: list[int] = []

    def run_due(self, *, now: datetime | None = None, limit: int = 10) -> int:
        self.sweeps += 1
        self.limits.append(limit)
        if self.sweeps <= self.fail_times:
            raise RuntimeError("sweep exploded")
        return 1


class FakeClosable:
    """Stands in for the database adapter's lifecycle."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_scheduler_policy_honors_the_stricter_of_default_and_robots_delay(
    ledger_connection_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scheduled refetches use the same persisted robots delay as queued captures."""
    monkeypatch.setattr(
        scheduler_worker,
        "build_crawl_ledger",
        lambda _settings: PostgresCrawlLedger(ledger_connection_factory),
    )
    monkeypatch.setattr(scheduler_worker.settings, "crawl_delay_seconds", 5.0)
    scheduler_worker.get_crawl_ledger.cache_clear()
    scheduler_worker.get_crawl_policy.cache_clear()
    try:
        scheduler_worker.get_crawl_ledger().set_crawl_delay("slow.org", 30.0)
        scheduler_worker.get_crawl_ledger().set_crawl_delay("fast.org", 1.0)
        policy = scheduler_worker.get_crawl_policy()

        assert policy.delay_for("slow.org") == pytest.approx(30.0)
        assert policy.delay_for("fast.org") == pytest.approx(5.0)
        assert policy.delay_for("unknown.org") == pytest.approx(5.0)
    finally:
        scheduler_worker.get_crawl_ledger.cache_clear()
        scheduler_worker.get_crawl_policy.cache_clear()


def test_runs_sweeps_until_stopped() -> None:
    scheduler = FakeScheduler()
    database = FakeClosable()

    async def drive() -> None:
        stop = asyncio.Event()

        async def stopper() -> None:
            await asyncio.sleep(0.03)
            stop.set()

        task = asyncio.ensure_future(stopper())
        await run_scheduler_worker(
            scheduler,
            database=database,
            stop=stop.wait(),
            poll_interval=0.01,
            batch_size=5,
        )
        await task

    asyncio.run(drive())

    assert scheduler.sweeps >= 1
    assert scheduler.limits[0] == 5
    assert database.closed is True


def test_a_failing_sweep_does_not_kill_the_loop() -> None:
    # A transient database or capture fault must not take the worker down.
    scheduler = FakeScheduler(fail_times=1)
    database = FakeClosable()

    async def drive() -> None:
        stop = asyncio.Event()

        async def stopper() -> None:
            await asyncio.sleep(0.06)
            stop.set()

        task = asyncio.ensure_future(stopper())
        await run_scheduler_worker(
            scheduler,
            database=database,
            stop=stop.wait(),
            poll_interval=0.01,
            batch_size=5,
        )
        await task

    asyncio.run(drive())

    assert scheduler.sweeps >= 2
    assert database.closed is True


def test_closes_the_database_even_when_cancelled() -> None:
    scheduler = FakeScheduler()
    database = FakeClosable()

    async def run_then_cancel() -> None:
        task = asyncio.create_task(
            run_scheduler_worker(scheduler, database=database, poll_interval=0.01, batch_size=5)
        )
        await asyncio.sleep(0.03)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    asyncio.run(run_then_cancel())

    assert database.closed is True


def test_rejects_a_non_positive_poll_interval() -> None:
    with pytest.raises(ValueError, match="poll_interval"):
        asyncio.run(
            run_scheduler_worker(
                FakeScheduler(), database=FakeClosable(), poll_interval=0, batch_size=5
            )
        )
