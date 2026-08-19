"""MCP tools for capture collections and membership edits."""

from typing import Any

from mcp.server.fastmcp import FastMCP

from src.api.collection_schemas import (
    CollectionDetailResponse,
    CollectionMemberResponse,
    CollectionResponse,
)
from src.application.collection import (
    CollectionNotFound,
    add_capture_to_collection,
    exclude_capture_from_collection,
    remove_capture_from_collection,
    resolve_collection_request,
)
from src.db.collection_repositories import (
    build_collection_repository,
    ensure_collection_schema,
)
from src.domain.collection import InvalidCollection
from src.mcp_server.tool_support import DatabaseProvider


def register_collection_tools(server: FastMCP, new_database: DatabaseProvider) -> None:
    """Register collection grouping and membership tools."""

    @server.tool()
    def create_collection(
        name: str,
        description: str | None = None,
        scope_kind: str | None = None,
        scope_value: str | None = None,
    ) -> dict[str, Any]:
        """Create a named collection of captures, curated or rule-defined.

        Omit both scope arguments for a hand-picked collection. Supply
        scope_kind ("exact", "domain", or "pattern") with scope_value to have
        matching captures join automatically; hand edits still layer on top.
        """
        try:
            scope = resolve_collection_request(scope_kind=scope_kind, scope_value=scope_value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        database = new_database()
        try:
            ensure_collection_schema(database)
            repository = build_collection_repository(database)
            try:
                collection = repository.add(name=name, description=description, scope=scope)
            except InvalidCollection as exc:
                raise ValueError(str(exc)) from exc
            assert collection.id is not None
            kind = repository.membership_kind(collection.id)
            assert kind is not None
            return CollectionResponse.from_collection(collection, kind).model_dump(mode="json")
        finally:
            database.close()

    @server.tool()
    def list_collections() -> dict[str, Any]:
        """List every collection and how each resolves membership."""
        database = new_database()
        try:
            ensure_collection_schema(database)
            repository = build_collection_repository(database)
            items = []
            for collection in repository.list_all():
                assert collection.id is not None
                kind = repository.membership_kind(collection.id)
                assert kind is not None
                items.append(
                    CollectionResponse.from_collection(collection, kind).model_dump(mode="json")
                )
            return {"collections": items, "total": len(items)}
        finally:
            database.close()

    @server.tool()
    def get_collection(collection_id: int) -> dict[str, Any]:
        """Return one collection with the size of its effective member set."""
        database = new_database()
        try:
            ensure_collection_schema(database)
            repository = build_collection_repository(database)
            collection = repository.get(collection_id)
            if collection is None:
                raise LookupError(f"collection {collection_id} not found")
            kind = repository.membership_kind(collection_id)
            assert kind is not None
            return CollectionDetailResponse.from_collection_with_count(
                collection, kind, repository.count_members(collection_id)
            ).model_dump(mode="json")
        finally:
            database.close()

    @server.tool()
    def list_collection_captures(collection_id: int) -> dict[str, Any]:
        """List a collection's effective captures and hand-picked members."""
        database = new_database()
        try:
            ensure_collection_schema(database)
            repository = build_collection_repository(database)
            if repository.get(collection_id) is None:
                raise LookupError(f"collection {collection_id} not found")
            rows = repository.list_members(collection_id)
            members = [
                CollectionMemberResponse.from_row(row).model_dump(mode="json") for row in rows
            ]
            return {
                "collection_id": collection_id,
                "members": members,
                "total": len(members),
            }
        finally:
            database.close()

    @server.tool()
    def update_collection(collection_id: int, name: str) -> dict[str, Any]:
        """Rename a collection, leaving its rule and hand edits untouched."""
        database = new_database()
        try:
            ensure_collection_schema(database)
            repository = build_collection_repository(database)
            try:
                renamed = repository.rename(collection_id, name)
            except InvalidCollection as exc:
                raise ValueError(str(exc)) from exc
            if renamed is None:
                raise LookupError(f"collection {collection_id} not found")
            kind = repository.membership_kind(collection_id)
            assert kind is not None
            return CollectionResponse.from_collection(renamed, kind).model_dump(mode="json")
        finally:
            database.close()

    @server.tool()
    def delete_collection(collection_id: int) -> dict[str, Any]:
        """Delete a collection without deleting its captures."""
        database = new_database()
        try:
            ensure_collection_schema(database)
            repository = build_collection_repository(database)
            if not repository.delete(collection_id):
                raise LookupError(f"collection {collection_id} not found")
            return {"collection_id": collection_id, "deleted": True}
        finally:
            database.close()

    @server.tool()
    def update_collection_membership(
        collection_id: int, content_id: int, action: str
    ) -> dict[str, Any]:
        """Pin, exclude, or clear one capture's membership in a collection."""
        actions = ("pin", "exclude", "clear")
        if action not in actions:
            raise ValueError(f"unknown action {action!r}; expected one of: {', '.join(actions)}")
        database = new_database()
        try:
            ensure_collection_schema(database)
            repository = build_collection_repository(database)
            try:
                if action == "pin":
                    add_capture_to_collection(
                        collection_id, content_id, store=repository, captures=database
                    )
                elif action == "exclude":
                    exclude_capture_from_collection(
                        collection_id, content_id, store=repository, captures=database
                    )
                elif not remove_capture_from_collection(
                    collection_id, content_id, store=repository
                ):
                    raise LookupError(
                        f"collection {collection_id} has no membership edit for "
                        f"capture {content_id}"
                    )
            except CollectionNotFound as exc:
                raise LookupError(str(exc)) from exc
            kind = repository.membership_kind(collection_id)
            assert kind is not None
            return {
                "collection_id": collection_id,
                "content_id": content_id,
                "action": action,
                "membership_kind": kind.value,
                "total": repository.count_members(collection_id),
            }
        finally:
            database.close()
