"""MCP tools for semantic retrieval and index health."""

from typing import Any

from mcp.server.fastmcp import FastMCP

from src.application.rag_use_cases import index_status, semantic_search
from src.mcp_server.tool_support import DatabaseProvider, EmbedderProvider, provenance


def register_retrieval_tools(
    server: FastMCP, new_database: DatabaseProvider, new_embedder: EmbedderProvider
) -> None:
    """Register semantic search over the capture index."""

    @server.tool()
    def search_semantic(query: str, limit: int = 8, min_score: float = 0.0) -> dict[str, Any]:
        """Search captured pages by meaning and return citable passages.

        Unlike search_captures, which matches URLs, this matches what a page
        says. Each hit names its capture_id, url and heading_trail, so an answer
        composed from these can attribute every claim. Pull the full document
        with get_text_content using the returned content_id.

        Raises rather than returning an empty list when the index does not exist
        or the embedding backend is unreachable: an empty result would be
        indistinguishable from "nothing matched".
        """
        database = new_database()
        try:
            hits = semantic_search(
                query,
                database=database,
                embedder=new_embedder(),
                limit=limit,
                min_score=min_score,
            )
        finally:
            database.close()
        return {
            "query": query,
            "results": [
                {
                    "content_id": hit.content_id,
                    "url": hit.url,
                    "ordinal": hit.ordinal,
                    "section": hit.section,
                    "heading_trail": list(hit.heading_trail),
                    "text": hit.text,
                    "score": hit.score,
                }
                for hit in hits
            ],
            "provenance": provenance(source_url=None),
        }

    @server.tool()
    def get_index_status() -> dict[str, Any]:
        """Report whether semantic search can answer, and how complete it is.

        Call this before trusting an empty search result: enabled=false means
        the index was never built, and embedder_available=false means the model
        is unreachable. Both differ from "the corpus has nothing to say".
        """
        database = new_database()
        try:
            status = index_status(database, embedder=new_embedder())
        finally:
            database.close()
        return {
            "enabled": status.enabled,
            "embedded_chunks": status.embedded_chunks,
            "pending_captures": status.pending_captures,
            "embedder_available": status.embedder_available,
            "is_ready": status.is_ready,
        }
