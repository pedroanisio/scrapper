"""Readiness aggregation reports each dependency without leaking failures."""

import asyncio

import pytest

from src.config import Settings
from src.db.factory import DatabaseFactory
from src.services.readiness import build_readiness_probe, collect_readiness


def test_collect_readiness_reports_every_dependency_ready() -> None:
    async def ready() -> None:
        return None

    report = asyncio.run(
        collect_readiness({"database": ready, "broker": ready, "capture_service": ready})
    )

    assert report.ready is True
    assert report.dependencies == {
        "database": "ready",
        "broker": "ready",
        "capture_service": "ready",
    }


def test_collect_readiness_degrades_one_dependency_without_exposing_exception() -> None:
    async def ready() -> None:
        return None

    async def unavailable() -> None:
        raise RuntimeError("secret connection string")

    report = asyncio.run(collect_readiness({"database": ready, "broker": unavailable}))

    assert report.ready is False
    assert report.dependencies == {"database": "ready", "broker": "unavailable"}


def test_runtime_readiness_uses_the_bounded_database_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[float] = []

    def database_probe(_settings: Settings, *, timeout_seconds: float) -> None:
        calls.append(timeout_seconds)

    class ReadyBroker:
        def __init__(self, _url: str) -> None:
            pass

        async def connect(self, *, retries: int) -> None:
            assert retries == 1

        async def close(self) -> None:
            return None

    monkeypatch.setattr(DatabaseFactory, "probe", database_probe)
    monkeypatch.setattr("src.services.readiness.RabbitMQ", ReadyBroker)

    report = asyncio.run(build_readiness_probe(Settings(_env_file=None))())

    assert report.ready is True
    assert calls == [2.0]
