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
from collections.abc import Awaitable, Callable
from functools import lru_cache
from typing import Any, Protocol

from src.application.crawl import settle_stalled_crawls
from src.config import configure_logging, settings
from src.db.crawl_repositories import build_crawl_repository, crawl_schema_exists
from src.db.factory import DatabaseFactory
from src.db.schedule_repositories import build_schedule_repository, ensure_schedule_schema
from src.services.capture_client import build_capture_gateway
from src.services.crawl_policy import (
    CrawlPolicy,
    DomainConcurrencyLimiter,
    PostgresCrawlLedger,
    build_crawl_ledger,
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


@lru_cache(maxsize=1)
def get_crawl_ledger() -> PostgresCrawlLedger:
    """Open the process-local handle to the deployment-shared policy ledger."""
    return build_crawl_ledger(settings)


@lru_cache(maxsize=1)
def get_crawl_policy() -> CrawlPolicy:
    """Build scheduled-fetch pacing with the persisted robots delay override."""
    ledger = get_crawl_ledger()

    def robots_delay(domain: str) -> float | None:
        recorded = ledger.get_crawl_delay(domain)
        return None if recorded is None else max(settings.crawl_delay_seconds, recorded)

    return CrawlPolicy(
        ledger=ledger,
        default_delay=settings.crawl_delay_seconds,
        delay_for_domain=robots_delay,
    )


@lru_cache(maxsize=1)
def get_domain_limiter() -> DomainConcurrencyLimiter:
    """Build the shared per-domain in-flight capture limiter."""
    return DomainConcurrencyLimiter(
        max_per_domain=settings.max_concurrent_per_domain,
        ledger=get_crawl_ledger(),
        lease_ttl=settings.crawl_slot_lease_seconds,
    )


async def run_scheduler_worker(
    scheduler: SweepScheduler,
    *,
    database: Closable,
    stop: Awaitable[None] | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    batch_size: int = DEFAULT_BATCH_SIZE,
    settle_crawls: Callable[[], int] | None = None,
) -> None:
    """Sweep due schedules and settle stalled crawls until stopped.

    The crawl settle sweep rides this loop rather than owning a process: both
    are periodic, idempotent, database-only sweeps, and a crawl that can no
    longer progress is not urgent enough to justify a second worker.
    """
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

            if settle_crawls is not None:
                try:
                    closed = settle_crawls()
                except Exception:  # noqa: BLE001 - isolated from the schedule sweep
                    logger.exception("Crawl settle sweep failed; retrying next tick")
                else:
                    if closed:
                        logger.info("Settled %s stalled crawl(s)", closed)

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


def settle_crawls_for(database: Any) -> int:
    """Settle every crawl whose frontier can no longer progress.

    Guards on the crawl schema: a deployment that never started a crawl has no
    crawl tables, and the sweep must stay a no-op there rather than raising on
    every scheduler tick.
    """
    if not crawl_schema_exists(database):
        return 0
    return settle_stalled_crawls(build_crawl_repository(database))


async def main() -> None:  # pragma: no cover - process entrypoint
    configure_logging()
    logger.info("Scheduler worker started; polling for due refetch schedules")
    database = DatabaseFactory.from_settings(settings)
    ensure_schedule_schema(database)
    scheduler = RefetchScheduler(
        build_schedule_repository(
            database,
            claim_lease_seconds=settings.scheduler_claim_lease_seconds,
        ),
        database=database,  # type: ignore[arg-type]
        gateway=build_capture_gateway(settings),
        crawl_policy=get_crawl_policy(),
        limiter=get_domain_limiter(),
    )

    await run_scheduler_worker(
        scheduler,
        database=database,
        settle_crawls=lambda: settle_crawls_for(database),
    )


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    asyncio.run(main())
