"""Derivation guards for documentation that restates machine-readable surfaces.

Closes drift-risk-map findings #5 and #7 (HIGH). ``docs/mcp.md`` and
``docs/scheduler.md`` restate the MCP tool set and the REST endpoint list by
hand. The existing guard (``tests/test_deployment.py``) asserts that hand-picked
substrings are *present* in ``README.md`` and ``openapi.json``; it never checks
that a documented name is *real*, nor that a real name is *documented*. A tool
renamed in ``src/mcp_server/server.py`` therefore leaves ``docs/mcp.md``
describing a tool that no longer exists, and a newly added tool is documented
nowhere — both silently.

These tests derive the truth from the running server and the live FastAPI route
table, then assert the docs agree in both directions.

Scope is deliberately limited to *enumerable* facts — tool names and endpoint
paths. Prose claims about behaviour remain manual-mirror and are out of scope: a
test cannot decide whether a paragraph is still accurate, and pretending
otherwise would be a false guarantee.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.app import create_app
from src.mcp_server.server import build_server

MCP_DOC = Path("docs/mcp.md")
SCHEDULER_DOC = Path("docs/scheduler.md")

#: Endpoint paths that documentation may mention without them being routes:
#: the OpenAPI artifact path and the interactive docs mount.
_DOC_ONLY_PATHS = frozenset({"/api/openapi", "/api/openapi.json", "/api/docs"})


def _live_mcp_tool_names() -> frozenset[str]:
    """Tool names the MCP server actually exposes."""
    import asyncio

    async def collect() -> frozenset[str]:
        tools = await build_server().list_tools()
        return frozenset(tool.name for tool in tools)

    return asyncio.run(collect())


def _live_api_paths() -> frozenset[str]:
    """Paths the FastAPI application actually registers."""
    return frozenset(create_app().openapi()["paths"])


LIVE_MCP_TOOLS = _live_mcp_tool_names()
LIVE_API_PATHS = _live_api_paths()


def _documented_identifiers(doc: Path, candidates: frozenset[str]) -> frozenset[str]:
    """Return which ``candidates`` appear as whole words in ``doc``.

    Matching known names rather than harvesting arbitrary tokens keeps the check
    free of false positives from prose, while still detecting the two real
    failure modes: a documented name that no longer exists, and a live name that
    is documented nowhere.
    """
    text = doc.read_text(encoding="utf-8")
    return frozenset(name for name in candidates if re.search(rf"\b{re.escape(name)}\b", text))


def test_live_surfaces_are_discoverable() -> None:
    """Guard the guard: empty live surfaces would make every assertion vacuous."""
    assert LIVE_MCP_TOOLS, "MCP server exposed no tools; build_server() likely failed"
    assert LIVE_API_PATHS, "FastAPI registered no paths; create_app() likely failed"
    assert MCP_DOC.exists(), f"{MCP_DOC} is missing"
    assert SCHEDULER_DOC.exists(), f"{SCHEDULER_DOC} is missing"


def test_every_live_mcp_tool_is_documented() -> None:
    """A tool the server exposes must be named in ``docs/mcp.md``.

    Catches the "new tool documented nowhere" direction, which substring
    assertions on hand-picked phrases can never catch.
    """
    documented = _documented_identifiers(MCP_DOC, LIVE_MCP_TOOLS)
    undocumented = sorted(LIVE_MCP_TOOLS - documented)
    assert not undocumented, (
        f"MCP tools exposed by the server but absent from {MCP_DOC}: {undocumented}"
    )


@pytest.mark.parametrize("doc", [MCP_DOC, SCHEDULER_DOC], ids=lambda path: path.name)
def test_documented_mcp_tools_all_exist(doc: Path) -> None:
    """A tool name written in the docs must exist on the server.

    Detects renames and deletions: the doc keeps describing a tool that callers
    can no longer invoke.
    """
    text = doc.read_text(encoding="utf-8")

    # Only inline code spans are considered, so prose words cannot be mistaken
    # for tool names. A span counts as a claimed MCP tool only when it matches
    # the real tool grammar: verb_noun with a verb drawn from the live
    # vocabulary AND at least one underscore. A bare verb (`start`) or an
    # unrelated snake_case identifier (`scraper_worker`, a service name) is not
    # a tool claim, and neither is a source path (`schedule_routes.py`).
    verbs = {name.split("_")[0] for name in LIVE_MCP_TOOLS}
    code_spans = set(re.findall(r"`([a-z][a-z0-9_]*)`", text))
    claimed = {span for span in code_spans if "_" in span and span.split("_")[0] in verbs}

    # Known non-tool snake_case identifiers that share a verb prefix with the
    # tool vocabulary. These are real names in the system, just not MCP tools.
    known_non_tools = {"scraper_worker", "scrape_url_hash", "schedule_routes", "schedule_schemas"}
    unknown = sorted(claimed - LIVE_MCP_TOOLS - known_non_tools)
    assert not unknown, (
        f"{doc} references tool-like identifiers that the MCP server does not expose: {unknown}"
    )


@pytest.mark.parametrize("doc", [MCP_DOC, SCHEDULER_DOC], ids=lambda path: path.name)
def test_documented_api_paths_exist_in_route_table(doc: Path) -> None:
    """Templated ``/api/...`` paths in the docs must be real registered routes.

    Concrete example URLs (``/api/schedules/1``) are excluded: they are curl
    samples, not contract claims. Only templated paths — those containing a
    ``{placeholder}`` — and bare collection paths are asserted, because those are
    what the docs present as the API surface.
    """
    text = doc.read_text(encoding="utf-8")
    referenced = {match.rstrip(".,)`") for match in re.findall(r"/api/[A-Za-z0-9_{}/-]+", text)}

    def is_contract_claim(path: str) -> bool:
        if path in _DOC_ONLY_PATHS:
            return False
        # Source-file references (`src/api/schedule_routes.py`) are not endpoints.
        if path.endswith((".py", ".json", ".md")) or "_" in path.rsplit("/", 1)[-1]:
            return False
        # Skip concrete instance URLs from examples, e.g. /api/schedules/1
        return not any(segment.isdigit() for segment in path.split("/"))

    claims = {path for path in referenced if is_contract_claim(path)}

    # Normalise placeholder names: docs may write {id} where the route declares
    # {schedule_id}. A differing placeholder *name* is cosmetic; a differing
    # path *shape* is real drift.
    def shape(path: str) -> str:
        return re.sub(r"\{[^}]+\}", "{}", path)

    live_shapes = {shape(path) for path in LIVE_API_PATHS}
    missing = sorted(path for path in claims if shape(path) not in live_shapes)
    assert not missing, (
        f"{doc} documents API paths absent from the route table: {missing}. "
        f"Live paths: {sorted(LIVE_API_PATHS)}"
    )
