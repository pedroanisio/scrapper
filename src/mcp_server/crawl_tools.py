"""MCP tools for depth-bounded crawls."""

from typing import Any

from mcp.server.fastmcp import FastMCP

from src.api.crawl_schemas import CrawlCaptureResponse, CrawlResponse
from src.application.crawl import resolve_crawl_request
from src.application.crawl import start_crawl as start_crawl_use_case
from src.config import settings
from src.db.crawl_repositories import build_crawl_repository, ensure_crawl_schema
from src.domain.capture_job import CaptureState
from src.domain.crawl_job import CrawlState, InvalidCrawlTransition
from src.mcp_server.tool_support import DatabaseProvider


def register_crawl_tools(server: FastMCP, new_database: DatabaseProvider) -> None:
    """Register depth-bounded crawl tools."""

    @server.tool()
    def start_crawl(
        seed_url: str,
        max_depth: int,
        scope_kind: str | None = None,
        scope_value: str | None = None,
        max_pages: int | None = None,
        respect_robots: bool | None = None,
    ) -> dict[str, Any]:
        """Start a depth-bounded crawl and enqueue its seed capture.

        max_depth is the number of link-following hops from the seed (0 captures
        only the seed). Scope defaults to the seed's registrable domain — a
        same-site crawl — when scope_kind/scope_value are omitted. respect_robots
        (default: server config) honors robots.txt Disallow rules and Crawl-delay
        for discovered links. This mirrors POST /crawls and leaves identical
        durable state.
        """
        try:
            scope, pages = resolve_crawl_request(
                seed_url=seed_url,
                max_depth=max_depth,
                scope_kind=scope_kind,
                scope_value=scope_value,
                max_pages=max_pages,
                max_depth_limit=settings.crawl_max_depth_limit,
                default_max_pages=settings.crawl_default_max_pages,
                max_pages_limit=settings.crawl_max_pages_limit,
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        robots = settings.crawl_respect_robots if respect_robots is None else respect_robots
        database = new_database()
        try:
            ensure_crawl_schema(database)
            crawl, capture = start_crawl_use_case(
                seed_url=seed_url,
                max_depth=max_depth,
                scope=scope,
                max_pages=pages,
                database=database,
                crawl_repo=build_crawl_repository(database),
                respect_robots=robots,
            )
            return {
                "crawl": CrawlResponse.from_crawl(crawl).model_dump(mode="json"),
                "seed_capture_id": capture.id,
            }
        finally:
            database.close()

    @server.tool()
    def get_crawl(crawl_id: int) -> dict[str, Any]:
        """Return one crawl's configuration and derived progress counts.

        ``crawl.awaiting_human`` counts captures parked on an anti-bot
        challenge or login. A crawl still in state ``running`` with a non-zero
        count is blocked on a human rather than on the workers: no new URLs can
        be admitted until an operator resolves those interaction sessions.
        A ``running`` crawl with no queued or navigating captures and a zero
        count is settled to ``completed`` (or ``failed``, when no page was ever
        captured) by the periodic settle sweep.
        """
        database = new_database()
        try:
            ensure_crawl_schema(database)
            repository = build_crawl_repository(database)
            crawl = repository.get(crawl_id)
            if crawl is None:
                raise LookupError(f"crawl {crawl_id} not found")
            state_counts = repository.state_counts(crawl_id)
            parked = state_counts.get(CaptureState.AWAITING_HUMAN.value, 0)
            return {
                "crawl": CrawlResponse.from_crawl(crawl, awaiting_human=parked).model_dump(
                    mode="json"
                ),
                "urls_total": repository.count_urls(crawl_id),
                "state_counts": state_counts,
            }
        finally:
            database.close()

    @server.tool()
    def list_crawl_captures(crawl_id: int, page: int = 1, per_page: int = 50) -> dict[str, Any]:
        """List a crawl's admitted URLs and their capture state, by depth."""
        database = new_database()
        try:
            ensure_crawl_schema(database)
            repository = build_crawl_repository(database)
            if repository.get(crawl_id) is None:
                raise LookupError(f"crawl {crawl_id} not found")
            rows = repository.list_captures(crawl_id, page, per_page)
            captures = [CrawlCaptureResponse.from_row(row).model_dump(mode="json") for row in rows]
            return {
                "captures": captures,
                "total": len(captures),
                "page": page,
                "per_page": per_page,
            }
        finally:
            database.close()

    @server.tool()
    def cancel_crawl(crawl_id: int) -> dict[str, Any]:
        """Cancel a running crawl; already-queued captures still finish."""
        database = new_database()
        try:
            ensure_crawl_schema(database)
            repository = build_crawl_repository(database)
            if repository.get(crawl_id) is None:
                raise LookupError(f"crawl {crawl_id} not found")
            try:
                cancelled = repository.set_state(crawl_id, CrawlState.CANCELLED)
            except InvalidCrawlTransition as exc:
                raise ValueError("crawl is already finished") from exc
            assert cancelled is not None
            return CrawlResponse.from_crawl(cancelled).model_dump(mode="json")
        finally:
            database.close()
