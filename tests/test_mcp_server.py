"""MCP surface: every tool result is structured, cited, and marked untrusted.

The server must mirror REST semantics through the shared capture use case,
never return raw HTML from ``scrape_url`` (context-bloat guard), and attach a
provenance envelope with the untrusted-content trust label to all web-derived
text it hands to agents.
"""

import asyncio
import hashlib
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.db.factory import DatabaseFactory
from src.db.sqlite_db import SQLiteDB
from src.domain.extraction.model import ExtractorDefinition, HxlRule, ScopeKind, UrlScope
from src.mcp_server.server import TRUST_LABEL, build_server
from src.services.capture import CaptureObservation, CaptureOutcome

URL = "https://estadao.com.br/x"
HTML = "<html><h1>  A   Title </h1><p>Body</p></html>"
RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'

EXPECTED_TOOLS = {
    "scrape_url",
    "get_capture",
    "search_captures",
    "get_text_content",
    "list_extractors",
    "get_extraction_results",
    "dry_run_extractor",
}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "mcp.db"


@pytest.fixture
def gateway() -> MagicMock:
    gateway = MagicMock()
    gateway.capture.return_value = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=URL,
        final_url=URL,
        title="Example",
        elapsed_seconds=0.4,
        content_sha256=hashlib.sha256(HTML.encode()).hexdigest(),
        content=HTML,
    )
    return gateway


@pytest.fixture
def server(db_path: Path, gateway: MagicMock) -> Any:
    return build_server(
        database_provider=lambda: SQLiteDB(db_path),
        gateway_provider=lambda: gateway,
    )


def call(server: Any, tool: str, args: dict[str, Any]) -> Any:
    result = asyncio.run(server.call_tool(tool, args))
    if isinstance(result, tuple):  # (content blocks, structured output)
        return result[1]
    return result


def seed_scrap(db_path: Path, *, text: str | None = "extracted text") -> int:
    db = SQLiteDB(db_path)
    content_id = db.store_scrap(URL, HTML)
    assert content_id is not None
    if text is not None:
        db.store_extracted_text(content_id, text)
    db.close()
    return content_id


def seed_extractor(db_path: Path) -> int:
    db = SQLiteDB(db_path)
    extractors, _ = DatabaseFactory.extractor_repositories(db)
    extractor_id = extractors.add(
        ExtractorDefinition.create(
            name="estadao-article",
            scope=UrlScope(ScopeKind.DOMAIN, "estadao.com.br"),
            rule=HxlRule(RULE),
        )
    )
    db.close()
    return extractor_id


def test_server_registers_the_full_tool_surface(server: Any) -> None:
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names >= EXPECTED_TOOLS
    for tool in tools:
        assert tool.description, f"tool {tool.name} must carry a description"


def test_scrape_url_returns_metadata_and_provenance_but_never_raw_html(
    server: Any, gateway: MagicMock
) -> None:
    result = call(server, "scrape_url", {"url": URL})

    assert result["status"] == "captured"
    assert result["content_id"] is not None
    assert result["capture_id"] is not None
    assert result["state"] == "captured"
    provenance = result["provenance"]
    assert provenance["trust"] == TRUST_LABEL
    assert provenance["source_url"] == URL
    assert provenance["content_sha256"]
    assert HTML not in str(result)
    gateway.capture.assert_called_once_with(URL)


def test_scrape_url_surfaces_failure_outcomes_as_structured_results(
    db_path: Path,
) -> None:
    gateway = MagicMock()
    gateway.capture.return_value = CaptureObservation(
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        requested_url=URL,
        final_url=URL,
        title="Just a moment",
        elapsed_seconds=1.0,
        content_sha256="abc",
        error_code="challenge_detected",
        message="An anti-bot challenge blocked capture.",
    )
    server = build_server(
        database_provider=lambda: SQLiteDB(db_path),
        gateway_provider=lambda: gateway,
    )

    result = call(server, "scrape_url", {"url": URL})

    assert result["status"] == "challenge_detected"
    assert result["content_id"] is None
    assert result["error_code"] == "challenge_detected"
    assert result["state"] == "challenge"


def test_scrape_url_reports_duplicates(server: Any) -> None:
    first = call(server, "scrape_url", {"url": URL})
    second = call(server, "scrape_url", {"url": URL})

    assert first["status"] == "captured"
    assert second["status"] == "duplicate_content"
    assert second["content_id"] is None


def test_get_capture_returns_state_and_missing_raises(server: Any) -> None:
    created = call(server, "scrape_url", {"url": URL})

    found = call(server, "get_capture", {"capture_id": created["capture_id"]})
    assert found["state"] == "captured"
    assert found["requested_url"] == URL

    with pytest.raises(Exception, match="not found"):
        call(server, "get_capture", {"capture_id": 9999})


def test_search_captures_returns_summaries_without_content(server: Any, db_path: Path) -> None:
    seed_scrap(db_path)

    result = call(server, "search_captures", {"url_contains": "estadao"})

    assert result["total"] == 1
    row = result["results"][0]
    assert row["url"] == URL
    assert "content" not in row
    assert HTML not in str(result)

    empty = call(server, "search_captures", {"url_contains": "nowhere"})
    assert empty["total"] == 0 and empty["results"] == []


def test_get_text_content_wraps_text_in_untrusted_provenance_envelope(
    server: Any, db_path: Path
) -> None:
    content_id = seed_scrap(db_path)

    result = call(server, "get_text_content", {"content_id": content_id})

    assert result["text"] == "extracted text"
    assert result["url"] == URL
    assert result["total_chars"] == len("extracted text")
    assert result["truncated"] is False
    assert result["provenance"]["trust"] == TRUST_LABEL
    assert result["provenance"]["source_url"] == URL


def test_get_text_content_slices_for_context_windows(server: Any, db_path: Path) -> None:
    content_id = seed_scrap(db_path, text="0123456789")

    result = call(
        server, "get_text_content", {"content_id": content_id, "start": 2, "max_chars": 3}
    )

    assert result["text"] == "234"
    assert result["start"] == 2
    assert result["returned_chars"] == 3
    assert result["total_chars"] == 10
    assert result["truncated"] is True


def test_get_text_content_missing_raises(server: Any, db_path: Path) -> None:
    content_id = seed_scrap(db_path, text=None)

    with pytest.raises(Exception, match="not found"):
        call(server, "get_text_content", {"content_id": content_id})
    with pytest.raises(Exception, match="not found"):
        call(server, "get_text_content", {"content_id": 9999})


def test_list_extractors_reports_definitions(server: Any, db_path: Path) -> None:
    extractor_id = seed_extractor(db_path)

    result = call(server, "list_extractors", {})

    assert result["extractors"] == [
        {
            "id": extractor_id,
            "name": "estadao-article",
            "scope_kind": "domain",
            "scope_value": "estadao.com.br",
            "enabled": True,
        }
    ]


def test_dry_run_extractor_executes_without_persisting(server: Any, db_path: Path) -> None:
    extractor_id = seed_extractor(db_path)
    content_id = seed_scrap(db_path)

    result = call(
        server,
        "dry_run_extractor",
        {"extractor_id": extractor_id, "content_id": content_id},
    )

    assert result["records"] == {"title": "A Title"}
    assert result["errors"] == []
    stored = call(server, "get_extraction_results", {"content_id": content_id})
    assert stored["results"] == []


def test_get_extraction_results_returns_stored_records(server: Any, db_path: Path) -> None:
    extractor_id = seed_extractor(db_path)
    content_id = seed_scrap(db_path)
    db = SQLiteDB(db_path)
    from src.domain.extraction.model import ExtractionResult

    _, results = DatabaseFactory.extractor_repositories(db)
    results.upsert(
        ExtractionResult(
            scrap_id=content_id,
            extractor_id=extractor_id,
            rule_hash="abc123",
            records={"title": "A Title"},
            errors=[],
            dropped=0,
        )
    )
    db.close()

    result = call(server, "get_extraction_results", {"content_id": content_id})

    assert len(result["results"]) == 1
    row = result["results"][0]
    assert row["extractor_id"] == extractor_id
    assert row["records"] == {"title": "A Title"}
    assert result["provenance"]["trust"] == TRUST_LABEL


def test_scrape_url_reports_unresolved_subresources(db_path: Path) -> None:
    """Dead third-party hosts are visible to agents but do not fail the capture."""
    dead = ("https://globo-ab.globo.com/v2/selected-alternatives",)
    gateway = MagicMock()
    gateway.capture.return_value = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=URL,
        final_url=URL,
        title="Example",
        elapsed_seconds=0.4,
        content_sha256=hashlib.sha256(HTML.encode()).hexdigest(),
        content=HTML,
        unresolved_resources=dead,
    )
    server = build_server(
        database_provider=lambda: SQLiteDB(db_path),
        gateway_provider=lambda: gateway,
    )

    result = call(server, "scrape_url", {"url": URL})

    assert result["status"] == "captured"
    assert result["unresolved_resources"] == list(dead)


def test_scrape_url_omits_unresolved_list_when_everything_resolved(server: Any) -> None:
    result = call(server, "scrape_url", {"url": URL})

    assert result["unresolved_resources"] == []
