"""MCP tools for HXL extractor management and execution."""

from typing import Any

from mcp.server.fastmcp import FastMCP

from src.api.extractor_schemas import ExtractorResponse
from src.application.extraction import DatabaseCaptureReader, ExtractionService
from src.db.factory import DatabaseFactory
from src.mcp_server.tool_support import DatabaseProvider, provenance


def _extraction_service(database: Any) -> ExtractionService:
    extractors, results = DatabaseFactory.extractor_repositories(database)
    return ExtractionService(
        extractors=extractors, results=results, captures=DatabaseCaptureReader(database)
    )


def register_extractor_tools(server: FastMCP, new_database: DatabaseProvider) -> None:
    """Register extractor CRUD, portability, result, and dry-run tools."""

    @server.tool()
    def create_extractor(
        name: str,
        scope_kind: str,
        scope_value: str,
        rule_source: str,
    ) -> dict[str, Any]:
        """Create and compile-validate an HXL extractor before persisting it.

        rule_source is HXL, which shares no syntax with CSS, JSON, jq or XPath.
        Read the hxl://grammar resource for the grammar and operator table, and
        hxl://examples for production rules to imitate. A rule not wrapped in
        `extract "<name>" { ... }` will not compile.

        Invalid rules are rejected here with line-level detail rather than
        failing later against a page. After creating one, call
        dry_run_extractor to check the per-field coverage report.
        """
        database = new_database()
        try:
            definition = _extraction_service(database).create_extractor(
                name=name,
                scope_kind=scope_kind,
                scope_value=scope_value,
                rule_source=rule_source,
            )
            return ExtractorResponse.from_definition(definition).model_dump(mode="json")
        finally:
            database.close()

    @server.tool()
    def update_extractor(
        extractor_id: int,
        name: str | None = None,
        scope_kind: str | None = None,
        scope_value: str | None = None,
        rule_source: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Update supplied extractor fields in place, revalidating rules and scope."""
        database = new_database()
        try:
            definition = _extraction_service(database).update_extractor(
                extractor_id,
                name=name,
                scope_kind=scope_kind,
                scope_value=scope_value,
                rule_source=rule_source,
                enabled=enabled,
            )
            return ExtractorResponse.from_definition(definition).model_dump(mode="json")
        finally:
            database.close()

    @server.tool()
    def delete_extractor(extractor_id: int) -> dict[str, Any]:
        """Delete an extractor and its cascading stored extraction results."""
        database = new_database()
        try:
            _extraction_service(database).delete_extractor(extractor_id)
            return {"deleted": True, "extractor_id": extractor_id}
        finally:
            database.close()

    @server.tool()
    def list_extractors() -> dict[str, Any]:
        """List the configured HXL extractors and the URL scope each one matches."""
        database = new_database()
        try:
            definitions = _extraction_service(database).list_extractors()
        finally:
            database.close()
        return {
            "extractors": [
                {
                    "id": definition.id,
                    "name": definition.name,
                    "scope_kind": definition.scope.kind.value,
                    "scope_value": definition.scope.value,
                    "enabled": definition.enabled,
                }
                for definition in definitions
            ]
        }

    @server.tool()
    def export_extractor(extractor_id: int) -> dict[str, Any]:
        """Export one extractor as a portable single-item bundle."""
        database = new_database()
        try:
            return _extraction_service(database).export_extractor(extractor_id)
        finally:
            database.close()

    @server.tool()
    def export_extractors() -> dict[str, Any]:
        """Export every extractor, ordered by name, as one portable bundle."""
        database = new_database()
        try:
            return _extraction_service(database).export_all_extractors()
        finally:
            database.close()

    @server.tool()
    def import_extractors(
        bundle: dict[str, Any], on_conflict: str = "skip", dry_run: bool = False
    ) -> dict[str, Any]:
        """Import an extractor bundle with all-or-nothing validation."""
        database = new_database()
        try:
            return _extraction_service(database).import_extractors(
                bundle, on_conflict=on_conflict, dry_run=dry_run
            )
        finally:
            database.close()

    @server.tool()
    def get_extraction_results(content_id: int) -> dict[str, Any]:
        """Return stored structured extraction results for one capture."""
        database = new_database()
        try:
            service = _extraction_service(database)
            results = service.list_results_for_capture(content_id)
            url = database.get_scrap_url(content_id)
        finally:
            database.close()
        return {
            "content_id": content_id,
            "results": [
                {
                    "extractor_id": result.extractor_id,
                    "rule_hash": result.rule_hash,
                    "records": result.records,
                    "errors": result.errors,
                    "dropped": result.dropped,
                    "created_at": str(result.created_at) if result.created_at else None,
                }
                for result in results
            ],
            "provenance": provenance(source_url=url),
        }

    @server.tool()
    def dry_run_extractor(extractor_id: int, content_id: int) -> dict[str, Any]:
        """Execute one extractor against a stored capture without persisting anything."""
        database = new_database()
        try:
            outcome = _extraction_service(database).test_extractor(
                extractor_id, content_id=content_id
            )
        finally:
            database.close()
        return {
            "extractor_id": extractor_id,
            "content_id": content_id,
            "records": outcome.records,
            "errors": outcome.errors,
            "dropped": outcome.dropped,
            "rule_hash": outcome.rule_hash,
            "coverage_report": outcome.coverage_report,
        }
