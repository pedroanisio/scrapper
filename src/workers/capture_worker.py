"""RabbitMQ worker that renders queued capture jobs off the request path.

Rendering a page takes seconds to minutes, so it must never run inside an HTTP
request. ``POST /scrape`` commits a QUEUED capture plus a dispatch event and
returns immediately; this worker consumes those events and runs the same
``capture_and_store`` use case the synchronous path used to run inline.
"""

import asyncio
import logging
from collections.abc import Awaitable

import aio_pika
from aio_pika.abc import AbstractIncomingMessage, AbstractRobustConnection

from src.application.capture_use_cases import capture_and_store
from src.config import configure_logging, settings
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory
from src.domain.capture_job import (
    CAPTURE_QUEUE_TOPIC,
    CaptureState,
    parse_capture_job,
)
from src.services.capture_client import CaptureGateway, build_capture_gateway

logger = logging.getLogger(__name__)


def get_database() -> IDatabase:
    """Build the worker's configured database adapter."""
    return DatabaseFactory.from_settings(settings)


def get_capture_gateway() -> CaptureGateway:
    """Build the configured local or isolated capture boundary."""
    return build_capture_gateway(settings)


def process_capture_job(
    capture_id: int,
    requested_url: str,
    database: IDatabase,
    gateway: CaptureGateway,
) -> None:
    """Render one queued capture, always leaving it in a terminal state.

    The capture row already exists in QUEUED, so this reuses it rather than
    creating a second record for the same request.
    """
    capture = database.get_capture(capture_id)
    if capture is None:
        logger.warning("Capture %s no longer exists; dropping job", capture_id)
        return
    if capture.state is not CaptureState.QUEUED:
        # A redelivery of an already-processed job. Re-rendering would create a
        # duplicate capture attempt, so treat the terminal state as authoritative.
        logger.info(
            "Capture %s is already %s; skipping duplicate delivery", capture_id, capture.state
        )
        return

    try:
        capture_and_store(requested_url, database=database, gateway=gateway, capture=capture)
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
            await asyncio.to_thread(
                process_capture_job,
                job.capture_id,
                job.requested_url,
                database,
                gateway,
            )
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
