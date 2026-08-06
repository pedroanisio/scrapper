import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.workers.scrape_worker import (
    extract_text,
    get_database,
    process_content,
    process_message,
    run_worker,
)


def test_extract_text_removes_non_content_and_normalizes_whitespace() -> None:
    html = """
    <html><head><style>hidden</style><script>ignored()</script></head>
    <body><h1> Hello </h1><p>Useful   text</p><noscript>fallback</noscript></body></html>
    """

    assert extract_text(html) == "Hello\nUseful text"


def test_process_content_stores_text_when_html_exists() -> None:
    database = MagicMock()
    database.get_html_content.return_value = "<p>Hello</p>"

    assert process_content(7, database) is True
    database.store_extracted_text.assert_called_once_with(7, "Hello")


def test_process_content_reports_missing_html() -> None:
    database = MagicMock()
    database.get_html_content.return_value = None

    assert process_content(7, database) is False
    database.store_extracted_text.assert_not_called()


def test_get_database_uses_application_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    database = MagicMock()
    factory = MagicMock(return_value=database)
    monkeypatch.setattr("src.workers.scrape_worker.DatabaseFactory.from_settings", factory)

    assert get_database() is database
    factory.assert_called_once()


def test_process_message_acknowledges_and_closes_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = MagicMock()
    database.get_html_content.return_value = "<p>Hello</p>"
    monkeypatch.setattr("src.workers.scrape_worker.get_database", lambda: database)
    message = MagicMock(body=b"7")
    context = AsyncMock()
    message.process.return_value = context

    asyncio.run(process_message(message))

    message.process.assert_called_once_with(requeue=True)
    context.__aenter__.assert_awaited_once()
    context.__aexit__.assert_awaited_once()
    database.close.assert_called_once_with()


def test_run_worker_declares_queue_and_closes_connection() -> None:
    connection = MagicMock()
    channel = MagicMock()
    queue = MagicMock()
    connection.channel = AsyncMock(return_value=channel)
    connection.close = AsyncMock()
    channel.declare_queue = AsyncMock(return_value=queue)
    queue.consume = AsyncMock()

    async def stop_immediately() -> None:
        return None

    asyncio.run(run_worker(connection, stop=stop_immediately()))

    channel.declare_queue.assert_awaited_once_with("scrape_queue", durable=True)
    queue.consume.assert_awaited_once_with(process_message)
    connection.close.assert_awaited_once_with()


def test_run_worker_waits_until_cancelled_without_stop_signal() -> None:
    connection = MagicMock()
    channel = MagicMock()
    queue = MagicMock()
    connection.channel = AsyncMock(return_value=channel)
    connection.close = AsyncMock()
    channel.declare_queue = AsyncMock(return_value=queue)
    queue.consume = AsyncMock()

    async def run_then_cancel() -> None:
        task = asyncio.create_task(run_worker(connection))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_then_cancel())

    connection.close.assert_awaited_once_with()
