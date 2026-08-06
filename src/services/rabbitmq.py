import asyncio
import logging
from collections.abc import Awaitable, Callable

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractRobustConnection
from aio_pika.exceptions import AMQPConnectionError

logger = logging.getLogger(__name__)

type ConnectionFactory = Callable[[str], Awaitable[AbstractRobustConnection]]


class RabbitMQ:
    """Lazy robust RabbitMQ publisher with bounded connection retries."""

    def __init__(
        self,
        url: str = "amqp://guest:guest@rabbitmq/",
        *,
        connection_factory: ConnectionFactory = aio_pika.connect_robust,
    ) -> None:
        self.url = url
        self._connection_factory = connection_factory
        self.connection: AbstractRobustConnection | None = None
        self.channel: AbstractChannel | None = None

    async def connect(self, *, retries: int = 5, delay: float = 1.0) -> None:
        """Connect and initialize a channel, retrying transient AMQP failures."""
        for attempt in range(retries):
            try:
                self.connection = await self._connection_factory(self.url)
                self.channel = await self.connection.channel()
                return
            except AMQPConnectionError:
                logger.warning("RabbitMQ connection attempt %s/%s failed", attempt + 1, retries)
                if attempt + 1 == retries:
                    raise
                await asyncio.sleep(delay)

    async def publish_message(self, queue_name: str, message: str) -> None:
        """Publish one persistent message to a durable queue."""
        if self.channel is None:
            await self.connect()
        assert self.channel is not None
        queue = await self.channel.declare_queue(queue_name, durable=True)
        await self.channel.default_exchange.publish(
            aio_pika.Message(
                body=message.encode(),
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            ),
            routing_key=queue.name,
        )

    async def close(self) -> None:
        """Close the connection when one was established."""
        if self.connection is not None:
            await self.connection.close()
            self.connection = None
            self.channel = None
