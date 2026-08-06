import asyncio
import json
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


async def process_message(message: AbstractIncomingMessage) -> None:
    """Process one queue delivery and release its database connection."""
    async with message.process(requeue=False):
        database = get_database()
        try:
            content_id = parse_content_id(message.body)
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
