import aio_pika
import asyncio
import logging

logger = logging.getLogger(__name__)

class RabbitMQ:
    """
    RabbitMQ class to handle RabbitMQ connections and message publishing.

    Attributes:
        connection (Connection): RabbitMQ connection.
        channel (Channel): RabbitMQ channel.
    """
    def __init__(self, loop, url="amqp://guest:guest@rabbitmq/"):
        """
        Initialize the RabbitMQ class.

        Args:
            loop (AbstractEventLoop): Asyncio event loop.
            url (str): RabbitMQ connection URL.
        """
        self.loop = loop
        self.url = url
        self.connection = None
        self.channel = None

    async def connect(self, retries=5, delay=5):
        """
        Connect to RabbitMQ with retry logic.

        Args:
            retries (int): Number of retries.
            delay (int): Delay between retries in seconds.
        """
        for attempt in range(retries):
            try:
                self.connection = await aio_pika.connect_robust(self.url, loop=self.loop)
                self.channel = await self.connection.channel()
                logger.info("Connected to RabbitMQ")
                return
            except aio_pika.exceptions.AMQPConnectionError as e:
                logger.error(f"Attempt {attempt + 1}/{retries} failed: {e}")
                if attempt < retries - 1:
                    await asyncio.sleep(delay)
                else:
                    raise

    async def publish_message(self, queue_name, message):
        """
        Publish a message to a RabbitMQ queue.

        Args:
            queue_name (str): The name of the queue.
            message (str): The message to publish.
        """
        if self.channel is None:
            await self.connect()

        queue = await self.channel.declare_queue(queue_name, durable=True)
        await self.channel.default_exchange.publish(
            aio_pika.Message(body=message.encode()),
            routing_key=queue.name,
        )

    async def close(self):
        """
        Close the RabbitMQ connection.
        """
        if self.connection:
            await self.connection.close()
