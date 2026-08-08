"""Queue-consumer tests for recursive sitemap document processing."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.domain.sitemap import sitemap_job_payload
from src.services.sitemap_fetcher import SitemapFetcher
from src.workers.sitemap_worker import (
    get_database,
    get_sitemap_fetcher,
    process_message,
    process_sitemap_job,
    run_worker,
)


class FakeMessage:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.requeue: bool | None = None

    def process(self, requeue: bool = True) -> FakeMessage:
        self.requeue = requeue
        return self

    async def __aenter__(self) -> FakeMessage:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class RecordingPolicy:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def wait_for_turn(self, url: str) -> float:
        self.urls.append(url)
        return 0.0


class RecordingLimiter:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def slot(self, url: str):  # type: ignore[no-untyped-def]
        self.urls.append(url)
        return nullcontext()


def test_process_sitemap_job_applies_shared_politeness_before_use_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = MagicMock()
    document = MagicMock(url="https://example.com/sitemap.xml", crawl_id=4)
    repository = MagicMock()
    repository.get_document.return_value = document
    repository.get_config.return_value = MagicMock(max_document_bytes=2048)
    policy = RecordingPolicy()
    limiter = RecordingLimiter()
    process = MagicMock(return_value=MagicMock(failed=False, skipped=False))
    monkeypatch.setattr("src.workers.sitemap_worker.ensure_sitemap_schema", lambda _db: None)
    monkeypatch.setattr(
        "src.workers.sitemap_worker.build_sitemap_repository", lambda _db: repository
    )
    monkeypatch.setattr(
        "src.workers.sitemap_worker.build_crawl_repository", lambda _db: MagicMock()
    )
    monkeypatch.setattr("src.workers.sitemap_worker.process_sitemap_document", process)
    fetcher = MagicMock()
    robots = MagicMock()

    process_sitemap_job(
        9,
        database,
        fetcher_factory=lambda max_bytes: fetcher if max_bytes == 2048 else None,
        robots=robots,
        crawl_policy=policy,
        limiter=limiter,
    )

    assert policy.urls == [document.url]
    assert limiter.urls == [document.url]
    assert process.call_args.kwargs["fetcher"] is fetcher
    assert process.call_args.kwargs["robots"] is robots


def test_process_sitemap_job_skips_deleted_document(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = MagicMock()
    repository.get_document.return_value = None
    monkeypatch.setattr("src.workers.sitemap_worker.ensure_sitemap_schema", lambda _db: None)
    monkeypatch.setattr(
        "src.workers.sitemap_worker.build_sitemap_repository", lambda _db: repository
    )

    result = process_sitemap_job(99, MagicMock())

    assert result.skipped is True


def test_process_sitemap_job_reports_missing_config(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = MagicMock()
    repository.get_document.return_value = MagicMock(crawl_id=4)
    repository.get_config.return_value = None
    monkeypatch.setattr("src.workers.sitemap_worker.ensure_sitemap_schema", lambda _db: None)
    monkeypatch.setattr(
        "src.workers.sitemap_worker.build_sitemap_repository", lambda _db: repository
    )

    result = process_sitemap_job(9, MagicMock())

    assert result.failed is True


def test_worker_factories_use_runtime_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    database = MagicMock()
    database_factory = MagicMock(return_value=database)
    policy = MagicMock()
    policy_factory = MagicMock(return_value=policy)
    fetcher_factory = MagicMock(return_value=MagicMock(spec=SitemapFetcher))
    monkeypatch.setattr(
        "src.workers.sitemap_worker.DatabaseFactory.from_settings", database_factory
    )
    monkeypatch.setattr("src.workers.sitemap_worker.PublicNetworkPolicy", policy_factory)
    monkeypatch.setattr("src.workers.sitemap_worker.SitemapFetcher", fetcher_factory)

    assert get_database() is database
    get_sitemap_fetcher(4096)

    database_factory.assert_called_once()
    fetcher_factory.assert_called_once_with(
        network_policy=policy,
        timeout=10.0,
        max_bytes=4096,
    )


def test_process_message_parses_job_closes_database_and_never_requeues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = MagicMock()
    process = MagicMock()
    monkeypatch.setattr("src.workers.sitemap_worker.get_database", lambda: database)
    monkeypatch.setattr("src.workers.sitemap_worker.process_sitemap_job", process)
    payload = sitemap_job_payload(
        event_id=1,
        document_id=9,
        crawl_id=4,
        url="https://example.com/sitemap.xml",
    )
    message = FakeMessage(payload.encode())

    asyncio.run(process_message(message))  # type: ignore[arg-type]

    process.assert_called_once()
    assert process.call_args.args[:2] == (9, database)
    assert message.requeue is False
    database.close.assert_called_once_with()


def test_process_message_rejects_invalid_envelope_before_opening_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_database = MagicMock()
    monkeypatch.setattr("src.workers.sitemap_worker.get_database", get_database)

    with pytest.raises(ValueError, match="sitemap dispatch envelope"):
        asyncio.run(process_message(FakeMessage(b"not-json")))  # type: ignore[arg-type]

    get_database.assert_not_called()


def test_run_worker_consumes_durable_sitemap_queue_with_bounded_prefetch() -> None:
    connection = MagicMock()
    channel = MagicMock()
    queue = MagicMock()
    connection.channel = AsyncMock(return_value=channel)
    connection.close = AsyncMock()
    channel.set_qos = AsyncMock()
    channel.declare_queue = AsyncMock(return_value=queue)
    queue.consume = AsyncMock()

    async def stop_immediately() -> None:
        return None

    asyncio.run(run_worker(connection, stop=stop_immediately()))

    channel.set_qos.assert_awaited_once_with(prefetch_count=1)
    channel.declare_queue.assert_awaited_once_with("sitemap_queue", durable=True)
    queue.consume.assert_awaited_once_with(process_message)
    connection.close.assert_awaited_once_with()


def test_run_worker_waits_until_cancelled_without_stop_signal() -> None:
    connection = MagicMock()
    channel = MagicMock()
    queue = MagicMock()
    connection.channel = AsyncMock(return_value=channel)
    connection.close = AsyncMock()
    channel.set_qos = AsyncMock()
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
