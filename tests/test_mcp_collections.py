"""MCP collection tools: grouping captures, curated or rule-defined.

Pins the agent-facing contract at parity with REST, including the consequences
an operator relies on: a half-specified rule is refused, exclusion outranks a
pin, and deleting a collection never deletes captures.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from src.db.postgres_db import PostgresDB
from src.mcp_server.server import build_server


@pytest.fixture
def server(new_database: Callable[[], PostgresDB]) -> Any:
    return build_server(database_provider=new_database)


def call(server: Any, tool: str, args: dict[str, Any]) -> Any:
    result = asyncio.run(server.call_tool(tool, args))
    if isinstance(result, tuple):  # (content blocks, structured output)
        return result[1]
    return result


def seed_scrap(new_database: Callable[[], PostgresDB], url: str) -> int:
    db = new_database()
    scrap_id = db.store_scrap(url, f"<html>{url}</html>")
    db.close()
    assert scrap_id is not None
    return scrap_id


class TestToolSurface:
    def test_collection_tools_are_registered(self, server: Any) -> None:
        names = {tool.name for tool in asyncio.run(server.list_tools())}
        assert {
            "create_collection",
            "list_collections",
            "get_collection",
            "list_collection_captures",
            "update_collection",
            "delete_collection",
            "update_collection_membership",
        } <= names


class TestCreateAndRead:
    def test_creates_a_manual_collection(self, server: Any) -> None:
        made = call(server, "create_collection", {"name": "research"})
        assert made["name"] == "research"
        assert made["membership_kind"] == "manual"

    def test_creates_a_rule_based_collection(self, server: Any) -> None:
        made = call(
            server,
            "create_collection",
            {"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        )
        assert made["membership_kind"] == "rule"
        assert made["scope_value"] == "example.com"

    def test_half_specified_rule_is_refused(self, server: Any) -> None:
        """Silently dropping the rule would give the agent a collection it did not ask for."""
        with pytest.raises(ToolError, match="scope_value is required"):
            call(server, "create_collection", {"name": "half", "scope_kind": "domain"})

    def test_unknown_scope_kind_is_refused(self, server: Any) -> None:
        with pytest.raises(ToolError, match="unknown scope kind"):
            call(
                server,
                "create_collection",
                {"name": "bad", "scope_kind": "nonsense", "scope_value": "x"},
            )

    def test_blank_name_is_refused(self, server: Any) -> None:
        with pytest.raises(ToolError, match="name must not be blank"):
            call(server, "create_collection", {"name": "   "})

    def test_duplicate_name_is_refused(self, server: Any) -> None:
        call(server, "create_collection", {"name": "dupe"})
        with pytest.raises(ToolError):
            call(server, "create_collection", {"name": "dupe"})

    def test_lists_collections_ordered_by_name(self, server: Any) -> None:
        for name in ("zeta", "alpha"):
            call(server, "create_collection", {"name": name})
        listing = call(server, "list_collections", {})
        assert [c["name"] for c in listing["collections"]] == ["alpha", "zeta"]
        assert listing["total"] == 2

    def test_get_reports_the_member_count(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        seed_scrap(new_database, "https://example.com/a")
        made = call(
            server,
            "create_collection",
            {"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        )
        got = call(server, "get_collection", {"collection_id": made["collection_id"]})
        assert got["member_count"] == 1

    def test_get_missing_collection_raises(self, server: Any) -> None:
        with pytest.raises(ToolError, match="collection 404 not found"):
            call(server, "get_collection", {"collection_id": 404})


class TestMembership:
    def test_lists_rule_matched_captures(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        inside = seed_scrap(new_database, "https://example.com/a")
        seed_scrap(new_database, "https://other.test/b")
        made = call(
            server,
            "create_collection",
            {"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        )
        listing = call(server, "list_collection_captures", {"collection_id": made["collection_id"]})
        assert [m["scrap_id"] for m in listing["members"]] == [inside]
        assert listing["members"][0]["pinned"] is False

    def test_pin_adds_a_capture_outside_the_rule(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        outsider = seed_scrap(new_database, "https://other.test/a")
        made = call(
            server,
            "create_collection",
            {"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        )
        cid = made["collection_id"]
        result = call(
            server,
            "update_collection_membership",
            {"collection_id": cid, "content_id": outsider, "action": "pin"},
        )
        assert result["membership_kind"] == "hybrid"
        listing = call(server, "list_collection_captures", {"collection_id": cid})
        assert [m["scrap_id"] for m in listing["members"]] == [outsider]
        assert listing["members"][0]["pinned"] is True

    def test_exclude_overrides_a_rule_match(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        unwanted = seed_scrap(new_database, "https://example.com/spam")
        made = call(
            server,
            "create_collection",
            {"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        )
        cid = made["collection_id"]
        result = call(
            server,
            "update_collection_membership",
            {"collection_id": cid, "content_id": unwanted, "action": "exclude"},
        )
        assert result["total"] == 0

    def test_clear_restores_rule_control(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        scrap_id = seed_scrap(new_database, "https://example.com/a")
        made = call(
            server,
            "create_collection",
            {"name": "tc", "scope_kind": "domain", "scope_value": "example.com"},
        )
        cid = made["collection_id"]
        call(
            server,
            "update_collection_membership",
            {"collection_id": cid, "content_id": scrap_id, "action": "exclude"},
        )
        result = call(
            server,
            "update_collection_membership",
            {"collection_id": cid, "content_id": scrap_id, "action": "clear"},
        )
        assert result["total"] == 1
        assert result["membership_kind"] == "rule"

    def test_unknown_action_is_refused(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        scrap_id = seed_scrap(new_database, "https://example.com/a")
        made = call(server, "create_collection", {"name": "m"})
        with pytest.raises(ToolError, match="unknown action"):
            call(
                server,
                "update_collection_membership",
                {
                    "collection_id": made["collection_id"],
                    "content_id": scrap_id,
                    "action": "obliterate",
                },
            )

    def test_pinning_a_missing_capture_raises(self, server: Any) -> None:
        made = call(server, "create_collection", {"name": "m"})
        with pytest.raises(ToolError, match="capture 999 not found"):
            call(
                server,
                "update_collection_membership",
                {"collection_id": made["collection_id"], "content_id": 999, "action": "pin"},
            )

    def test_editing_a_missing_collection_raises(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        scrap_id = seed_scrap(new_database, "https://example.com/a")
        with pytest.raises(ToolError, match="collection 404 not found"):
            call(
                server,
                "update_collection_membership",
                {"collection_id": 404, "content_id": scrap_id, "action": "pin"},
            )

    def test_clearing_a_nonexistent_edit_raises(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        scrap_id = seed_scrap(new_database, "https://example.com/a")
        made = call(server, "create_collection", {"name": "m"})
        with pytest.raises(ToolError, match="no membership edit"):
            call(
                server,
                "update_collection_membership",
                {
                    "collection_id": made["collection_id"],
                    "content_id": scrap_id,
                    "action": "clear",
                },
            )


class TestRenameAndDelete:
    def test_renames_a_collection(self, server: Any) -> None:
        made = call(server, "create_collection", {"name": "before"})
        renamed = call(
            server, "update_collection", {"collection_id": made["collection_id"], "name": "after"}
        )
        assert renamed["name"] == "after"

    def test_renaming_a_missing_collection_raises(self, server: Any) -> None:
        with pytest.raises(ToolError, match="collection 404 not found"):
            call(server, "update_collection", {"collection_id": 404, "name": "x"})

    def test_delete_removes_the_collection_but_not_its_captures(
        self, server: Any, new_database: Callable[[], PostgresDB]
    ) -> None:
        """A collection groups captures; it never owns them."""
        scrap_id = seed_scrap(new_database, "https://example.com/a")
        made = call(server, "create_collection", {"name": "gone"})
        cid = made["collection_id"]
        call(
            server,
            "update_collection_membership",
            {"collection_id": cid, "content_id": scrap_id, "action": "pin"},
        )
        assert call(server, "delete_collection", {"collection_id": cid})["deleted"] is True
        with pytest.raises(ToolError):
            call(server, "get_collection", {"collection_id": cid})

        database = new_database()
        try:
            assert database.get_scrap_url(scrap_id) is not None
        finally:
            database.close()

    def test_deleting_a_missing_collection_raises(self, server: Any) -> None:
        with pytest.raises(ToolError, match="collection 404 not found"):
            call(server, "delete_collection", {"collection_id": 404})
