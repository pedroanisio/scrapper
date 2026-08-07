"""Bounded readiness probes for the API's real blocking dependencies."""

from __future__ import annotations

import asyncio
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from src.config import Settings
from src.db.factory import DatabaseFactory
from src.services.rabbitmq import RabbitMQ

type AsyncProbe = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class ReadinessReport:
    """Aggregate health and sanitized per-dependency state."""

    ready: bool
    dependencies: dict[str, str]


async def collect_readiness(
    probes: Mapping[str, AsyncProbe], *, timeout_seconds: float = 2.0
) -> ReadinessReport:
    """Run independent probes concurrently and fail each one closed."""

    async def run(name: str, probe: AsyncProbe) -> tuple[str, str]:
        try:
            await asyncio.wait_for(probe(), timeout=timeout_seconds)
        except Exception:  # noqa: BLE001 - health output must stay sanitized
            return name, "unavailable"
        return name, "ready"

    results = await asyncio.gather(*(run(name, probe) for name, probe in probes.items()))
    dependencies = dict(results)
    return ReadinessReport(
        ready=all(status == "ready" for status in dependencies.values()),
        dependencies=dependencies,
    )


def build_readiness_probe(settings: Settings) -> Callable[[], Awaitable[ReadinessReport]]:
    """Build a lazy aggregate probe; application construction performs no I/O."""

    async def database() -> None:
        await asyncio.to_thread(DatabaseFactory.probe, settings, timeout_seconds=2.0)

    async def broker() -> None:
        publisher = RabbitMQ(settings.rabbitmq_url)
        try:
            await publisher.connect(retries=1)
        finally:
            await publisher.close()

    async def capture_service() -> None:
        if settings.capture_service_url is None:
            return

        def request() -> None:
            url = f"{str(settings.capture_service_url).rstrip('/')}/health"
            with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310 - configured URL
                if not 200 <= int(response.status) < 300:
                    raise RuntimeError("capture service is not ready")

        await asyncio.to_thread(request)

    async def check() -> ReadinessReport:
        return await collect_readiness(
            {
                "database": database,
                "broker": broker,
                "capture_service": capture_service,
            }
        )

    return check
