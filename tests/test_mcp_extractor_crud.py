"""MCP extractor mutation: create, update, delete at parity with REST.

Extractor mutation was historically withheld from MCP ("agents consume
extraction output; changing extraction rules stays a human/operator action").
That boundary was already breached in practice by ``import_extractors``, which
creates and replaces rules through a bundle. Rather than leave a boundary that
the code did not enforce, mutation is now exposed deliberately and explicitly.

These tests pin the full write surface, including the consequences an operator
must be able to rely on: rules are compile-validated before storage, duplicate
names are refused, and deletion cascades stored results away.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from src.db.factory import DatabaseFactory
from src.db.postgres_db import PostgresDB
from src.domain.extraction.model import (
    ExtractionResult,
    ExtractorDefinition,
    HxlRule,
    ScopeKind,
    UrlScope,
)
from src.mcp_server.server import build_server

URL = "https://estadao.com.br/x"
HTML = "<html><h1>  A   Title </h1><p>Body</p></html>"
RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'
OTHER_RULE = 'extract "other" { field body = $("p") | text | collapse }'
BAD_RULE = 'extract "bad" { field a = $("h1") | frobnicate }'


@pytest.fixture
def server(new_database: Callable[[], PostgresDB]) -> Any:
    return build_server(database_provider=new_database)


def call(server: Any, tool: str, args: dict[str, Any]) -> Any:
    result = asyncio.run(server.call_tool(tool, args))
    if isinstance(result, tuple):  # (content blocks, structured output)
        return result[1]
    return result


def seed_extractor(new_database: Callable[[], PostgresDB], name: str = "estadao-article") -> int:
    db = new_database()
    extractors, _ = DatabaseFactory.extractor_repositories(db)
    extractor_id = extractors.add(
        ExtractorDefinition.create(
            name=name,
            scope=UrlScope(ScopeKind.DOMAIN, "estadao.com.br"),
            rule=HxlRule(RULE),
        )
    )
    db.close()
    return extractor_id


class TestToolSurface:
    def test_mutation_tools_are_registered(self, server: Any) -> None:
        names = {tool.name for tool in asyncio.run(server.list_tools())}
        assert {"create_extractor", "update_extractor", "delete_extractor"} <= names


class TestCreate:
    def test_create_persists_and_returns_the_definition(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        result = call(
            server,
            "create_extractor",
            {
                "name": "veja-article",
                "scope_kind": "domain",
                "scope_value": "veja.abril.com.br",
                "rule_source": RULE,
            },
        )
        assert result["name"] == "veja-article"
        assert result["scope_kind"] == "domain"
        assert result["enabled"] is True
        assert isinstance(result["id"], int)
        assert [e["name"] for e in call(server, "list_extractors", {})["extractors"]] == [
            "veja-article"
        ]

    def test_create_rejects_an_uncompilable_rule_without_persisting(self, server: Any) -> None:
        with pytest.raises(ToolError, match="frobnicate"):
            call(
                server,
                "create_extractor",
                {
                    "name": "broken",
                    "scope_kind": "domain",
                    "scope_value": "e.com",
                    "rule_source": BAD_RULE,
                },
            )
        assert call(server, "list_extractors", {})["extractors"] == []

    def test_create_rejects_an_invalid_scope(self, server: Any) -> None:
        with pytest.raises(ToolError):
            call(
                server,
                "create_extractor",
                {
                    "name": "bad-scope",
                    "scope_kind": "domain",
                    "scope_value": "!!!",
                    "rule_source": RULE,
                },
            )
        assert call(server, "list_extractors", {})["extractors"] == []

    def test_create_rejects_a_duplicate_name(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        seed_extractor(new_database)
        with pytest.raises(ToolError):
            call(
                server,
                "create_extractor",
                {
                    "name": "estadao-article",
                    "scope_kind": "domain",
                    "scope_value": "other.com",
                    "rule_source": RULE,
                },
            )
        assert len(call(server, "list_extractors", {})["extractors"]) == 1


class TestUpdate:
    def test_update_changes_only_supplied_fields(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        extractor_id = seed_extractor(new_database)
        result = call(
            server, "update_extractor", {"extractor_id": extractor_id, "rule_source": OTHER_RULE}
        )
        assert result["rule_source"] == OTHER_RULE
        assert result["name"] == "estadao-article"
        assert result["scope_value"] == "estadao.com.br"

    def test_update_preserves_the_id(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        extractor_id = seed_extractor(new_database)
        result = call(
            server, "update_extractor", {"extractor_id": extractor_id, "scope_value": "new.com"}
        )
        assert result["id"] == extractor_id

    def test_update_can_toggle_enabled(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        extractor_id = seed_extractor(new_database)
        assert (
            call(server, "update_extractor", {"extractor_id": extractor_id, "enabled": False})[
                "enabled"
            ]
            is False
        )
        assert (
            call(server, "update_extractor", {"extractor_id": extractor_id, "enabled": True})[
                "enabled"
            ]
            is True
        )

    def test_update_rejects_an_uncompilable_rule(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        extractor_id = seed_extractor(new_database)
        with pytest.raises(ToolError, match="frobnicate"):
            call(
                server,
                "update_extractor",
                {"extractor_id": extractor_id, "rule_source": BAD_RULE},
            )
        # the stored rule is untouched
        [stored] = call(server, "export_extractors", {})["extractors"]
        assert stored["rule_source"] == RULE

    def test_update_unknown_id_raises(self, server: Any) -> None:
        with pytest.raises(ToolError):
            call(server, "update_extractor", {"extractor_id": 9999, "enabled": False})


class TestDelete:
    def test_delete_removes_the_extractor(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        extractor_id = seed_extractor(new_database)
        result = call(server, "delete_extractor", {"extractor_id": extractor_id})
        assert result["deleted"] is True
        assert result["extractor_id"] == extractor_id
        assert call(server, "list_extractors", {})["extractors"] == []

    def test_delete_unknown_id_raises(self, server: Any) -> None:
        with pytest.raises(ToolError):
            call(server, "delete_extractor", {"extractor_id": 9999})

    def test_delete_cascades_stored_results_away(
        self,
        new_database: Callable[[], PostgresDB],
        server: Any,
        new_database: Callable[[], PostgresDB],
    ) -> None:
        """The destructive consequence an agent now holds: results vanish with the rule.

        extraction_results.extractor_id is ON DELETE CASCADE in both adapters,
        so deleting an extractor discards every record it ever produced. This
        is why the operation is worth pinning rather than assuming.
        """
        extractor_id = seed_extractor(new_database)
        db = new_database()
        scrap_id = db.store_scrap(URL, HTML)
        assert scrap_id is not None
        _, results = DatabaseFactory.extractor_repositories(db)
        results.upsert(
            ExtractionResult(
                scrap_id=scrap_id,
                extractor_id=extractor_id,
                rule_hash="abc",
                records={"title": "A Title"},
                errors=[],
                dropped=0,
            )
        )
        assert results.list_for_scrap(scrap_id) != []
        db.close()

        call(server, "delete_extractor", {"extractor_id": extractor_id})

        db = new_database()
        _, results = DatabaseFactory.extractor_repositories(db)
        assert results.list_for_scrap(scrap_id) == []
        db.close()


class TestRestParity:
    """The MCP write surface must reach the same states REST does."""

    def test_create_then_update_then_delete_round_trip(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        created = call(
            server,
            "create_extractor",
            {
                "name": "lifecycle",
                "scope_kind": "exact",
                "scope_value": "https://e.com/",
                "rule_source": RULE,
            },
        )
        updated = call(
            server,
            "update_extractor",
            {"extractor_id": created["id"], "name": "lifecycle-renamed"},
        )
        assert updated["name"] == "lifecycle-renamed"
        call(server, "delete_extractor", {"extractor_id": created["id"]})
        assert call(server, "list_extractors", {})["extractors"] == []

    def test_created_extractor_is_exportable(self, server: Any) -> None:
        created = call(
            server,
            "create_extractor",
            {
                "name": "exportable",
                "scope_kind": "domain",
                "scope_value": "e.com",
                "rule_source": RULE,
            },
        )
        bundle = call(server, "export_extractor", {"extractor_id": created["id"]})
        assert bundle["extractors"][0]["name"] == "exportable"

    def test_created_extractor_runs_in_a_dry_run(
        self,
        new_database: Callable[[], PostgresDB],
        server: Any,
        new_database: Callable[[], PostgresDB],
    ) -> None:
        db = new_database()
        content_id = db.store_scrap(URL, HTML)
        db.close()
        created = call(
            server,
            "create_extractor",
            {
                "name": "runnable",
                "scope_kind": "domain",
                "scope_value": "estadao.com.br",
                "rule_source": RULE,
            },
        )
        outcome = call(
            server,
            "dry_run_extractor",
            {"extractor_id": created["id"], "content_id": content_id},
        )
        assert outcome["records"] == {"title": "A Title"}
