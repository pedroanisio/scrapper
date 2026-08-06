import asyncio
import hashlib
from collections.abc import Callable, Iterator
from dataclasses import replace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes import (
    ScrapeError,
    get_capture_gateway,
    get_database,
    validate_public_url,
)
from src.app import create_app
from src.domain.capture_job import CaptureRecord, CaptureState, StoredCapture
from src.services.capture import CaptureObservation, CaptureOutcome


class FakeDatabase:
    def __init__(self) -> None:
        self.store_result: int | None = 7
        self.rows = [(7, "https://example.com/", "<p>Hello</p>", object(), 12, "hash")]
        self.text_by_url: str | None = "Hello"
        self.text_by_id: str | None = "Hello"
        self.url_by_id: str | None = "https://example.com/"
        self.closed = False
        self.deleted_ids: list[int] = []
        self.stored: list[tuple[str, str]] = []
        self.capture: CaptureRecord | None = None
        self.transitions: list[CaptureState] = []
        self.gateway = MagicMock()

    def store_scrap(self, url: str, content: str) -> int | None:
        self.stored.append((url, content))
        return self.store_result

    def create_capture(self, requested_url: str) -> CaptureRecord:
        self.capture = CaptureRecord(
            id=3,
            requested_url=requested_url,
            final_url=None,
            state=CaptureState.QUEUED,
            outcome=None,
            title="",
            elapsed_seconds=0,
            content_sha256=None,
            error_code=None,
            message=None,
            scrap_id=None,
            created_at="2026-08-06T12:00:00+00:00",
            updated_at="2026-08-06T12:00:00+00:00",
        )
        self.transitions = [CaptureState.QUEUED]
        return self.capture

    def transition_capture(
        self, capture_id: int, state: CaptureState, **fields: object
    ) -> CaptureRecord:
        assert self.capture is not None and self.capture.id == capture_id
        values = {key: value for key, value in fields.items() if value is not None}
        self.capture = replace(self.capture, state=state, **values)
        self.transitions.append(state)
        return self.capture

    def complete_capture(
        self, capture_id: int, observation: CaptureObservation
    ) -> StoredCapture | None:
        assert self.capture is not None and self.capture.id == capture_id
        assert observation.content is not None
        self.stored.append((observation.requested_url, observation.content))
        if self.store_result is None:
            return None
        self.capture = replace(
            self.capture,
            final_url=observation.final_url,
            state=CaptureState.CAPTURED,
            outcome=observation.outcome,
            title=observation.title,
            elapsed_seconds=observation.elapsed_seconds,
            content_sha256=observation.content_sha256,
            scrap_id=self.store_result,
        )
        self.transitions.append(CaptureState.CAPTURED)
        return StoredCapture(content_id=self.store_result, outbox_event_id=11)

    def get_capture(self, capture_id: int) -> CaptureRecord | None:
        if self.capture is not None and self.capture.id == capture_id:
            return self.capture
        return None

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


def captured_observation(url: str = "https://example.com/") -> CaptureObservation:
    content = "<p>Hello</p>"
    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=url,
        final_url=url,
        title="Example",
        elapsed_seconds=0.25,
        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
        content=content,
    )


@pytest.fixture
def api(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[ASGIClient, FakeDatabase]]:
    database = FakeDatabase()
    database.gateway.capture.side_effect = captured_observation
    app = create_app()

    async def override_database() -> FakeDatabase:
        return database

    async def call_directly(
        function: Callable[..., object], *args: object, **kwargs: object
    ) -> object:
        return function(*args, **kwargs)

    async def override_capture_gateway() -> MagicMock:
        return database.gateway

    app.dependency_overrides[get_database] = override_database
    app.dependency_overrides[get_capture_gateway] = override_capture_gateway
    monkeypatch.setattr("src.api.routes.run_in_threadpool", call_directly)
    yield ASGIClient(app), database


def test_scrape_persists_content_and_enqueues_extraction(api: tuple) -> None:
    client, database = api

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 201
    assert response.json() == {
        "content_id": 7,
        "capture_id": 3,
        "state": "captured",
        "url": "https://example.com/",
        "content": "<p>Hello</p>",
        "unresolved_resources": [],
        "capture": {
            "outcome": "captured",
            "capture_id": 3,
            "state": "captured",
            "content_id": 7,
            "requested_url": "https://example.com/",
            "final_url": "https://example.com/",
            "title": "Example",
            "elapsed_seconds": 0.25,
            "content_sha256": hashlib.sha256(b"<p>Hello</p>").hexdigest(),
        },
    }
    assert database.transitions == [
        CaptureState.QUEUED,
        CaptureState.NAVIGATING,
        CaptureState.CAPTURED,
    ]


def test_scrape_duplicate_returns_conflict(api: tuple) -> None:
    client, database = api
    database.store_result = None

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 409
    assert response.json()["detail"] == "Content already exists"
    assert database.capture is not None
    assert database.capture.state is CaptureState.FAILED
    assert database.capture.error_code == "duplicate_content"


def test_scrape_commits_without_contacting_the_broker(api: tuple) -> None:
    client, database = api

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 201
    assert database.deleted_ids == []
    assert database.capture is not None
    assert database.capture.state is CaptureState.CAPTURED


@pytest.mark.parametrize(
    ("outcome", "status_code", "error_code"),
    [
        (CaptureOutcome.CHALLENGE_DETECTED, 502, "challenge_detected"),
        (CaptureOutcome.DEADLINE_EXCEEDED, 504, "capture_deadline_exceeded"),
        (CaptureOutcome.BLOCKED_BY_POLICY, 400, "unsafe_redirect"),
        (CaptureOutcome.NAVIGATION_FAILED, 502, "navigation_failed"),
        (CaptureOutcome.CAPTURE_FAILED, 502, "capture_failed"),
    ],
)
def test_scrape_capture_failures_are_typed_and_never_persisted_or_queued(
    api: tuple,
    monkeypatch: pytest.MonkeyPatch,
    outcome: CaptureOutcome,
    status_code: int,
    error_code: str,
) -> None:
    client, database = api
    observation = CaptureObservation(
        outcome=outcome,
        requested_url="https://example.com/",
        final_url=(
            "http://127.0.0.1/admin" if outcome is CaptureOutcome.BLOCKED_BY_POLICY else None
        ),
        elapsed_seconds=1.5,
        error_code=error_code,
        message="Capture did not produce an accepted page.",
    )
    database.gateway.capture.return_value = observation
    database.gateway.capture.side_effect = None

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == status_code
    assert response.json()["detail"]["outcome"] == outcome
    assert response.json()["detail"]["error_code"] == error_code
    assert response.json()["detail"]["capture_id"] == 3
    expected_state = (
        CaptureState.CHALLENGE
        if outcome is CaptureOutcome.CHALLENGE_DETECTED
        else CaptureState.FAILED
    )
    assert response.json()["detail"]["state"] == expected_state
    assert database.transitions == [CaptureState.QUEUED, CaptureState.NAVIGATING, expected_state]
    assert database.stored == []


def test_capture_status_exposes_current_state_and_sanitized_evidence(api: tuple) -> None:
    client, _database = api
    created = client.post("/api/scrape", json={"url": "https://example.com"})

    response = client.get(f"/api/captures/{created.json()['capture_id']}")

    assert response.status_code == 200
    assert response.json()["capture_id"] == 3
    assert response.json()["state"] == "captured"
    assert response.json()["content_id"] == 7
    assert response.json()["outcome"] == "captured"
    assert client.get("/api/captures/999").status_code == 404


def test_validate_public_url_rejects_private_destinations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_result = [(2, 1, 6, "", ("127.0.0.1", 0))]
    monkeypatch.setattr(
        "src.services.network_policy.socket.getaddrinfo",
        lambda *_args, **_kwargs: private_result,
    )

    with pytest.raises(ScrapeError, match="public"):
        validate_public_url("http://localhost/internal")


def test_validate_public_url_accepts_public_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    public_result = [(2, 1, 6, "", ("93.184.216.34", 0))]
    monkeypatch.setattr(
        "src.services.network_policy.socket.getaddrinfo",
        lambda *_args, **_kwargs: public_result,
    )

    validate_public_url("https://example.com")


def test_openapi_documents_typed_capture_success_and_failure_outcomes(api: tuple) -> None:
    client, _database = api

    schema = client.get("/openapi.json").json()
    scrape = schema["paths"]["/api/scrape"]["post"]

    success_schema = scrape["responses"]["201"]["content"]["application/json"]["schema"]
    assert success_schema["$ref"].endswith("/ScrapeResponse")
    for status_code in ("400", "502", "504"):
        assert scrape["responses"][status_code]["content"]["application/json"]["schema"]

    conflict_schema = scrape["responses"]["409"]["content"]["application/json"]["schema"]
    assert conflict_schema["$ref"].endswith("/MessageErrorResponse")
    capture_status = schema["paths"]["/api/captures/{capture_id}"]["get"]
    assert capture_status["responses"]["200"]["content"]["application/json"]["schema"]


def test_scrape_routes_capture_through_gateway(api: tuple) -> None:
    client, database = api

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 201
    database.gateway.capture.assert_called_once_with("https://example.com/")


def test_search_reports_full_match_count_not_page_length(api: tuple) -> None:
    client, _database = api

    response = client.get("/api/search", params={"url": "example", "page": 2, "per_page": 1})

    assert response.status_code == 200
    assert response.json()["total"] == 23
    assert response.json()["page"] == 2
    assert len(response.json()["scraps"]) == 1


def test_search_without_filter_returns_all_scraps(api: tuple) -> None:
    client, _database = api

    response = client.get("/api/search")

    assert response.status_code == 200
    assert response.json()["total"] == 23


def test_text_content_can_be_looked_up_by_url_or_id(api: tuple) -> None:
    client, _database = api

    by_url = client.get("/api/text-content", params={"url": "https://example.com/"})
    by_id = client.get("/api/text-content", params={"content_id": 7})

    assert by_url.status_code == 200
    assert by_url.json() == {"url": "https://example.com/", "text_content": "Hello"}
    assert by_id.status_code == 200
    assert by_id.json() == by_url.json()


def test_text_content_validates_selector_and_preserves_not_found(api: tuple) -> None:
    client, database = api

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


def test_scrape_reports_unresolved_subresources(
    api: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dead third-party hosts surface to REST clients without failing the capture."""
    client, database = api
    dead = ("https://globo-ab.globo.com/v2/selected-alternatives",)
    database.gateway.capture.side_effect = lambda url: replace(
        captured_observation(url), unresolved_resources=dead
    )

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 201
    assert response.json()["unresolved_resources"] == list(dead)


def test_scrape_reports_an_empty_list_when_all_hosts_resolved(api: tuple) -> None:
    """The field is always present, so clients never branch on its absence."""
    client, _database = api

    response = client.post("/api/scrape", json={"url": "https://example.com"})

    assert response.status_code == 201
    assert response.json()["unresolved_resources"] == []
