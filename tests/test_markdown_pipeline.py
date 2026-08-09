"""Markdown flows from extraction through storage to every read surface.

The converter is tested in ``test_markdown.py``; this file pins the wiring —
that extraction writes markdown, that a page captured before the feature can be
backfilled, and that a caller can ask for markdown from REST, MCP and the admin
without it silently degrading to the flat text.
"""

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from flask.testing import FlaskClient

from src.db.markdown_repositories import build_markdown_repository
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState
from src.services.capture import CaptureObservation, CaptureOutcome
from src.workers.scrape_worker import backfill_markdown, process_content

DOCUMENT = """
<html><body>
  <nav><a href="/">Home</a></nav>
  <main>
    <h1>Capture API</h1>
    <p>Submit a URL.</p>
    <h2>Parameters</h2>
    <ul><li><code>url</code></li></ul>
  </main>
</body></html>
"""


@pytest.fixture
def api_client(
    new_database: Callable[[], PostgresDB], monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """Mount the capture router over this test's schema."""
    from fastapi import FastAPI

    import src.api.routes as routes
    from src.api.routes import get_database, router

    database = new_database()
    application = FastAPI()
    application.include_router(router, prefix="/api")

    async def inline(function: object, *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)  # type: ignore[operator]

    async def override() -> PostgresDB:
        return database

    monkeypatch.setattr(routes, "run_in_threadpool", inline)
    application.dependency_overrides[get_database] = override
    yield TestClient(application)
    database.close()


@pytest.fixture
def client(new_database: Callable[[], PostgresDB]) -> FlaskClient:
    """Admin test client bound to this test's schema."""
    import src.admin.app as admin_module

    application = admin_module.create_app()
    application.config.update(TESTING=True, DB_PROVIDER=new_database)
    return application.test_client()


def _capture(database: PostgresDB, url: str, html: str = DOCUMENT) -> int:
    """Store one captured page and return its content id."""
    capture, _ = database.enqueue_capture(url)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = database.complete_capture(
        capture.id,
        CaptureObservation(
            requested_url=url,
            final_url=url,
            title="Capture API",
            content=html,
            outcome=CaptureOutcome.CAPTURED,
            elapsed_seconds=0.1,
        ),
    )
    assert stored is not None
    return stored.content_id


class TestExtractionWritesMarkdown:
    def test_processing_a_capture_stores_both_representations(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/a")

        assert process_content(content_id, database) is True

        text = database.get_extracted_text(content_id)
        markdown = build_markdown_repository(database).get(content_id)
        database.close()
        # The flat text is retained: it is what substring search uses.
        assert text is not None and "Capture API" in text
        assert markdown is not None
        assert markdown.startswith("# Capture API")
        assert "## Parameters" in markdown
        assert "- `url`" in markdown

    def test_markdown_drops_the_navigation_the_flat_text_keeps(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/nav")

        process_content(content_id, database)

        markdown = build_markdown_repository(database).get(content_id)
        database.close()
        assert markdown is not None and "Home" not in markdown

    def test_a_conversion_failure_never_fails_the_extraction(
        self, new_database: Callable[[], PostgresDB], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Markdown is an enrichment; text extraction is the contract."""
        database = new_database()
        content_id = _capture(database, "https://md.test/boom")

        def explode(_html: str) -> str:
            raise RuntimeError("converter blew up")

        monkeypatch.setattr("src.workers.scrape_worker.html_to_markdown", explode)

        assert process_content(content_id, database) is True

        capture = database.get_capture_for_scrap(content_id)
        text = database.get_extracted_text(content_id)
        markdown = build_markdown_repository(database).get(content_id)
        database.close()
        assert capture is not None and capture.state is CaptureState.READY
        assert text is not None and "Capture API" in text
        assert markdown is None, "a failed conversion must leave the column unset, not empty"


class TestBackfill:
    """7,643 pages already exist with text and no markdown."""

    def test_backfill_converts_rows_that_have_no_markdown(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        first = _capture(database, "https://md.test/back/1")
        second = _capture(database, "https://md.test/back/2")
        for content_id in (first, second):
            database.store_extracted_text(content_id, "legacy flat text")

        converted = backfill_markdown(database, limit=10)

        assert converted == 2
        assert (build_markdown_repository(database).get(first) or "").startswith("# Capture API")
        database.close()

    def test_backfill_is_resumable_and_skips_finished_rows(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        for index in range(3):
            content_id = _capture(database, f"https://md.test/resume/{index}")
            database.store_extracted_text(content_id, "legacy")

        first_pass = backfill_markdown(database, limit=2)
        second_pass = backfill_markdown(database, limit=10)
        third_pass = backfill_markdown(database, limit=10)

        database.close()
        # A resumable backfill converges: the run after the last row does nothing.
        assert (first_pass, second_pass, third_pass) == (2, 1, 0)

    def test_backfill_leaves_an_already_converted_row_alone(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/done")
        database.store_extracted_text(content_id, "text")
        build_markdown_repository(database).store(content_id, "# Hand written")

        assert backfill_markdown(database, limit=10) == 0

        assert build_markdown_repository(database).get(content_id) == "# Hand written"
        database.close()

    def test_backfill_reports_zero_on_an_empty_corpus(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()

        assert backfill_markdown(database, limit=10) == 0
        database.close()


class TestReadSurfaces:
    """Markdown is worthless if no caller can ask for it."""

    def test_rest_returns_markdown_when_requested(
        self, api_client: TestClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/rest")
        process_content(content_id, database)
        database.close()

        response = api_client.get(f"/api/text-content?content_id={content_id}&format=markdown")

        assert response.status_code == 200
        body = response.json()
        assert body["format"] == "markdown"
        assert body["text_content"].startswith("# Capture API")

    def test_rest_defaults_to_the_flat_text(
        self, api_client: TestClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/default")
        process_content(content_id, database)
        database.close()

        response = api_client.get(f"/api/text-content?content_id={content_id}")

        body = response.json()
        assert body["format"] == "text"
        assert not body["text_content"].startswith("#")

    def test_rest_reports_when_markdown_was_never_generated(
        self, api_client: TestClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/missing")
        database.store_extracted_text(content_id, "legacy text only")
        database.close()

        response = api_client.get(f"/api/text-content?content_id={content_id}&format=markdown")

        # Silently serving flat text as markdown would corrupt a chunker's input.
        assert response.status_code == 404

    def test_rest_serves_markdown_by_url_too(
        self, api_client: TestClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/by-url")
        process_content(content_id, database)
        database.close()

        response = api_client.get("/api/text-content?url=https://md.test/by-url&format=markdown")

        assert response.status_code == 200
        assert response.json()["text_content"].startswith("# Capture API")

    def test_admin_offers_a_markdown_download(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/admin")
        process_content(content_id, database)
        database.close()

        response = client.get(f"/scraps/{content_id}/download/markdown")

        assert response.status_code == 200
        assert "text/markdown" in response.headers["Content-Type"]
        assert response.data.decode().startswith("# Capture API")

    def test_admin_markdown_download_is_404_without_markdown(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/admin-missing")
        database.store_extracted_text(content_id, "legacy")
        database.close()

        assert client.get(f"/scraps/{content_id}/download/markdown").status_code == 404


class TestMcpSurface:
    def test_get_text_content_can_return_markdown(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        import asyncio

        from src.mcp_server.server import build_server

        database = new_database()
        content_id = _capture(database, "https://md.test/mcp")
        process_content(content_id, database)
        database.close()

        tools = asyncio.run(build_server().list_tools())
        text_tool = next(tool for tool in tools if tool.name == "get_text_content")

        # The agent-facing contract has to advertise the option or no agent
        # will ever ask for it.
        assert "format" in text_tool.inputSchema["properties"]


class TestBackfillProgress:
    """An operator running a multi-thousand-page backfill needs a remaining count."""

    def test_the_remaining_count_falls_as_the_backfill_runs(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        for index in range(3):
            content_id = _capture(database, f"https://md.test/count/{index}")
            database.store_extracted_text(content_id, "legacy")
        repository = build_markdown_repository(database)

        before = repository.count_unconverted()
        backfill_markdown(database, limit=2)
        after = repository.count_unconverted()

        database.close()
        assert (before, after) == (3, 1)

    def test_the_remaining_count_is_zero_on_an_empty_corpus(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()

        assert build_markdown_repository(database).count_unconverted() == 0
        database.close()

    def test_markdown_is_unavailable_for_a_capture_that_does_not_exist(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        repository = build_markdown_repository(database)

        assert repository.get(999_999) is None
        assert repository.get_by_url("https://never.captured/") is None
        database.close()

    def test_storing_markdown_for_an_unextracted_capture_is_a_no_op(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        """Text is the contract: markdown must never invent an extraction row."""
        database = new_database()
        capture, _ = database.enqueue_capture("https://md.test/no-extraction")
        repository = build_markdown_repository(database)

        repository.store(capture.id, "# orphan")

        assert repository.get(capture.id) is None
        database.close()

    def test_markdown_is_read_back_for_the_most_recent_capture_of_a_url(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _capture(database, "https://md.test/latest")
        process_content(content_id, database)

        markdown = build_markdown_repository(database).get_by_url("https://md.test/latest")

        database.close()
        assert markdown is not None and markdown.startswith("# Capture API")
