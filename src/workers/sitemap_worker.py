"""RabbitMQ worker for safe, recursively queued sitemap discovery."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, ExitStack
from typing import Protocol

import aio_pika
from aio_pika.abc import AbstractIncomingMessage, AbstractRobustConnection

from src.application.sitemap import SitemapProcessingResult, process_sitemap_document
from src.application.sitemap.use_cases import RobotsGate
from src.config import configure_logging, settings
from src.db.crawl_repositories import build_crawl_repository
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory
from src.db.sitemap_repositories import (
    build_sitemap_repository,
    ensure_sitemap_schema,
)
from src.domain.sitemap import SITEMAP_QUEUE_TOPIC, parse_sitemap_job
from src.services.network_policy import PublicNetworkPolicy
from src.services.sitemap_fetcher import SitemapFetcher
from src.workers.capture_worker import get_crawl_policy, get_domain_limiter
from src.workers.scrape_worker import get_robots_policy

logger = logging.getLogger(__name__)


class Fetcher(Protocol):  # pragma: no cover - structural contract
    def fetch(self, url: str) -> bytes: ...


type FetcherFactory = Callable[[int], Fetcher]


class CrawlGate(Protocol):  # pragma: no cover - structural contract
    def wait_for_turn(self, url: str) -> float: ...


class ConcurrencyGate(Protocol):  # pragma: no cover - structural contract
    def slot(self, url: str) -> AbstractContextManager[None]: ...


def get_database() -> IDatabase:
    """Build the worker's configured database adapter."""
    return DatabaseFactory.from_settings(settings)


def get_sitemap_fetcher(max_bytes: int) -> SitemapFetcher:
    """Build a fetch boundary using the per-crawl response byte budget."""
    return SitemapFetcher(
        network_policy=PublicNetworkPolicy(),
        timeout=settings.crawl_robots_timeout,
        max_bytes=max_bytes,
    )


def process_sitemap_job(
    document_id: int,
    database: IDatabase,
    *,
    fetcher_factory: FetcherFactory | None = None,
    robots: RobotsGate | None = None,
    crawl_policy: CrawlGate | None = None,
    limiter: ConcurrencyGate | None = None,
) -> SitemapProcessingResult:
    """Pace and process one document delivery against durable repositories."""
    ensure_sitemap_schema(database)
    sitemap_repo = build_sitemap_repository(database)
    document = sitemap_repo.get_document(document_id)
    if document is None:
        return SitemapProcessingResult(crawl_id=None, document_id=document_id, skipped=True)
    config = sitemap_repo.get_config(document.crawl_id)
    if config is None:
        return SitemapProcessingResult(
            crawl_id=document.crawl_id, document_id=document_id, failed=True
        )

    factory = fetcher_factory or get_sitemap_fetcher
    policy = crawl_policy or get_crawl_policy()
    domain_limiter = limiter or get_domain_limiter()
    robots_gate = robots or get_robots_policy()
    with ExitStack() as stack:
        stack.enter_context(domain_limiter.slot(document.url))
        policy.wait_for_turn(document.url)
        return process_sitemap_document(
            document_id,
            database=database,
            crawl_repo=build_crawl_repository(database),
            sitemap_repo=sitemap_repo,
            fetcher=factory(config.max_document_bytes),
            robots=robots_gate,
        )


async def process_message(message: AbstractIncomingMessage) -> None:
    """Process one sitemap delivery and release its database connection."""
    async with message.process(requeue=False):
        job = parse_sitemap_job(message.body)
        database = get_database()
        try:
            await asyncio.to_thread(process_sitemap_job, job.document_id, database)
        finally:
            database.close()


async def run_worker(
    connection: AbstractRobustConnection,
    *,
    stop: Awaitable[None] | None = None,
) -> None:
    """Consume sitemap work until stopped; scale workers for parallel documents."""
    try:
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=1)
        queue = await channel.declare_queue(SITEMAP_QUEUE_TOPIC, durable=True)
        await queue.consume(process_message)
        if stop is None:
            await asyncio.Future()
        else:
            await stop
    finally:
        await connection.close()


async def main() -> None:  # pragma: no cover - process entrypoint
    configure_logging()
    logger.info("Sitemap worker started; waiting for sitemap documents")
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    await run_worker(connection)


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    asyncio.run(main())
