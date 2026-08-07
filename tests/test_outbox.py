import asyncio
import json
from contextlib import suppress
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.domain.capture_job import OutboxEvent
from src.services.outbox import OutboxDispatcher
from src.services.telemetry import current_capture_id
from src.workers.outbox_worker import run_outbox_worker


def pending_event(event_id: int = 11) -> OutboxEvent:
    return OutboxEvent(
        id=event_id,
        topic="scrape_queue",
        payload=json.dumps({"version": 1, "event_id": event_id, "capture_id": 3, "content_id": 7}),
        attempts=0,
        created_at="2026-08-06T12:00:00+00:00",
        published_at=None,
        last_error=None,
    )


def test_outbox_dispatcher_marks_event_published_only_after_broker_accepts_it() -> None:
    database = MagicMock()
    database.list_pending_outbox_events.return_value = [pending_event()]
    publisher = MagicMock()
    publisher.publish_message = AsyncMock()
    dispatcher = OutboxDispatcher(database, publisher)

    assert asyncio.run(dispatcher.dispatch_once(limit=10)) == 1

    publisher.publish_message.assert_awaited_once_with("scrape_queue", pending_event().payload)
    database.mark_outbox_published.assert_called_once_with(11)
    database.mark_outbox_failed.assert_not_called()


def test_outbox_dispatcher_scopes_publication_to_envelope_capture_id() -> None:
    observed: list[int | None] = []

    async def publish(_topic: str, _payload: str) -> None:
        observed.append(current_capture_id())

    database = MagicMock()
    database.list_pending_outbox_events.return_value = [pending_event()]
    publisher = MagicMock()
    publisher.publish_message = AsyncMock(side_effect=publish)

    asyncio.run(OutboxDispatcher(database, publisher).dispatch_once(limit=1))

    assert observed == [3]


def test_outbox_dispatcher_retains_failed_event_for_a_later_retry() -> None:
    database = MagicMock()
    database.list_pending_outbox_events.return_value = [pending_event()]
    publisher = MagicMock()
    publisher.publish_message = AsyncMock(side_effect=ConnectionError("secret broker detail"))
    dispatcher = OutboxDispatcher(database, publisher)

    assert asyncio.run(dispatcher.dispatch_once(limit=10)) == 0

    database.mark_outbox_published.assert_not_called()
    database.mark_outbox_failed.assert_called_once_with(11, "ConnectionError")


def test_outbox_dispatcher_continues_after_one_event_fails() -> None:
    database = MagicMock()
    database.list_pending_outbox_events.return_value = [pending_event(11), pending_event(12)]
    publisher = MagicMock()
    publisher.publish_message = AsyncMock(side_effect=[ConnectionError("down"), None])
    dispatcher = OutboxDispatcher(database, publisher)

    assert asyncio.run(dispatcher.dispatch_once(limit=2)) == 1

    database.mark_outbox_failed.assert_called_once_with(11, "ConnectionError")
    database.mark_outbox_published.assert_called_once_with(12)


def test_outbox_worker_dispatches_then_closes_resources() -> None:
    database = MagicMock()
    database.list_pending_outbox_events.return_value = []
    publisher = MagicMock()
    publisher.close = AsyncMock()

    async def stop_after_one_cycle() -> None:
        await asyncio.sleep(0)

    asyncio.run(
        run_outbox_worker(
            database,
            publisher,
            stop=stop_after_one_cycle(),
            poll_interval=0,
            batch_size=10,
        )
    )

    database.list_pending_outbox_events.assert_called()
    publisher.close.assert_awaited_once_with()
    database.close.assert_called_once_with()


def test_outbox_worker_cancellation_closes_resources() -> None:
    database = MagicMock()
    database.list_pending_outbox_events.return_value = []
    publisher = MagicMock()
    publisher.close = AsyncMock()

    async def cancel_worker() -> None:
        task = asyncio.create_task(
            run_outbox_worker(database, publisher, poll_interval=60, batch_size=10)
        )
        await asyncio.sleep(0)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    asyncio.run(cancel_worker())

    publisher.close.assert_awaited_once_with()
    database.close.assert_called_once_with()


def test_outbox_worker_repeats_polling_without_stop(monkeypatch) -> None:
    database = MagicMock()
    database.list_pending_outbox_events.return_value = []
    publisher = MagicMock()
    publisher.close = AsyncMock()
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr("src.workers.outbox_worker.asyncio.sleep", sleep)

    with suppress(asyncio.CancelledError):
        asyncio.run(run_outbox_worker(database, publisher, poll_interval=1, batch_size=10))

    assert database.list_pending_outbox_events.call_count == 2
    publisher.close.assert_awaited_once_with()
    database.close.assert_called_once_with()


def test_outbox_worker_cancels_pending_stop_when_dispatch_fails() -> None:
    database = MagicMock()
    database.list_pending_outbox_events.side_effect = RuntimeError("database unavailable")
    publisher = MagicMock()
    publisher.close = AsyncMock()

    async def never_stop() -> None:
        await asyncio.Future()

    with pytest.raises(RuntimeError, match="database unavailable"):
        asyncio.run(
            run_outbox_worker(
                database,
                publisher,
                stop=never_stop(),
                poll_interval=1,
                batch_size=10,
            )
        )

    publisher.close.assert_awaited_once_with()
    database.close.assert_called_once_with()
