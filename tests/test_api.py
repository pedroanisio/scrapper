import asyncio
from collections.abc import Callable, Iterator
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes import (
    ScrapeError,
    get_database,
    get_publisher,
    scrape_page,
    validate_public_url,
)
from src.app import create_app


class FakeDatabase:
    def __init__(self) -> None:
        self.store_result: int | None = 7
        self.rows = [(7, "https://example.com/", "<p>Hello</p>", object(), 12, "hash")]
        self.text_by_url: str | None = "Hello"
        self.text_by_id: str | None = "Hello"
        self.url_by_id: str | None = "https://example.com/"
        self.closed = False
        self.deleted_ids: list[int] = []

    def store_scrap(self, url: str, content: str) -> int | None:
        return self.store_result

    def search_scrap_by_url(self, url: str, page: int, per_page: int) -> list[tuple]:
        return self.rows

    def get_all_scraps(self, page: int, per_page: int) -> list[tuple]:
        return self.rows

    def count_scraps(self, url_contains: str | None = None) -> int:
        return 23

    def get_text_content_by_url(self, url: str) -> str | None:
        return self.text_by_url

    def get_extracted_text(self, content_id: int) -> str | None:
        return self.text_by_id

    def get_scrap_url(self, content_id: int) -> str | None:
        return self.url_by_id

    def close(self) -> None:
        self.closed = True

    def delete_scrap(self, content_id: int) -> bool:
        self.deleted_ids.append(content_id)
        return True


class FakePublisher:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.messages: list[tuple[str, str]] = []
        self.closed = False

    async def publish_message(self, queue: str, message: str) -> None:
        if self.fail:
            raise RuntimeError("queue unavailable")
        self.messages.append((queue, message))

    async def close(self) -> None:
        self.closed = True


class ASGIClient:
    def __init__(self, app: FastAPI) -> None:
        self.app = app

    def request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(send())

    def get(self, path: str, **kwargs: object) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: object) -> httpx.Response:
        return self.request("POST", path, **kwargs)


@pytest.fixture
def api(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[ASGIClient, FakeDatabase, FakePublisher]]:
    database = FakeDatabase()
    publisher = FakePublisher()
    app = create_app()

    async def override_database() -> FakeDatabase:
        return database

    async def override_publisher() -> FakePublisher:
        return publisher

    async def call_directly(function: Callable[..., object], *args: object) -> object:
        return function(*args)

    app.dependency_overrides[get_database] = override_database
    app.dependency_overrides[get_publisher] = override_publisher
    monkeypatch.setattr("src.api.routes.run_in_threadpool", call_directly)
    monkeypatch.setattr("src.api.routes.scrape_page", lambda _url: "<p>Hello</p>")
    yield ASGIClient(app), database, publisher


def test_scrape_persists_content_and_enqueues_extraction(api: tuple) -> None:
    client, _database, publisher = api

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 201
    assert response.json() == {
        "content_id": 7,
        "url": "https://example.com/",
        "content": "<p>Hello</p>",
    }
    assert publisher.messages == [("scrape_queue", "7")]
    assert publisher.closed is True


def test_scrape_duplicate_returns_conflict(api: tuple) -> None:
    client, database, _publisher = api
    database.store_result = None

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 409
    assert response.json()["detail"] == "Content already exists"


def test_scrape_queue_failure_returns_service_unavailable(
    api: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, database, _publisher = api
    failing = FakePublisher(fail=True)

    async def override_failing_publisher() -> FakePublisher:
        return failing

    client.app.dependency_overrides[get_publisher] = override_failing_publisher

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 503
    assert failing.closed is True
    assert database.deleted_ids == [7]


def test_scrape_render_failure_returns_bad_gateway(
    api: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _database, _publisher = api

    def fail(_url: str) -> str:
        raise ScrapeError("Page navigation failed")

    monkeypatch.setattr("src.api.routes.scrape_page", fail)

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 502
    assert response.json()["detail"] == "Page navigation failed"


def test_scrape_page_orchestrates_browser_navigation_and_extraction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MagicMock()
    browser = MagicMock()
    browser.__enter__.return_value = driver
    navigator = MagicMock()
    navigator.navigate.return_value = True
    extractor = MagicMock()
    extractor.get_content.return_value = "<main>Captured</main>"
    monkeypatch.setattr("src.api.routes.Browser", MagicMock(return_value=browser))
    monkeypatch.setattr("src.api.routes.Navigator", MagicMock(return_value=navigator))
    monkeypatch.setattr("src.api.routes.ContentExtractor", MagicMock(return_value=extractor))
    monkeypatch.setattr("src.api.routes.validate_public_url", lambda _url: None)

    assert scrape_page("https://example.com") == "<main>Captured</main>"

    navigator.navigate.return_value = False
    with pytest.raises(ScrapeError, match="navigation"):
        scrape_page("https://example.com")

    navigator.navigate.return_value = True
    extractor.get_content.return_value = ""
    with pytest.raises(ScrapeError, match="empty"):
        scrape_page("https://example.com")


def test_validate_public_url_rejects_private_destinations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_result = [(2, 1, 6, "", ("127.0.0.1", 0))]
    monkeypatch.setattr(
        "src.api.routes.socket.getaddrinfo", lambda *_args, **_kwargs: private_result
    )

    with pytest.raises(ScrapeError, match="public"):
        validate_public_url("http://localhost/internal")


def test_validate_public_url_accepts_public_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    public_result = [(2, 1, 6, "", ("93.184.216.34", 0))]
    monkeypatch.setattr(
        "src.api.routes.socket.getaddrinfo", lambda *_args, **_kwargs: public_result
    )

    validate_public_url("https://example.com")


def test_get_publisher_uses_configured_broker() -> None:
    publisher = get_publisher()

    assert publisher.url.startswith("amqp://")


def test_search_reports_full_match_count_not_page_length(api: tuple) -> None:
    client, _database, _publisher = api

    response = client.get("/api/search", params={"url": "example", "page": 2, "per_page": 1})

    assert response.status_code == 200
    assert response.json()["total"] == 23
    assert response.json()["page"] == 2
    assert len(response.json()["scraps"]) == 1


def test_search_without_filter_returns_all_scraps(api: tuple) -> None:
    client, _database, _publisher = api

    response = client.get("/api/search")

    assert response.status_code == 200
    assert response.json()["total"] == 23


def test_text_content_can_be_looked_up_by_url_or_id(api: tuple) -> None:
    client, _database, _publisher = api

    by_url = client.get("/api/text-content", params={"url": "https://example.com/"})
    by_id = client.get("/api/text-content", params={"content_id": 7})

    assert by_url.status_code == 200
    assert by_url.json() == {"url": "https://example.com/", "text_content": "Hello"}
    assert by_id.status_code == 200
    assert by_id.json() == by_url.json()


def test_text_content_validates_selector_and_preserves_not_found(api: tuple) -> None:
    client, database, _publisher = api

    assert client.get("/api/text-content").status_code == 400
    database.text_by_url = None
    response = client.get("/api/text-content", params={"url": "https://missing.test/"})

    assert response.status_code == 404
    assert response.json()["detail"] == "Text content not found"


def test_database_dependency_closes_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    database = MagicMock()
    monkeypatch.setattr("src.api.routes.DatabaseFactory.from_settings", lambda _settings: database)
    dependency = get_database()

    assert next(dependency) is database
    with pytest.raises(StopIteration):
        next(dependency)
    database.close.assert_called_once_with()
