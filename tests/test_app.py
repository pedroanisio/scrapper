import asyncio

import httpx

from src.app import create_app
from src.config import Settings


def test_create_app_exposes_metadata_and_health() -> None:
    settings = Settings(app_name="Test Scrapper", app_version="9.9.9", _env_file=None)
    app = create_app(settings)

    async def request() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/health")

    response = asyncio.run(request())

    assert app.title == "Test Scrapper"
    assert app.version == "9.9.9"
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "9.9.9"}
