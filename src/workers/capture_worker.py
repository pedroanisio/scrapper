"""RabbitMQ worker that renders queued capture jobs off the request path.

Rendering a page takes seconds to minutes, so it must never run inside an HTTP
request. ``POST /scrape`` commits a QUEUED capture plus a dispatch event and
returns immediately; this worker consumes those events and runs the same
``capture_and_store`` use case the synchronous path used to run inline.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack
from functools import lru_cache, partial
from typing import Protocol

import aio_pika
from aio_pika.abc import AbstractIncomingMessage, AbstractRobustConnection

from src.application.capture_use_cases import capture_and_store
from src.config import configure_logging, settings
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory
from src.domain.capture_job import (
    CAPTURE_QUEUE_TOPIC,
    CaptureRecord,
    CaptureState,
    parse_capture_job,
)
from src.services.capture_client import CaptureGateway, build_capture_gateway
from src.services.crawl_policy import (
    CrawlPolicy,
    DomainConcurrencyLimiter,
    PostgresCrawlLedger,
    build_crawl_ledger,
)
from src.services.evidence_store import EvidenceSink, build_evidence_store
from src.services.telemetry import capture_context, metrics

logger = logging.getLogger(__name__)


class CrawlGate(Protocol):  # pragma: no cover - structural typing contract
    """Blocks until this URL's domain may be fetched; returns seconds waited."""

    def wait_for_turn(self, url: str) -> float: ...


class ConcurrencyGate(Protocol):  # pragma: no cover - structural typing contract
    """Holds one per-domain slot for the duration of a render."""

    def slot(self, url: str) -> AbstractContextManager[None]: ...


def get_database() -> IDatabase:
    """Build the worker's configured database adapter."""
    return DatabaseFactory.from_settings(settings)


def get_capture_gateway() -> CaptureGateway:
    """Build the configured local or isolated capture boundary."""
    return build_capture_gateway(settings)


@lru_cache(maxsize=1)
def get_crawl_ledger() -> PostgresCrawlLedger:
    """Open the process-local handle to the deployment-shared policy ledger."""
    return build_crawl_ledger(settings)


@lru_cache(maxsize=1)
def get_crawl_policy() -> CrawlPolicy:
    """Build the configured cross-process per-domain crawl delay.

    A domain's robots.txt ``Crawl-delay`` — recorded in the shared ledger by
    the extraction worker while expanding a crawl — slows that domain to the
    stricter of the configured default and the site's request, so honoring
    robots can only make the crawler more polite, never less.
    """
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
    """Build the configured shared per-domain slot limiter."""
    return DomainConcurrencyLimiter(
        max_per_domain=settings.max_concurrent_per_domain,
        ledger=get_crawl_ledger(),
        lease_ttl=settings.crawl_slot_lease_seconds,
    )


def process_capture_job(
    capture_id: int,
    requested_url: str,
    database: IDatabase,
    gateway: CaptureGateway,
    *,
    crawl_policy: CrawlGate | None = None,
    limiter: ConcurrencyGate | None = None,
) -> None:
    """Render one queued job under its workflow-wide correlation context."""
    with capture_context(capture_id):
        _process_capture_job(
            capture_id,
            requested_url,
            database,
            gateway,
            crawl_policy=crawl_policy,
            limiter=limiter,
        )


def _process_capture_job(
    capture_id: int,
    requested_url: str,
    database: IDatabase,
    gateway: CaptureGateway,
    *,
    crawl_policy: CrawlGate | None = None,
    limiter: ConcurrencyGate | None = None,
) -> None:
    """Render one queued capture, always leaving it in a terminal state.

    The capture row already exists in QUEUED, so this reuses it rather than
    creating a second record for the same request.

    Politeness gates are applied here rather than in each submission surface,
    because this is the one point every *queued* capture passes through: REST
    ``POST /scrape``, MCP ``scrape_url``, and crawl seeds and children all
    arrive as jobs on this queue.

    Two paths deliberately do not:

    - The refetch scheduler renders in-process via its own capture gateway
      (see ``src.services.scheduler``) and never publishes here, so it applies
      the same gates itself. A limit added here alone leaves schedules ungated.
    - Admin requeue re-runs extraction over already-stored HTML, so it targets
      ``scrape_queue``; it performs no network fetch and needs no gate.
    """
    capture = database.claim_capture(capture_id)
    if capture is None:
        current = database.get_capture(capture_id)
        if current is None:
            logger.warning("Capture %s no longer exists; dropping job", capture_id)
            return
        # A concurrent worker or an earlier delivery owns this job. Re-rendering
        # would create a duplicate attempt, so the durable state is authoritative.
        logger.info(
            "Capture %s is already %s; skipping duplicate delivery", capture_id, current.state
        )
        return

    # Gates are taken only by the atomic claim winner: a skipped or deleted job
    # never reaches the network and must not consume a crawl turn.
    with ExitStack() as stack:
        if limiter is not None:
            slot_started = time.monotonic()
            stack.enter_context(limiter.slot(requested_url))
            metrics.observe(
                "concurrency_slot_wait_seconds",
                time.monotonic() - slot_started,
            )
        if crawl_policy is not None:
            waited = crawl_policy.wait_for_turn(requested_url)
            if waited > 0:
                logger.info("Waited %.2fs for the crawl turn on capture %s", waited, capture_id)
        _render(capture_id, requested_url, database, gateway, capture)


@lru_cache(maxsize=1)
def _evidence_store() -> EvidenceSink:
    """Build the evidence store once per worker process."""
    return build_evidence_store(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_root_user,
        secret_key=settings.minio_root_password.get_secret_value(),
        bucket=settings.minio_bucket,
        secure=settings.minio_secure,
        url_ttl_seconds=settings.evidence_url_ttl_seconds,
    )


def _render(
    capture_id: int,
    requested_url: str,
    database: IDatabase,
    gateway: CaptureGateway,
    capture: CaptureRecord,
) -> None:
    try:
        capture_and_store(
            requested_url,
            database=database,
            gateway=gateway,
            capture=capture,
            evidence_store=_evidence_store(),
        )
    except Exception as exc:
        # Never leave a job stranded in NAVIGATING: record the failure so the
        # capture reaches a terminal state operators can see and retry.
        logger.exception("Capture %s failed to render", capture_id)
        current = database.get_capture(capture_id)
        if current is not None and current.state is CaptureState.NAVIGATING:
            database.transition_capture(
                capture_id,
                CaptureState.FAILED,
                error_code=type(exc).__name__,
                message="Capture failed unexpectedly.",
            )
        raise


async def process_message(message: AbstractIncomingMessage) -> None:
    """Process one capture delivery and release its database connection."""
    async with message.process(requeue=False):
        job = parse_capture_job(message.body)
        database = get_database()
        gateway = get_capture_gateway()
        try:
            work = partial(
                process_capture_job,
                job.capture_id,
                job.requested_url,
                database,
                gateway,
                crawl_policy=get_crawl_policy(),
                limiter=get_domain_limiter(),
            )
            # A per-delivery executor keeps browser work off the AMQP loop while
            # giving the coroutine an explicit shutdown boundary. Relying on the
            # event loop's implicit default executor can strand short-lived loops
            # (including tests and graceful worker restarts) during shutdown.
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture-job") as executor:
                future = executor.submit(work)
                # Polling avoids depending on a cross-thread event-loop wakeup,
                # which can be unavailable in restricted runtimes. The AMQP
                # loop still runs often enough to maintain heartbeats.
                while not future.done():  # noqa: ASYNC110 - intentional executor polling
                    await asyncio.sleep(0.05)
                future.result()
        finally:
            database.close()


async def run_worker(
    connection: AbstractRobustConnection,
    *,
    stop: Awaitable[None] | None = None,
) -> None:
    """Consume capture work until the supplied stop signal completes."""
    try:
        channel = await connection.channel()
        # One in-flight render per worker: browsers are heavy, and prefetching
        # would stall messages behind a slow page instead of spreading them.
        await channel.set_qos(prefetch_count=1)
        queue = await channel.declare_queue(CAPTURE_QUEUE_TOPIC, durable=True)
        await queue.consume(process_message)
        if stop is None:
            await asyncio.Future()
        else:
            await stop
    finally:
        await connection.close()


async def main() -> None:  # pragma: no cover - process entrypoint
    configure_logging()
    logger.info("Capture worker started; waiting for capture jobs")
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    await run_worker(connection)


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    asyncio.run(main())
