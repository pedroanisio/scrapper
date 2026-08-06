"""Process entrypoint for cron-driven refetch scheduling.

The loop mirrors ``src.workers.outbox_worker``: sweep, wait, repeat, and always
close the database on the way out. Sweeps are wrapped so a transient fault
(database blip, capture service restart) is logged and retried on the next tick
instead of terminating the process.

Sweep cadence vs. cron granularity: cron resolves to the minute, so a poll
interval at or below 60s never misses a slot. A longer interval simply delays a
due fetch; it never drops it, because due-ness is a persisted timestamp
comparison rather than an in-memory timer.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import Protocol

from src.config import configure_logging, settings
from src.db.factory import DatabaseFactory
from src.db.schedule_repositories import build_schedule_repository, ensure_schedule_schema
from src.services.capture_client import build_capture_gateway
from src.services.crawl_policy import (
    CrawlPolicy,
    DomainConcurrencyLimiter,
    SqliteCrawlLedger,
)
from src.services.scheduler import RefetchScheduler

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 30.0
DEFAULT_BATCH_SIZE = 10


class SweepScheduler(Protocol):  # pragma: no cover - structural typing contract
    """Anything that can run one bounded sweep of due schedules."""

    def run_due(self, *, limit: int = ...) -> int: ...


class Closable(Protocol):  # pragma: no cover - structural typing contract
    def close(self) -> None: ...


async def run_scheduler_worker(
    scheduler: SweepScheduler,
    *,
    database: Closable,
    stop: Awaitable[None] | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> None:
    """Sweep due schedules until stopped, then close the database."""
    if poll_interval <= 0:
        raise ValueError("poll_interval must be greater than zero")

    stop_task = asyncio.ensure_future(stop) if stop is not None else None
    try:
        while True:
            try:
                fired = scheduler.run_due(limit=batch_size)
            except Exception:  # noqa: BLE001 - a bad sweep must not end the worker
                logger.exception("Scheduler sweep failed; retrying next tick")
            else:
                if fired:
                    logger.info("Scheduler fired %s due schedule(s)", fired)

            if stop_task is None:
                await asyncio.sleep(poll_interval)
                continue
            done, _pending = await asyncio.wait({stop_task}, timeout=poll_interval)
            if done:
                break
    finally:
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
        database.close()


async def main() -> None:  # pragma: no cover - process entrypoint
    configure_logging()
    logger.info("Scheduler worker started; polling for due refetch schedules")
    database = DatabaseFactory.from_settings(settings)
    ensure_schedule_schema(database)
    crawl_ledger = SqliteCrawlLedger(settings.crawl_ledger_path)
    scheduler = RefetchScheduler(
        build_schedule_repository(database),
        database=database,  # type: ignore[arg-type]
        gateway=build_capture_gateway(settings),
        crawl_policy=CrawlPolicy(ledger=crawl_ledger, default_delay=settings.crawl_delay_seconds),
        limiter=DomainConcurrencyLimiter(
            max_per_domain=settings.max_concurrent_per_domain,
            ledger=crawl_ledger,
            lease_ttl=settings.crawl_slot_lease_seconds,
        ),
    )
    await run_scheduler_worker(scheduler, database=database)


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    asyncio.run(main())
