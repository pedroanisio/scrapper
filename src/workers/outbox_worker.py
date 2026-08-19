"""Process entrypoint for durable outbox delivery."""

import asyncio
import logging
from collections.abc import Awaitable

from src.config import configure_logging, settings
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory
from src.services.outbox import OutboxDispatcher
from src.services.rabbitmq import RabbitMQ

logger = logging.getLogger(__name__)


async def run_outbox_worker(
    database: IDatabase,
    publisher: RabbitMQ,
    *,
    stop: Awaitable[None] | None = None,
    poll_interval: float,
    batch_size: int,
) -> None:
    """Dispatch batches until stopped, then close the database and publisher."""
    stop_task = asyncio.ensure_future(stop) if stop is not None else None
    dispatcher = OutboxDispatcher(database, publisher)
    try:
        while True:
            await dispatcher.dispatch_once(limit=batch_size)
            if stop_task is None:
                await asyncio.sleep(poll_interval)
                continue
            done, _pending = await asyncio.wait({stop_task}, timeout=poll_interval)
            if done:
                break
    finally:
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
        await publisher.close()
        database.close()


async def main() -> None:  # pragma: no cover - process entrypoint
    configure_logging()
    logger.info("Outbox worker started; waiting for durable extraction events")
    database = DatabaseFactory.from_settings(settings)
    publisher = RabbitMQ(settings.rabbitmq_url)
    await run_outbox_worker(
        database,
        publisher,
        poll_interval=settings.outbox_poll_interval,
        batch_size=settings.outbox_batch_size,
    )


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    asyncio.run(main())
