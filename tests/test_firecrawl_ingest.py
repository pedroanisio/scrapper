"""Tests for Firecrawl webhook ingestion.

The win conditions are the ones Option A exists to guarantee: a signed delivery
carrying HTML lands as a durable, extractable capture; that capture is marked
externally sourced so it never passes for a policy-validated one; and every way a
delivery can be untrustworthy — unsigned, wrongly signed, oversized, non-public,
HTML-less — stores nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import Callable, Iterator

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from src.api import ingest_routes
from src.api.ingest_routes import router as ingest_router
from src.api.routes import get_database
from src.config import settings
from src.db.ingest_repositories import ensure_ingest_schema
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState

SECRET = "test-shared-secret"
PAGE_URL = "https://www.example.com/article"
HTML = "<html><head><title>An article</title></head><body><p>Body text.</p></body></html>"


class ASGIClient:
    """Synchronous facade over HTTPX's in-loop ASGI transport."""

    def __init__(self, application: FastAPI) -> None:
        self.application = application

    def post(self, path: str, **kwargs: object) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.application)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request("POST", path, **kwargs)

        return asyncio.run(send())


def sign(body: bytes, secret: str = SECRET) -> str:
    """Return the header Firecrawl would send for ``body``."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def page_payload(
    *,
    url: str = PAGE_URL,
    html: str | None = HTML,
    job_id: str = "job-abc",
    event: str = "crawl.page",
) -> bytes:
    """Build a ``crawl.page`` delivery body as Firecrawl serializes it."""
    document: dict[str, object] = {
        "metadata": {"sourceURL": url, "title": "An article", "statusCode": 200}
    }
    if html is not None:
        document["rawHtml"] = html
    payload = {"success": True, "type": event, "id": job_id, "data": [document]}
    return json.dumps(payload).encode()


@pytest.fixture
def database(new_database: Callable[[], PostgresDB]) -> Iterator[PostgresDB]:
    db = new_database()
    ensure_ingest_schema(db)
    yield db
    db.close()


@pytest.fixture
def client(database: PostgresDB, monkeypatch: pytest.MonkeyPatch) -> Iterator[ASGIClient]:
    monkeypatch.setattr(settings, "firecrawl_ingest_secret", SecretStr(SECRET))

    application = FastAPI()
    application.include_router(ingest_router, prefix="/api")
    repository = ingest_routes.build_ingest_repository(database)

    async def inline(function: object, *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)  # type: ignore[operator]

    async def override_database() -> PostgresDB:
        return database

    async def override_repository() -> object:
        return repository

    monkeypatch.setattr(ingest_routes, "run_in_threadpool", inline)
    application.dependency_overrides[get_database] = override_database
    application.dependency_overrides[ingest_routes.get_ingest_repository] = override_repository
    yield ASGIClient(application)


class TestSignedDelivery:
    def test_stores_the_page_as_an_extractable_capture(
        self, client: ASGIClient, database: PostgresDB
    ) -> None:
        body = page_payload()
        response = client.post(
            "/api/ingest/firecrawl", content=body, headers={"X-Firecrawl-Signature": sign(body)}
        )

        assert response.status_code == 202
        accepted = response.json()["accepted"]
        assert len(accepted) == 1
        assert accepted[0]["disposition"] == "ingested"

        capture = database.get_capture(accepted[0]["capture_id"])
        assert capture is not None
        # CAPTURED is what makes the extraction worker pick this up, which is the
        # whole point of routing through the same boundary a native capture uses.
        assert capture.state is CaptureState.CAPTURED
        assert capture.scrap_id is not None

    def test_marks_the_capture_as_externally_sourced(
        self, client: ASGIClient, database: PostgresDB
    ) -> None:
        body = page_payload()
        response = client.post(
            "/api/ingest/firecrawl", content=body, headers={"X-Firecrawl-Signature": sign(body)}
        )
        capture_id = response.json()["accepted"][0]["capture_id"]

        provenance = ingest_routes.build_ingest_repository(database).get(capture_id)
        assert provenance is not None, "an ingested capture must never look native"
        assert provenance.source == "firecrawl"
        assert provenance.source_job_id == "job-abc"

    def test_redelivery_of_the_same_page_is_idempotent(self, client: ASGIClient) -> None:
        body = page_payload()
        headers = {"X-Firecrawl-Signature": sign(body)}

        first = client.post("/api/ingest/firecrawl", content=body, headers=headers)
        second = client.post("/api/ingest/firecrawl", content=body, headers=headers)

        assert first.json()["accepted"][0]["disposition"] == "ingested"
        replay = second.json()["accepted"][0]
        assert replay["disposition"] == "replayed"
        assert replay["capture_id"] == first.json()["accepted"][0]["capture_id"]

    def test_unchanged_content_redelivered_under_a_new_job_is_not_stored_twice(
        self, client: ASGIClient, database: PostgresDB
    ) -> None:
        # A later crawl of an unchanged page: the idempotency key differs, so this
        # reaches the content store and is rejected there by (url, hash).
        first_body = page_payload(job_id="job-one")
        client.post(
            "/api/ingest/firecrawl",
            content=first_body,
            headers={"X-Firecrawl-Signature": sign(first_body)},
        )
        second_body = page_payload(job_id="job-two")
        response = client.post(
            "/api/ingest/firecrawl",
            content=second_body,
            headers={"X-Firecrawl-Signature": sign(second_body)},
        )

        accepted = response.json()["accepted"][0]
        assert accepted["disposition"] == "duplicate"
        capture = database.get_capture(accepted["capture_id"])
        assert capture is not None
        # The duplicate is recorded as a failed capture rather than a second copy
        # of the document, matching how a native re-capture of unchanged content
        # is handled.
        assert capture.state is CaptureState.FAILED
        assert capture.error_code == "duplicate_content"

    def test_lifecycle_events_are_acknowledged_without_storing(
        self, client: ASGIClient, database: PostgresDB
    ) -> None:
        body = json.dumps({"success": True, "type": "crawl.completed", "id": "job-abc"}).encode()
        response = client.post(
            "/api/ingest/firecrawl", content=body, headers={"X-Firecrawl-Signature": sign(body)}
        )

        assert response.status_code == 202
        assert response.json()["accepted"] == []


class TestRejectedDelivery:
    def test_unsigned_delivery_is_unauthorized(self, client: ASGIClient) -> None:
        response = client.post("/api/ingest/firecrawl", content=page_payload())
        assert response.status_code == 401

    def test_wrong_signature_is_unauthorized(self, client: ASGIClient) -> None:
        body = page_payload()
        response = client.post(
            "/api/ingest/firecrawl",
            content=body,
            headers={"X-Firecrawl-Signature": sign(body, "not-the-secret")},
        )
        assert response.status_code == 401

    def test_tampered_body_is_unauthorized(self, client: ASGIClient) -> None:
        signature = sign(page_payload())
        tampered = page_payload(url="https://www.evil.test/inject")
        response = client.post(
            "/api/ingest/firecrawl",
            content=tampered,
            headers={"X-Firecrawl-Signature": signature},
        )
        assert response.status_code == 401

    def test_endpoint_is_absent_when_no_secret_is_configured(
        self, client: ASGIClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "firecrawl_ingest_secret", SecretStr(""))
        body = page_payload()
        response = client.post(
            "/api/ingest/firecrawl", content=body, headers={"X-Firecrawl-Signature": sign(body)}
        )
        assert response.status_code == 404

    def test_oversized_body_is_refused(
        self, client: ASGIClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "firecrawl_ingest_max_bytes", 1024)
        body = page_payload(html="<html><body>" + ("x" * 4096) + "</body></html>")
        response = client.post(
            "/api/ingest/firecrawl", content=body, headers={"X-Firecrawl-Signature": sign(body)}
        )
        assert response.status_code == 413


class TestSkippedPages:
    def test_page_without_html_is_skipped(self, client: ASGIClient, database: PostgresDB) -> None:
        # A markdown-only crawl: nothing here for extractors to read.
        body = page_payload(html=None)
        response = client.post(
            "/api/ingest/firecrawl", content=body, headers={"X-Firecrawl-Signature": sign(body)}
        )

        assert response.status_code == 202
        assert response.json()["accepted"] == []
        assert response.json()["skipped"] == 1

    def test_non_public_url_is_skipped(self, client: ASGIClient) -> None:
        # A signed webhook must not be able to write internal-network content
        # into the corpus.
        body = page_payload(url="http://127.0.0.1:8080/admin")
        response = client.post(
            "/api/ingest/firecrawl", content=body, headers={"X-Firecrawl-Signature": sign(body)}
        )

        assert response.status_code == 202
        assert response.json()["accepted"] == []
        assert response.json()["skipped"] == 1
