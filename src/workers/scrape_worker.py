import asyncio
import logging
from collections.abc import Awaitable

import aio_pika
from aio_pika.abc import AbstractIncomingMessage, AbstractRobustConnection
from bs4 import BeautifulSoup

from src.config import configure_logging, settings
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory

logger = logging.getLogger(__name__)


def extract_text(html: str) -> str:
    """Extract visible text from HTML with deterministic whitespace normalization."""
    soup = BeautifulSoup(html, "html.parser")
    for element in soup(["script", "style", "noscript"]):
        element.decompose()
    return "\n".join(" ".join(fragment.split()) for fragment in soup.stripped_strings)


def get_database() -> IDatabase:
    """Build the worker's configured database adapter."""
    return DatabaseFactory.from_settings(settings)


def process_content(content_id: int, database: IDatabase) -> bool:
    """Extract and store text for a capture; return false when the capture is absent."""
    content = database.get_html_content(content_id)
    if content is None:
        logger.warning("No HTML content found for capture %s", content_id)
        return False
    database.store_extracted_text(content_id, extract_text(content))
    return True


async def process_message(message: AbstractIncomingMessage) -> None:
    """Process one queue delivery and release its database connection."""
    async with message.process(requeue=True):
        content_id = int(message.body.decode())
        database = get_database()
        try:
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
        queue = await channel.declare_queue("scrape_queue", durable=True)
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
