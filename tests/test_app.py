import asyncio

import httpx

from src.app import create_app
from src.config import Settings
from src.services.readiness import ReadinessReport


def test_create_app_exposes_metadata_and_health() -> None:
    settings = Settings(app_name="Test Scrapper", app_version="9.9.9", _env_file=None)

    async def ready() -> ReadinessReport:
        return ReadinessReport(
            ready=True,
            dependencies={
                "database": "ready",
                "broker": "ready",
                "capture_service": "ready",
            },
        )

    app = create_app(settings, readiness_probe=ready)

    async def request() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/health")

    response = asyncio.run(request())

    assert app.title == "Test Scrapper"
    assert app.version == "9.9.9"
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "version": "9.9.9",
        "dependencies": {
            "database": "ready",
            "broker": "ready",
            "capture_service": "ready",
        },
    }


def test_health_returns_503_with_per_dependency_status_when_not_ready() -> None:
    async def degraded() -> ReadinessReport:
        return ReadinessReport(
            ready=False,
            dependencies={
                "database": "unavailable",
                "broker": "ready",
                "capture_service": "ready",
            },
        )

    app = create_app(Settings(_env_file=None), readiness_probe=degraded)

    async def request() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/health")

    response = asyncio.run(request())

    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["dependencies"]["database"] == "unavailable"


def test_metrics_endpoint_exposes_aggregated_boundaries() -> None:
    async def ready() -> ReadinessReport:
        return ReadinessReport(ready=True, dependencies={})

    app = create_app(Settings(_env_file=None), readiness_probe=ready)

    async def request() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/metrics")

    response = asyncio.run(request())

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
