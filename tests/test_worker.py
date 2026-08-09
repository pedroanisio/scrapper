import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.domain.capture_job import SCRAPE_QUEUE_TOPIC
from src.services.telemetry import current_capture_id
from src.workers.scrape_worker import (
    extract_text,
    get_database,
    parse_content_id,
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
    database.begin_extraction.assert_called_once_with(7)
    database.complete_extraction.assert_called_once_with(7, "Hello")


def test_process_content_reports_missing_html() -> None:
    database = MagicMock()
    database.get_html_content.return_value = None

    assert process_content(7, database) is False
    database.begin_extraction.assert_called_once_with(7)
    database.complete_extraction.assert_not_called()
    database.fail_extraction.assert_called_once_with(
        7, error_code="missing_content", message="Stored HTML content was not found."
    )


def test_process_content_persists_sanitized_failure_before_reraising() -> None:
    database = MagicMock()
    database.get_html_content.side_effect = RuntimeError("secret parser detail")

    with pytest.raises(RuntimeError, match="secret parser detail"):
        process_content(7, database)

    database.fail_extraction.assert_called_once_with(
        7, error_code="RuntimeError", message="Text extraction failed."
    )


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
    message = MagicMock(
        body=json.dumps({"version": 1, "event_id": 11, "capture_id": 3, "content_id": 7}).encode()
    )
    context = AsyncMock()
    message.process.return_value = context

    asyncio.run(process_message(message))

    message.process.assert_called_once_with(requeue=False)
    context.__aenter__.assert_awaited_once()
    context.__aexit__.assert_awaited_once()
    database.close.assert_called_once_with()


def test_process_message_scopes_extraction_to_envelope_capture_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[int | None] = []
    database = MagicMock()
    monkeypatch.setattr("src.workers.scrape_worker.get_database", lambda: database)
    monkeypatch.setattr(
        "src.workers.scrape_worker.process_content",
        lambda _content_id, _database: observed.append(current_capture_id()),
    )
    message = MagicMock(
        body=json.dumps({"version": 1, "event_id": 11, "capture_id": 3, "content_id": 7}).encode()
    )
    message.process.return_value = AsyncMock()

    asyncio.run(process_message(message))

    assert observed == [3]


def test_process_message_accepts_legacy_numeric_delivery_during_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = MagicMock()
    database.get_html_content.return_value = "<p>Hello</p>"
    monkeypatch.setattr("src.workers.scrape_worker.get_database", lambda: database)
    message = MagicMock(body=b"7")
    message.process.return_value = AsyncMock()

    asyncio.run(process_message(message))

    database.begin_extraction.assert_called_once_with(7)


def test_process_message_rejects_invalid_outbox_envelope_without_requeue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = MagicMock()
    monkeypatch.setattr("src.workers.scrape_worker.get_database", lambda: database)
    message = MagicMock(body=b'{"version":1,"event_id":11,"content_id":"seven"}')
    context = AsyncMock()
    message.process.return_value = context

    with pytest.raises(ValueError, match="outbox envelope"):
        asyncio.run(process_message(message))

    message.process.assert_called_once_with(requeue=False)
    database.close.assert_called_once_with()


@pytest.mark.parametrize(
    "body",
    [b"not-json", b"0", b"\xff", b'{"version":2,"event_id":1,"capture_id":1,"content_id":1}'],
)
def test_parse_content_id_rejects_malformed_or_unsupported_messages(body: bytes) -> None:
    with pytest.raises(ValueError, match="outbox envelope"):
        parse_content_id(body)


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

    channel.declare_queue.assert_awaited_once_with(SCRAPE_QUEUE_TOPIC, durable=True)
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
