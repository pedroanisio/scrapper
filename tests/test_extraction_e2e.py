"""End-to-end slice: define an extractor via the API, capture a page, let the
worker process it, and read the structured records back through the API."""

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes import get_database
from src.app import create_app
from src.db.postgres_db import PostgresDB
from src.workers.scrape_worker import process_content

RULE = """
extract "article" {
  base "https://estadao.com.br/"
  field title = $("h1") | text | collapse | required
  field links = $("a") | attr("href") | absolute | all
  block tags = $("li.tag") {
    field name = @self | text | collapse
  }
}
"""

HTML = """
<html><body>
  <h1>  Deep   Story </h1>
  <a href="/a">A</a><a href="/b">B</a>
  <ul><li class="tag">politics</li><li class="tag">economy</li></ul>
</body></html>
"""

EXPECTED_RECORDS = {
    "title": "Deep Story",
    "links": ["https://estadao.com.br/a", "https://estadao.com.br/b"],
    "tags": [{"name": "politics"}, {"name": "economy"}],
}


class ASGIClient:
    def __init__(self, app: FastAPI) -> None:
        self.app = app

    def request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(send())


@pytest.fixture
def harness(
    new_database: Callable[[], PostgresDB], tmp_path: Path
) -> Iterator[tuple[ASGIClient, PostgresDB]]:
    database = new_database()
    app = create_app()

    async def override_database() -> PostgresDB:
        return database

    app.dependency_overrides[get_database] = override_database
    yield ASGIClient(app), database
    database.close()


def test_extractor_lifecycle_end_to_end(harness: tuple[ASGIClient, PostgresDB]) -> None:
    client, database = harness

    # 1. Operator defines an extractor for the domain via the API.
    created = client.request(
        "POST",
        "/api/extractors",
        json={
            "name": "estadao-article",
            "scope_kind": "domain",
            "scope_value": "estadao.com.br",
            "rule_source": RULE,
        },
    )
    assert created.status_code == 201
    extractor_id = created.json()["id"]

    # 2. A page from that domain is captured (as the capture pipeline would).
    scrap_id = database.store_scrap("https://www.estadao.com.br/politica/deep-story", HTML)
    assert scrap_id is not None

    # 3. The worker processes the capture: visible text + structured records.
    assert process_content(scrap_id, database)
    assert database.get_extracted_text(scrap_id)

    # 4. Structured records are retrievable through the API, with provenance.
    listing = client.request("GET", "/api/extractions", params={"content_id": scrap_id})
    assert listing.status_code == 200
    rows = listing.json()["results"]
    assert len(rows) == 1
    assert rows[0]["extractor_id"] == extractor_id
    assert rows[0]["records"] == EXPECTED_RECORDS
    assert rows[0]["errors"] == []
    assert rows[0]["rule_hash"]

    # 5. Dry run agrees with what the worker persisted.
    dry = client.request(
        "POST", f"/api/extractors/{extractor_id}/test", params={"content_id": scrap_id}
    )
    assert dry.status_code == 200
    assert dry.json()["records"] == EXPECTED_RECORDS

    # 6. Reprocessing (requeue semantics) is idempotent per (scrap, extractor).
    assert process_content(scrap_id, database)
    rows = client.request("GET", "/api/extractions", params={"content_id": scrap_id}).json()[
        "results"
    ]
    assert len(rows) == 1
