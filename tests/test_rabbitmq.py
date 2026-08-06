import asyncio
from unittest.mock import AsyncMock, MagicMock

import aio_pika
import pytest

from src.services.rabbitmq import RabbitMQ


def test_rabbitmq_connects_lazily_and_publishes_persistent_message() -> None:
    connection = MagicMock()
    channel = MagicMock()
    queue = MagicMock(name="queue")
    queue.name = "scrape_queue"
    connection.channel = AsyncMock(return_value=channel)
    channel.declare_queue = AsyncMock(return_value=queue)
    channel.default_exchange.publish = AsyncMock()
    connector = AsyncMock(return_value=connection)
    rabbitmq = RabbitMQ("amqp://test/", connection_factory=connector)

    asyncio.run(rabbitmq.publish_message("scrape_queue", "42"))

    connector.assert_awaited_once_with("amqp://test/")
    channel.declare_queue.assert_awaited_once_with("scrape_queue", durable=True)
    message = channel.default_exchange.publish.await_args.args[0]
    assert message.body == b"42"
    assert message.delivery_mode == aio_pika.DeliveryMode.PERSISTENT


def test_rabbitmq_retries_connection_then_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = MagicMock()
    connection.channel = AsyncMock(return_value=MagicMock())
    connection.close = AsyncMock()
    connector = AsyncMock(side_effect=[aio_pika.exceptions.AMQPConnectionError("down"), connection])
    sleep = AsyncMock()
    monkeypatch.setattr("src.services.rabbitmq.asyncio.sleep", sleep)
    rabbitmq = RabbitMQ("amqp://test/", connection_factory=connector)

    asyncio.run(rabbitmq.connect(retries=2, delay=0.1))
    asyncio.run(rabbitmq.close())

    assert connector.await_count == 2
    sleep.assert_awaited_once_with(0.1)
    connection.close.assert_awaited_once_with()


def test_rabbitmq_raises_after_last_connection_attempt() -> None:
    connector = AsyncMock(side_effect=aio_pika.exceptions.AMQPConnectionError("down"))
    rabbitmq = RabbitMQ("amqp://test/", connection_factory=connector)

    with pytest.raises(aio_pika.exceptions.AMQPConnectionError):
        asyncio.run(rabbitmq.connect(retries=1, delay=0))


def test_rabbitmq_close_without_connection_is_safe() -> None:
    asyncio.run(RabbitMQ().close())
