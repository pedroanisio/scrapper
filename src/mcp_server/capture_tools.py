"""MCP tools for capture submission, evidence, and human interaction."""

from typing import Any

from mcp.server.fastmcp import FastMCP

from src.application.interaction_use_cases import (
    cancel_interaction,
    resolve_interaction,
    start_interaction,
)
from src.config import settings
from src.db.markdown_repositories import build_markdown_repository
from src.mcp_server.tool_support import (
    DEFAULT_TEXT_SLICE_CHARS,
    DatabaseProvider,
    EvidenceProvider,
    GatewayProvider,
    capture_payload,
    interaction_payload,
    provenance,
)


def register_capture_tools(
    server: FastMCP,
    new_database: DatabaseProvider,
    new_interaction_gateway: GatewayProvider,
    new_evidence_store: EvidenceProvider,
) -> None:
    """Register capture, interaction, search, and text-reading tools."""

    @server.tool()
    def scrape_url(url: str) -> dict[str, Any]:
        """Queue a durable capture and return before browser work begins.

        Poll get_capture with the returned capture_id. Terminal evidence,
        including unresolved_resources, appears there after the capture worker
        has rendered the page.
        """
        database = new_database()
        try:
            capture, _event_id = database.enqueue_capture(url)
        finally:
            database.close()
        payload = capture_payload(capture)
        payload["status"] = "accepted"
        return payload

    @server.tool()
    def get_capture(capture_id: int) -> dict[str, Any]:
        """Return the durable workflow state and sanitized evidence of one capture."""
        database = new_database()
        try:
            capture = database.get_capture(capture_id)
        finally:
            database.close()
        if capture is None:
            raise LookupError(f"capture {capture_id} not found")
        payload = capture_payload(
            capture, screenshot_url=new_evidence_store().presigned_url(capture.screenshot_key)
        )
        if capture.final_url is not None or capture.outcome is not None:
            payload["provenance"] = provenance(
                source_url=capture.final_url or capture.requested_url,
                content_sha256=capture.content_sha256,
                captured_at=capture.updated_at,
            )
        return payload

    @server.tool()
    def start_capture_interaction(capture_id: int) -> dict[str, Any]:
        """Start a bounded noVNC handoff for a challenge-blocked capture.

        This never solves or bypasses a challenge. Give viewer_url only to an
        authorized human operator; it is sensitive and returned only once.
        """
        database = new_database()
        try:
            result = start_interaction(
                capture_id,
                database=database,
                gateway=new_interaction_gateway(),
                ttl_seconds=settings.interaction_session_ttl_seconds,
            )
            payload = interaction_payload(result.session)
            payload["viewer_url"] = result.viewer_url
            payload["viewer_url_sensitive"] = True
            return payload
        finally:
            database.close()

    @server.tool()
    def get_interaction_session(session_id: str) -> dict[str, Any]:
        """Inspect a human-interaction session without replaying viewer credentials."""
        database = new_database()
        try:
            session = database.get_interaction_session(session_id)
            if session is None:
                raise LookupError(f"interaction session {session_id} not found")
            return interaction_payload(session)
        finally:
            database.close()

    @server.tool()
    def resolve_capture_interaction(session_id: str) -> dict[str, Any]:
        """Import a human-cleared page into the normal capture/extraction pipeline."""
        database = new_database()
        try:
            result = resolve_interaction(
                session_id,
                database=database,
                gateway=new_interaction_gateway(),
            )
            return {
                "session": interaction_payload(result.session),
                "capture": capture_payload(result.capture),
                "content_id": result.content_id,
            }
        finally:
            database.close()

    @server.tool()
    def cancel_capture_interaction(session_id: str) -> dict[str, Any]:
        """Cancel an active visible-browser session and terminate its capture."""
        database = new_database()
        try:
            session = cancel_interaction(
                session_id,
                database=database,
                gateway=new_interaction_gateway(),
            )
            return interaction_payload(session)
        finally:
            database.close()

    @server.tool()
    def search_captures(
        url_contains: str | None = None, page: int = 1, per_page: int = 10
    ) -> dict[str, Any]:
        """List stored captures (summaries only, never page content), paginated."""
        database = new_database()
        try:
            rows = database.list_scrap_summaries(
                page=page, per_page=per_page, url_contains=url_contains
            )
            total = database.count_scraps(url_contains)
        finally:
            database.close()
        return {
            "results": [
                {
                    "content_id": row[0],
                    "url": row[1],
                    "captured_at": str(row[2]),
                    "size_chars": row[3],
                    "state": row[4].value,
                }
                for row in rows
            ],
            "total": total,
            "page": page,
            "per_page": per_page,
        }

    @server.tool()
    def get_text_content(
        content_id: int,
        start: int = 0,
        max_chars: int = DEFAULT_TEXT_SLICE_CHARS,
        format: str = "text",
    ) -> dict[str, Any]:
        """Return a slice of a capture's extracted text as untrusted content.

        Page through long documents with start/max_chars; truncated=true means
        more text remains after this slice. ``format="markdown"`` preserves
        document structure and fails explicitly when no markdown exists.
        """
        if format not in {"text", "markdown"}:
            raise ValueError("format must be 'text' or 'markdown'")
        database = new_database()
        try:
            text = (
                build_markdown_repository(database).get(content_id)
                if format == "markdown"
                else database.get_extracted_text(content_id)
            )
            url = database.get_scrap_url(content_id)
        finally:
            database.close()
        if not text or url is None:
            raise LookupError(f"{format} content for capture {content_id} not found")
        window = text[start : start + max_chars]
        return {
            "content_id": content_id,
            "url": url,
            "text": window,
            "format": format,
            "start": start,
            "returned_chars": len(window),
            "total_chars": len(text),
            "truncated": start + len(window) < len(text),
            "provenance": provenance(source_url=url),
        }
