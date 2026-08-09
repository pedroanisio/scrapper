"""MCP surface: every tool result is structured, cited, and marked untrusted.

The server must mirror REST semantics through the shared capture use case,
never return raw HTML from ``scrape_url`` (context-bloat guard), and attach a
provenance envelope with the untrusted-content trust label to all web-derived
text it hands to agents.
"""

import asyncio
import hashlib
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.application.capture_use_cases import capture_and_store
from src.db.factory import DatabaseFactory
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CAPTURE_QUEUE_TOPIC, CaptureState
from src.domain.extraction.hxl import OP_ARITY, compile_rule
from src.domain.extraction.model import ExtractorDefinition, HxlRule, ScopeKind, UrlScope
from src.mcp_server.server import (
    HXL_EXAMPLE_DIR,
    HXL_EXAMPLES_URI,
    HXL_GRAMMAR_URI,
    TRUST_LABEL,
    build_server,
)
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.interaction_client import ProvisionedInteraction

ROOT = Path(__file__).resolve().parents[1]

URL = "https://estadao.com.br/x"
HTML = "<html><h1>  A   Title </h1><p>Body</p></html>"
RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'

EXPECTED_TOOLS = {
    "scrape_url",
    "get_capture",
    "search_captures",
    "get_text_content",
    "list_extractors",
    "export_extractor",
    "export_extractors",
    "import_extractors",
    "get_extraction_results",
    "dry_run_extractor",
    "create_schedule",
    "get_schedule",
    "list_schedules",
    "update_schedule",
    "delete_schedule",
    "list_schedule_runs",
    "start_capture_interaction",
    "get_interaction_session",
    "resolve_capture_interaction",
    "cancel_capture_interaction",
    "start_crawl",
    "get_crawl",
    "list_crawl_captures",
    "cancel_crawl",
}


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
def interaction_gateway() -> MagicMock:
    gateway = MagicMock()
    gateway.start.side_effect = lambda session_id, _url, **_options: ProvisionedInteraction(
        session_id=session_id,
        viewer_url="http://127.0.0.1:6080/vnc.html?token=viewer-token",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    return gateway


@pytest.fixture
def server(
    new_database: Callable[[], PostgresDB],
    gateway: MagicMock,
    interaction_gateway: MagicMock,
) -> Any:
    return build_server(
        database_provider=new_database,
        gateway_provider=lambda: gateway,
        interaction_gateway_provider=lambda: interaction_gateway,
    )


EXAMPLE_NAMES = {path.stem for path in HXL_EXAMPLE_DIR.glob("*.hxl")}
HXL_EXAMPLE_URIS = {f"hxl://examples/{name}" for name in EXAMPLE_NAMES}


def read_resource(server: Any, uri: str) -> str:
    """Read one MCP resource and return its text body."""
    contents = list(asyncio.run(server.read_resource(uri)))
    assert contents, f"resource {uri} returned no content"
    return "\n".join(str(item.content) for item in contents)


def extract_fenced_rules(markdown: str) -> list[str]:
    """Return each fenced block in ``markdown`` that is a complete HXL rule."""
    blocks = re.findall(r"```(?:hxl|text)?\n(.*?)```", markdown, re.DOTALL)
    return [block for block in blocks if block.lstrip().startswith("extract ")]


def call(server: Any, tool: str, args: dict[str, Any]) -> Any:
    result = asyncio.run(server.call_tool(tool, args))
    if isinstance(result, tuple):  # (content blocks, structured output)
        return result[1]
    return result


def seed_scrap(
    new_database: Callable[[], PostgresDB], *, text: str | None = "extracted text"
) -> int:
    db = new_database()
    content_id = db.store_scrap(URL, HTML)
    assert content_id is not None
    if text is not None:
        db.store_extracted_text(content_id, text)
    db.close()
    return content_id


def seed_extractor(new_database: Callable[[], PostgresDB]) -> int:
    db = new_database()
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


def test_scrape_url_queues_capture_without_rendering_or_returning_raw_html(
    server: Any, gateway: MagicMock
) -> None:
    result = call(server, "scrape_url", {"url": URL})

    assert result["status"] == "accepted"
    assert result["content_id"] is None
    assert result["capture_id"] is not None
    assert result["state"] == "queued"
    assert result["unresolved_resources"] == []
    assert "provenance" not in result
    assert HTML not in str(result)
    gateway.capture.assert_not_called()


def test_scrape_url_accepts_repeated_requests_as_independent_jobs(
    new_database: Callable[[], PostgresDB],
    server: Any,
    gateway: MagicMock,
) -> None:
    first = call(server, "scrape_url", {"url": URL})
    second = call(server, "scrape_url", {"url": URL})

    assert first["status"] == second["status"] == "accepted"
    assert first["capture_id"] != second["capture_id"]
    database = new_database()
    events = database.list_pending_outbox_events(10)
    database.close()
    assert [event.topic for event in events] == [CAPTURE_QUEUE_TOPIC, CAPTURE_QUEUE_TOPIC]
    gateway.capture.assert_not_called()


def test_get_capture_returns_state_and_missing_raises(server: Any) -> None:
    created = call(server, "scrape_url", {"url": URL})

    found = call(server, "get_capture", {"capture_id": created["capture_id"]})
    assert found["state"] == "queued"
    assert found["requested_url"] == URL
    assert found["unresolved_resources"] == []

    with pytest.raises(Exception, match="not found"):
        call(server, "get_capture", {"capture_id": 9999})


def test_search_captures_returns_summaries_without_content(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    seed_scrap(new_database)

    result = call(server, "search_captures", {"url_contains": "estadao"})

    assert result["total"] == 1
    row = result["results"][0]
    assert row["url"] == URL
    assert "content" not in row
    assert HTML not in str(result)

    empty = call(server, "search_captures", {"url_contains": "nowhere"})
    assert empty["total"] == 0 and empty["results"] == []


def test_get_text_content_wraps_text_in_untrusted_provenance_envelope(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    content_id = seed_scrap(new_database)

    result = call(server, "get_text_content", {"content_id": content_id})

    assert result["text"] == "extracted text"
    assert result["url"] == URL
    assert result["total_chars"] == len("extracted text")
    assert result["truncated"] is False
    assert result["provenance"]["trust"] == TRUST_LABEL
    assert result["provenance"]["source_url"] == URL


def test_get_text_content_slices_for_context_windows(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    content_id = seed_scrap(new_database, text="0123456789")

    result = call(
        server, "get_text_content", {"content_id": content_id, "start": 2, "max_chars": 3}
    )

    assert result["text"] == "234"
    assert result["start"] == 2
    assert result["returned_chars"] == 3
    assert result["total_chars"] == 10
    assert result["truncated"] is True


def test_get_text_content_missing_raises(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    content_id = seed_scrap(new_database, text=None)

    with pytest.raises(Exception, match="not found"):
        call(server, "get_text_content", {"content_id": content_id})
    with pytest.raises(Exception, match="not found"):
        call(server, "get_text_content", {"content_id": 9999})


def test_export_extractor_returns_a_single_entry_bundle(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    extractor_id = seed_extractor(new_database)

    result = call(server, "export_extractor", {"extractor_id": extractor_id})

    assert result["format"] == "scrapper.extractors/v1"
    assert [e["name"] for e in result["extractors"]] == ["estadao-article"]
    assert "id" not in result["extractors"][0]


def test_export_extractors_returns_every_definition(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    seed_extractor(new_database)

    result = call(server, "export_extractors", {})

    assert result["format"] == "scrapper.extractors/v1"
    assert [e["name"] for e in result["extractors"]] == ["estadao-article"]


def test_import_extractors_round_trips_through_mcp(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    seed_extractor(new_database)
    bundle = call(server, "export_extractors", {})

    report = call(server, "import_extractors", {"bundle": bundle})

    assert (report["created"], report["skipped"]) == (0, 1)


def test_import_extractors_dry_run_persists_nothing(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    bundle = {
        "format": "scrapper.extractors/v1",
        "extractors": [
            {
                "name": "fresh",
                "scope_kind": "domain",
                "scope_value": "fresh.com",
                "rule_source": RULE,
            }
        ],
    }

    report = call(server, "import_extractors", {"bundle": bundle, "dry_run": True})

    assert report["dry_run"] is True and report["created"] == 1
    assert call(server, "list_extractors", {})["extractors"] == []


def test_list_extractors_reports_definitions(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    extractor_id = seed_extractor(new_database)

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


def test_dry_run_extractor_executes_without_persisting(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    extractor_id = seed_extractor(new_database)
    content_id = seed_scrap(new_database)

    result = call(
        server,
        "dry_run_extractor",
        {"extractor_id": extractor_id, "content_id": content_id},
    )

    assert result["records"] == {"title": "A Title"}
    assert result["errors"] == []
    stored = call(server, "get_extraction_results", {"content_id": content_id})
    assert stored["results"] == []


def test_get_extraction_results_returns_stored_records(
    new_database: Callable[[], PostgresDB], server: Any
) -> None:
    extractor_id = seed_extractor(new_database)
    content_id = seed_scrap(new_database)
    db = new_database()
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


def test_get_capture_reports_persisted_unresolved_subresources(
    new_database: Callable[[], PostgresDB],
) -> None:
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
        http_status=200,
        etag='W/"edition-7"',
        last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
    )
    database = new_database()
    captured = capture_and_store(URL, database=database, gateway=gateway)
    database.close()
    server = build_server(database_provider=new_database)

    result = call(server, "get_capture", {"capture_id": captured.capture.id})

    assert result["unresolved_resources"] == list(dead)
    assert result["http_status"] == 200
    assert result["etag"] == 'W/"edition-7"'
    assert result["last_modified"] == "Wed, 21 Oct 2015 07:28:00 GMT"
    assert result["provenance"]["trust"] == TRUST_LABEL


def test_get_capture_returns_empty_unresolved_list_before_rendering(server: Any) -> None:
    accepted = call(server, "scrape_url", {"url": URL})
    result = call(server, "get_capture", {"capture_id": accepted["capture_id"]})

    assert result["unresolved_resources"] == []


def seed_challenged_capture(new_database: Callable[[], PostgresDB]) -> int:
    database = new_database()
    capture = database.create_capture(URL)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    database.transition_capture(
        capture.id,
        CaptureState.AWAITING_HUMAN,
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        error_code="challenge_detected",
        message="An anti-bot challenge blocked capture.",
    )
    database.close()
    return capture.id


def test_mcp_interaction_tools_start_and_inspect_without_replaying_viewer_url(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    capture_id = seed_challenged_capture(new_database)

    started = call(server, "start_capture_interaction", {"capture_id": capture_id})
    inspected = call(server, "get_interaction_session", {"session_id": started["session_id"]})

    assert started["state"] == "active"
    assert started["viewer_url"].endswith("token=viewer-token")
    assert inspected["state"] == "active"
    assert "viewer_url" not in inspected


def test_mcp_resolve_interaction_enters_capture_pipeline(
    server: Any, new_database: Callable[[], PostgresDB], interaction_gateway: MagicMock
) -> None:
    capture_id = seed_challenged_capture(new_database)
    session_id = call(server, "start_capture_interaction", {"capture_id": capture_id})["session_id"]
    interaction_gateway.snapshot.return_value = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=URL,
        final_url=URL,
        title="Article",
        elapsed_seconds=4.0,
        content_sha256="a" * 64,
        content="<main>Article</main>",
    )

    resolved = call(server, "resolve_capture_interaction", {"session_id": session_id})

    assert resolved["session"]["state"] == "resolved"
    assert resolved["capture"]["state"] == "captured"
    assert resolved["content_id"] > 0


def test_mcp_cancel_interaction_closes_workflow(
    server: Any, new_database: Callable[[], PostgresDB]
) -> None:
    capture_id = seed_challenged_capture(new_database)
    session_id = call(server, "start_capture_interaction", {"capture_id": capture_id})["session_id"]

    cancelled = call(server, "cancel_capture_interaction", {"session_id": session_id})

    assert cancelled["state"] == "cancelled"


def test_schedule_tools_cover_crud_and_run_history(server: Any) -> None:
    created = call(
        server,
        "create_schedule",
        {"url": "https://example.com/", "cron": "*/15 * * * *"},
    )

    assert created["id"] > 0
    assert created["url"] == "https://example.com/"
    assert created["cron"] == "*/15 * * * *"
    assert created["enabled"] is True
    assert call(server, "get_schedule", {"schedule_id": created["id"]}) == created
    listed = call(server, "list_schedules", {})
    assert listed == {"schedules": [created], "total": 1}

    disabled = call(
        server,
        "update_schedule",
        {"schedule_id": created["id"], "enabled": False},
    )
    assert disabled["enabled"] is False
    assert call(server, "list_schedule_runs", {"schedule_id": created["id"]}) == {
        "runs": [],
        "total": 0,
    }
    assert call(server, "delete_schedule", {"schedule_id": created["id"]}) == {
        "deleted": True,
        "schedule_id": created["id"],
    }
    with pytest.raises(Exception, match="not found"):
        call(server, "get_schedule", {"schedule_id": created["id"]})


def test_create_schedule_rejects_invalid_cron(server: Any) -> None:
    with pytest.raises(Exception, match="cron"):
        call(
            server,
            "create_schedule",
            {"url": "https://example.com/", "cron": "not a cron"},
        )


def test_start_crawl_enqueues_seed_with_default_scope(server: Any) -> None:
    result = call(server, "start_crawl", {"seed_url": "https://www.example.com/", "max_depth": 2})

    assert result["crawl"]["crawl_id"] > 0
    assert result["crawl"]["state"] == "running"
    assert result["crawl"]["scope_kind"] == "domain"
    assert result["crawl"]["scope_value"] == "example.com"
    assert result["seed_capture_id"] > 0
    # Crawl config is operator-authored, not scraped: no provenance envelope.
    assert "provenance" not in result


def test_crawl_tools_cover_read_and_cancel(server: Any) -> None:
    started = call(server, "start_crawl", {"seed_url": "https://example.com/", "max_depth": 1})
    crawl_id = started["crawl"]["crawl_id"]

    detail = call(server, "get_crawl", {"crawl_id": crawl_id})
    assert detail["urls_total"] == 1
    assert detail["state_counts"] == {"queued": 1}

    captures = call(server, "list_crawl_captures", {"crawl_id": crawl_id})
    assert captures["total"] == 1
    assert captures["captures"][0]["depth"] == 0

    cancelled = call(server, "cancel_crawl", {"crawl_id": crawl_id})
    assert cancelled["state"] == "cancelled"


def test_start_crawl_defaults_and_accepts_respect_robots(server: Any) -> None:
    default = call(server, "start_crawl", {"seed_url": "https://example.com/", "max_depth": 1})
    assert default["crawl"]["respect_robots"] is True

    opted_out = call(
        server,
        "start_crawl",
        {"seed_url": "https://example.com/", "max_depth": 1, "respect_robots": False},
    )
    assert opted_out["crawl"]["respect_robots"] is False


def test_start_crawl_rejects_depth_over_limit(server: Any) -> None:
    with pytest.raises(Exception, match="max_depth"):
        call(server, "start_crawl", {"seed_url": "https://example.com/", "max_depth": 999})


def test_get_crawl_missing_raises(server: Any) -> None:
    with pytest.raises(Exception, match="not found"):
        call(server, "get_crawl", {"crawl_id": 999})


class TestHxlAuthoringResources:
    """``rule_source`` is an unconstrained string in a language nothing can guess.

    HXL shares no syntax with CSS, JSON, jq or XPath, and ``list_extractors``
    withholds ``rule_source``, so an agent holding only the tool surface has no
    path to a compiling rule. These resources are that path: the grammar to
    read and worked examples to imitate. Registering the write tool without
    them is the architectural omission this suite pins shut.
    """

    def test_the_server_registers_authoring_resources(self, server: Any) -> None:
        resources = asyncio.run(server.list_resources())

        assert resources, "the server must expose resources, not tools alone"
        for resource in resources:
            assert resource.description, f"resource {resource.uri} must carry a description"

    def test_the_grammar_resource_is_advertised(self, server: Any) -> None:
        uris = {str(resource.uri) for resource in asyncio.run(server.list_resources())}

        assert HXL_GRAMMAR_URI in uris

    def test_the_grammar_teaches_the_shape_a_rule_must_take(self, server: Any) -> None:
        grammar = read_resource(server, HXL_GRAMMAR_URI)

        # The four things every guess got wrong: the extract wrapper, the
        # selector form, the pipe, and the field keyword.
        assert 'extract "' in grammar
        assert '$("' in grammar
        assert "|" in grammar
        assert "field " in grammar

    def test_the_grammar_lists_every_operator_the_compiler_accepts(self, server: Any) -> None:
        """Derived from OP_ARITY: a grammar that drifts from the compiler misleads."""
        grammar = read_resource(server, HXL_GRAMMAR_URI)

        for operator in OP_ARITY:
            assert operator in grammar, f"operator {operator!r} undocumented in the grammar"

    def test_the_grammar_states_each_operator_arity(self, server: Any) -> None:
        grammar = read_resource(server, HXL_GRAMMAR_URI)

        assert 'attr("name")' in grammar
        assert 'replace("from", "to")' in grammar

    def test_the_grammar_body_compiles(self, server: Any) -> None:
        """Every rule shown to an agent must survive the real compiler.

        A grammar carrying a stale or hand-typed example teaches a rule that
        create_extractor then rejects, which is worse than teaching nothing.
        """
        grammar = read_resource(server, HXL_GRAMMAR_URI)
        examples = extract_fenced_rules(grammar)

        assert examples, "the grammar must show at least one complete rule"
        for example in examples:
            compile_rule(example)

    def test_example_extractors_are_advertised_individually(self, server: Any) -> None:
        uris = {str(resource.uri) for resource in asyncio.run(server.list_resources())}

        assert uris >= HXL_EXAMPLE_URIS

    def test_the_example_corpus_is_version_controlled(self) -> None:
        """An untracked corpus is empty on a fresh clone, silently unregistering
        every example resource while the suite still passes locally."""
        tracked = subprocess.run(
            ["git", "ls-files", "--", str(HXL_EXAMPLE_DIR.relative_to(ROOT))],
            capture_output=True,
            text=True,
            cwd=ROOT,
            check=True,
        ).stdout.split()

        untracked = sorted(
            path.name
            for path in HXL_EXAMPLE_DIR.glob("*.hxl")
            if str(path.relative_to(ROOT)) not in tracked
        )
        assert not untracked, f"HXL example resources not committed: {untracked}"

    def test_at_least_one_example_is_registered(self, server: Any) -> None:
        """Guards the failure the untracked corpus produced: resources that
        register nothing, with no test noticing."""
        uris = {str(resource.uri) for resource in asyncio.run(server.list_resources())}

        assert len([uri for uri in uris if uri.startswith("hxl://examples/")]) >= 1

    @pytest.mark.parametrize("name", sorted(EXAMPLE_NAMES))
    def test_each_example_is_readable_and_compiles(self, server: Any, name: str) -> None:
        source = read_resource(server, f"hxl://examples/{name}")

        assert source.strip(), f"example {name} must not be empty"
        compile_rule(source)

    def test_examples_cover_the_constructs_the_grammar_describes(self, server: Any) -> None:
        """Few-shot value comes from breadth: blocks and guards must appear."""
        corpus = "\n".join(
            read_resource(server, f"hxl://examples/{name}") for name in sorted(EXAMPLE_NAMES)
        )

        assert "block " in corpus
        assert "keep " in corpus

    def test_an_unknown_example_is_rejected_rather_than_invented(self, server: Any) -> None:
        with pytest.raises(Exception, match="nope"):
            read_resource(server, "hxl://examples/nope")

    def test_the_example_index_names_every_available_example(self, server: Any) -> None:
        """A templated URI is undiscoverable without a listing of its keys."""
        index = read_resource(server, HXL_EXAMPLES_URI)

        for name in EXAMPLE_NAMES:
            assert name in index

    def test_create_extractor_points_at_the_grammar_resource(self, server: Any) -> None:
        """The tool that needs HXL must name where HXL is defined."""
        tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}

        assert HXL_GRAMMAR_URI in tools["create_extractor"].description

    def test_server_instructions_point_at_the_grammar_resource(self, server: Any) -> None:
        assert HXL_GRAMMAR_URI in build_server.__globals__["_INSTRUCTIONS"]

    def test_every_registered_resource_is_documented(self, server: Any) -> None:
        """R1 for resources: docs/mcp.md gates tools only, so resources drift silently.

        A resource nobody documents is one an agent never thinks to read,
        which reproduces the exact gap these resources exist to close.
        """
        registered = {str(resource.uri) for resource in asyncio.run(server.list_resources())}
        documented = (ROOT / "docs/mcp.md").read_text()

        missing = sorted(uri for uri in registered if f"`{uri}`" not in documented)
        # Per-example URIs are covered by the documented template form.
        missing = [uri for uri in missing if not uri.startswith("hxl://examples/")]
        assert not missing, f"MCP resources missing from docs/mcp.md: {missing}"

    def test_the_documented_example_template_covers_the_concrete_uris(self, server: Any) -> None:
        documented = (ROOT / "docs/mcp.md").read_text()

        assert "`hxl://examples/<name>`" in documented

    def test_the_grammar_uri_in_the_create_extractor_docstring_matches_the_constant(self) -> None:
        """The docstring names the URI literally; drift would send agents nowhere."""
        assert HXL_GRAMMAR_URI == "hxl://grammar"
        assert HXL_EXAMPLES_URI == "hxl://examples"

    def test_authoring_resources_carry_no_untrusted_web_content(self, server: Any) -> None:
        """These are first-party docs; mislabelling them as web content would
        train agents to distrust their own instructions."""
        grammar = read_resource(server, HXL_GRAMMAR_URI)

        assert TRUST_LABEL not in grammar
