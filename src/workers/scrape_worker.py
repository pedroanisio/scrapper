import asyncio
import json
import logging
from collections.abc import Awaitable
from functools import lru_cache

import aio_pika
from aio_pika.abc import AbstractIncomingMessage, AbstractRobustConnection
from bs4 import BeautifulSoup

from src.application.crawl import expand_crawl
from src.application.extraction import DatabaseCaptureReader, ExtractionService
from src.config import configure_logging, settings
from src.db.crawl_repositories import build_crawl_repository, crawl_schema_exists
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory
from src.db.markdown_repositories import build_markdown_repository
from src.db.sitemap_repositories import build_sitemap_repository, sitemap_schema_exists
from src.domain.capture_job import SCRAPE_QUEUE_TOPIC
from src.services.crawl_policy import build_crawl_ledger
from src.services.markdown import html_to_markdown
from src.services.network_policy import PublicNetworkPolicy
from src.services.robots import RobotsPolicy, build_robots_fetcher
from src.services.telemetry import capture_context

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def get_robots_policy() -> RobotsPolicy:
    """Build the process-shared robots policy for crawl expansion.

    Cached so robots.txt is fetched at most once per host per worker. Crawl
    delays it discovers are written to the shared ledger, where the capture
    worker reads them back to pace the domain. ``respect`` is always ``True``
    here; the per-crawl opt-out is honored inside ``expand_crawl``.
    """
    ledger = build_crawl_ledger(settings)
    fetcher = build_robots_fetcher(
        timeout=settings.crawl_robots_timeout, network_policy=PublicNetworkPolicy()
    )
    return RobotsPolicy(
        fetcher=fetcher,
        user_agent=settings.crawl_robots_user_agent,
        respect=True,
        record_delay=ledger.set_crawl_delay,
    )


def run_structured_extraction(content_id: int, database: IDatabase) -> None:
    """Run every enabled matching extractor for a capture (decision dec-1).

    Additive to the visible-text pipeline: any failure here is logged and
    swallowed so text extraction and message acknowledgement are never
    affected (invariant c6).
    """
    try:
        extractors, results = DatabaseFactory.extractor_repositories(database)
        service = ExtractionService(
            extractors=extractors, results=results, captures=DatabaseCaptureReader(database)
        )
        stored = service.run_extractors_for_capture(content_id)
        if stored:
            logger.info(
                "Structured extraction stored %d result(s) for capture %s",
                len(stored),
                content_id,
            )
    except Exception:
        logger.exception("Structured extraction failed for capture %s", content_id)


def run_crawl_expansion(content_id: int, database: IDatabase) -> None:
    """Enqueue in-scope child captures for a rendered crawl page.

    Additive to the text pipeline and isolated exactly like structured
    extraction: any failure is logged and swallowed so text extraction and
    message acknowledgement are never affected. The schema check keeps this a
    cheap no-op for ordinary (non-crawl) captures and deployments.
    """
    try:
        if not crawl_schema_exists(database):
            return
        has_pending_discovery = None
        if sitemap_schema_exists(database):
            has_pending_discovery = build_sitemap_repository(database).has_unfinished_documents
        result = expand_crawl(
            content_id,
            database=database,
            crawl_repo=build_crawl_repository(database),
            robots=get_robots_policy(),
            has_pending_discovery=has_pending_discovery,
        )
        if result.is_dead_end:
            # The single most diagnostic event in a crawl: a page that yielded
            # no links at all usually means the stored body is not the document
            # we wanted (bot interstitial, error page, client-rendered shell).
            # Logging only non-empty expansions made this the one case that
            # said nothing, leaving the crawl to look like it was still working.
            logger.warning(
                "Crawl %s expanded capture %s and found no links at all; "
                "the stored page is likely an interstitial or an empty shell",
                result.crawl_id,
                content_id,
            )
        elif result.children_enqueued or result.truncated:
            logger.info(
                "Crawl %s enqueued %d child capture(s) from capture %s%s",
                result.crawl_id,
                result.children_enqueued,
                content_id,
                " (page cap reached; remaining links dropped)" if result.truncated else "",
            )
        elif result.expanded:
            logger.info(
                "Crawl %s expanded capture %s: %d link(s) discovered, none admitted "
                "(%d robots-blocked, rest out of scope or already seen)",
                result.crawl_id,
                content_id,
                result.links_discovered,
                result.robots_blocked,
            )
    except Exception:
        logger.exception("Crawl expansion failed for capture %s", content_id)


def extract_text(html: str) -> str:
    """Extract visible text from HTML with deterministic whitespace normalization."""
    soup = BeautifulSoup(html, "html.parser")
    for element in soup(["script", "style", "noscript"]):
        element.decompose()
    return "\n".join(" ".join(fragment.split()) for fragment in soup.stripped_strings)


def store_markdown(content_id: int, html: str, database: IDatabase) -> bool:
    """Render and attach markdown, reporting whether it was stored.

    Markdown is an enrichment; extracted text is the contract. A conversion
    failure is therefore logged and swallowed — failing the capture over a
    formatting problem would lose a page that was successfully captured and
    successfully extracted. The column stays ``NULL``, which is exactly what
    the backfill looks for, so a failure here is retried rather than lost.
    """
    try:
        markdown = html_to_markdown(html)
    except Exception:
        logger.exception("Markdown conversion failed for capture %s", content_id)
        return False
    try:
        build_markdown_repository(database).store(content_id, markdown)
    except Exception:
        logger.exception("Could not persist markdown for capture %s", content_id)
        return False
    return True


def backfill_markdown(database: IDatabase, *, limit: int = 500) -> int:
    """Convert stored captures that have no markdown yet; return the count.

    Resumable by construction: it selects on ``markdown_content IS NULL``, so
    each run continues where the last stopped and a run after the last row
    converts nothing. Bounded by ``limit`` because the corpus is thousands of
    pages and an unbounded pass would hold one transaction over all of them.
    """
    repository = build_markdown_repository(database)
    converted = 0
    for content_id, html in repository.list_unconverted(limit):
        if store_markdown(content_id, html, database):
            converted += 1
    if converted:
        logger.info("Backfilled markdown for %d capture(s)", converted)
    return converted


def get_database() -> IDatabase:
    """Build the worker's configured database adapter."""
    return DatabaseFactory.from_settings(settings)


def process_content(content_id: int, database: IDatabase) -> bool:
    """Extract and store text for a capture; return false when the capture is absent."""
    database.begin_extraction(content_id)
    try:
        content = database.get_html_content(content_id)
        if content is None:
            logger.warning("No HTML content found for capture %s", content_id)
            database.fail_extraction(
                content_id,
                error_code="missing_content",
                message="Stored HTML content was not found.",
            )
            return False
        database.complete_extraction(content_id, extract_text(content))
        # After complete_extraction: the row markdown attaches to does not
        # exist until the text is committed.
        store_markdown(content_id, content, database)
        run_structured_extraction(content_id, database)
        run_crawl_expansion(content_id, database)
        return True
    except Exception as exc:
        database.fail_extraction(
            content_id,
            error_code=type(exc).__name__,
            message="Text extraction failed.",
        )
        raise


def parse_content_id(body: bytes) -> int:
    """Parse the v1 outbox envelope while accepting legacy numeric jobs."""
    try:
        text = body.decode()
    except UnicodeDecodeError as exc:
        raise ValueError("Invalid extraction outbox envelope.") from exc
    if text.isdigit() and int(text) > 0:
        return int(text)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("Invalid extraction outbox envelope.") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("version") != 1
        or not isinstance(payload.get("event_id"), int)
        or not isinstance(payload.get("capture_id"), int)
        or not isinstance(payload.get("content_id"), int)
        or payload["event_id"] <= 0
        or payload["capture_id"] <= 0
        or payload["content_id"] <= 0
    ):
        raise ValueError("Invalid extraction outbox envelope.")
    return int(payload["content_id"])


def parse_capture_and_content_ids(body: bytes) -> tuple[int | None, int]:
    """Return correlation and content ids, retaining legacy numeric jobs."""
    content_id = parse_content_id(body)
    text = body.decode()
    if text.isdigit():
        return None, content_id
    payload = json.loads(text)
    return int(payload["capture_id"]), content_id


async def process_message(message: AbstractIncomingMessage) -> None:
    """Process one queue delivery and release its database connection."""
    async with message.process(requeue=False):
        database = get_database()
        try:
            capture_id, content_id = parse_capture_and_content_ids(message.body)
            with capture_context(capture_id):
                process_content(content_id, database)
        finally:
            database.close()


async def run_worker(
    connection: AbstractRobustConnection,
    *,
    stop: Awaitable[None] | None = None,
) -> None:
    """Consume extraction work until the supplied stop signal completes."""
    try:
        channel = await connection.channel()
        queue = await channel.declare_queue(SCRAPE_QUEUE_TOPIC, durable=True)
        await queue.consume(process_message)
        if stop is None:
            await asyncio.Future()
        else:
            await stop
    finally:
        await connection.close()


async def main() -> None:  # pragma: no cover - process entrypoint
    configure_logging()
    logger.info("Worker started; waiting for extraction messages")
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    await run_worker(connection)


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    asyncio.run(main())
