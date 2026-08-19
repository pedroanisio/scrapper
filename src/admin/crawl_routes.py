"""Flask admin routes for depth-bounded crawls."""

from collections.abc import Callable
from typing import Any

from flask import Flask, abort, flash, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from src.application.crawl import resolve_crawl_request, start_crawl
from src.config import settings
from src.domain.crawl_job import CrawlState, InvalidCrawlTransition


def register_crawl_routes(
    app: Flask,
    *,
    repository_provider: Callable[[], Any],
    database_provider: Callable[[], Any],
    stall_classifier: Callable[..., str | None],
    page_size_provider: Callable[[], int],
) -> None:
    """Register depth-bounded crawl routes."""

    @app.get("/crawls")
    def crawls_list() -> str:
        repository = repository_provider()
        # A running crawl parked on a challenge looks identical to a healthy
        # one from the index; the count is what makes it actionable here
        # instead of only on the detail page.
        return render_template(
            "crawls.html",
            crawls=repository.list_all(),
            awaiting_human=repository.awaiting_human_counts(),
        )

    @app.route("/crawls/new", methods=["GET", "POST"])
    def crawl_new() -> str | Response:
        limits = {
            "max_depth_limit": settings.crawl_max_depth_limit,
            "default_max_pages": settings.crawl_default_max_pages,
            "max_pages_limit": settings.crawl_max_pages_limit,
        }
        if request.method == "POST":
            seed_url = request.form.get("seed_url", "").strip()
            depth_raw = request.form.get("max_depth", "").strip()
            pages_raw = request.form.get("max_pages", "").strip()
            scope_kind = request.form.get("scope_kind", "").strip() or None
            scope_value = request.form.get("scope_value", "").strip() or None
            respect_robots = "respect_robots" in request.form
            values = {
                "seed_url": seed_url,
                "max_depth": depth_raw,
                "max_pages": pages_raw,
                "scope_kind": scope_kind or "",
                "scope_value": scope_value or "",
                "respect_robots": respect_robots,
            }
            try:
                max_depth = int(depth_raw)
                max_pages = int(pages_raw) if pages_raw else None
            except ValueError:
                return render_template(
                    "crawl_form.html",
                    limits=limits,
                    error="max_depth and max_pages must be whole numbers",
                    values=values,
                )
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
                return render_template(
                    "crawl_form.html", limits=limits, error=str(exc), values=values
                )
            database = database_provider()
            crawl, _ = start_crawl(
                seed_url=seed_url,
                max_depth=max_depth,
                scope=scope,
                max_pages=pages,
                database=database,
                crawl_repo=repository_provider(),
                respect_robots=respect_robots,
            )
            flash(f"Started crawl #{crawl.id} from {seed_url}.", "success")
            return redirect(url_for("crawl_detail", crawl_id=crawl.id))
        return render_template(
            "crawl_form.html",
            limits=limits,
            values={"respect_robots": settings.crawl_respect_robots},
        )

    @app.get("/crawls/<int:crawl_id>")
    def crawl_detail(crawl_id: int) -> str:
        repository = repository_provider()
        crawl = repository.get(crawl_id)
        if crawl is None:
            abort(404)
        page = max(request.args.get("page", 1, type=int) or 1, 1)
        urls_total = repository.count_urls(crawl_id)
        state_counts = repository.state_counts(crawl_id)
        stalled = stall_classifier(
            crawl,
            state_counts,
            frontier_exhausted=repository.frontier_is_exhausted(
                crawl_id, crawl.max_depth, crawl.max_pages
            ),
        )
        return render_template(
            "crawl_detail.html",
            crawl=crawl,
            urls_total=urls_total,
            state_counts=state_counts,
            stalled=stalled,
            # Named so the banner can link straight to the resolution UI.
            blocked_captures=(
                repository.list_blocked_captures(crawl_id) if stalled == "awaiting_human" else []
            ),
            captures=repository.list_captures(crawl_id, page, page_size_provider()),
            page=page,
            pages=max(-(-urls_total // page_size_provider()), 1),
        )

    @app.post("/crawls/<int:crawl_id>/cancel")
    def crawl_cancel(crawl_id: int) -> Response:
        repository = repository_provider()
        if repository.get(crawl_id) is None:
            abort(404)
        try:
            repository.set_state(crawl_id, CrawlState.CANCELLED)
        except InvalidCrawlTransition:
            flash(f"Crawl #{crawl_id} is already finished.", "error")
            return redirect(url_for("crawl_detail", crawl_id=crawl_id))
        flash(f"Crawl #{crawl_id} cancelled; queued captures still finish.", "success")
        return redirect(url_for("crawl_detail", crawl_id=crawl_id))
