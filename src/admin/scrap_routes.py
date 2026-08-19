"""Flask admin routes for stored captures and retrieval."""

import json
import logging
from collections.abc import Callable
from typing import Any

from flask import Flask, abort, flash, g, redirect, render_template, request, url_for
from flask import Response as FlaskResponse
from werkzeug.wrappers import Response

from src.application.extraction import ExtractorNotFound
from src.application.rag_use_cases import RetrievalUnavailable, index_status, semantic_search
from src.db.markdown_repositories import build_markdown_repository

logger = logging.getLogger(__name__)


def register_scrap_routes(
    app: Flask,
    *,
    database_provider: Callable[[], Any],
    embedder_provider: Callable[[], Any],
    evidence_store_provider: Callable[[], Any],
    extraction_service_provider: Callable[[], Any],
    scrap_to_dict: Callable[[tuple[Any, ...]], dict[str, Any]],
    content_preview_chars: int,
) -> None:
    """Register database lifecycle, dashboard, and stored-capture routes."""

    @app.teardown_appcontext
    def close_db(exception: BaseException | None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.get("/")
    def dashboard() -> str:
        db = database_provider()
        total = db.count_scraps()
        extracted = db.count_extracted_texts()
        return render_template(
            "dashboard.html",
            total=total,
            extracted=extracted,
            missing=total - extracted,
            recent=db.list_scrap_summaries(page=1, per_page=10),
        )

    @app.get("/search")
    def semantic_search_page() -> str:
        """Search captured pages by meaning, showing citable passages.

        An unavailable index is explained on the page rather than raised: this
        is the surface an operator uses to find out *whether* retrieval works,
        so a 500 would answer the question with a stack trace.
        """
        query = request.args.get("q", "").strip()
        database = database_provider()
        embedder = embedder_provider()
        status = index_status(database, embedder=embedder)  # type: ignore[arg-type]
        hits: list[object] = []
        error: str | None = None
        if query:
            try:
                hits = list(
                    semantic_search(
                        query,
                        database=database,
                        embedder=embedder,  # type: ignore[arg-type]
                        limit=20,
                    )
                )
            except RetrievalUnavailable as exc:
                error = str(exc)
            except ValueError as exc:
                error = str(exc)
        return render_template(
            "rag_search.html", query=query, hits=hits, status=status, error=error
        )

    @app.get("/scraps")
    def scraps() -> str:
        query = request.args.get("q", "").strip() or None
        page = max(request.args.get("page", 1, type=int) or 1, 1)
        per_page = 20
        db = database_provider()
        total = db.count_scraps(query)
        return render_template(
            "scraps.html",
            rows=db.list_scrap_summaries(page=page, per_page=per_page, url_contains=query),
            total=total,
            page=page,
            pages=max(-(-total // per_page), 1),
            query=query or "",
        )

    @app.get("/scraps/<int:scrap_id>")
    def scrap_detail(scrap_id: int) -> str:
        db = database_provider()
        row = db.get_scrap_by_id(scrap_id)
        if row is None:
            abort(404)
        scrap = scrap_to_dict(row)
        scrap["content_preview"] = scrap["content"][:content_preview_chars]
        scrap["content_truncated"] = len(scrap["content"]) > content_preview_chars
        capture = db.get_capture_for_scrap(scrap_id)
        service = extraction_service_provider()
        results = {
            result.extractor_id: result for result in service.list_results_for_capture(scrap_id)
        }
        extractor_rows = [
            {"extractor": definition, "result": results.get(definition.id or 0)}
            for definition in service.list_matching_extractors(scrap["url"])
        ]
        return render_template(
            "scrap_detail.html",
            scrap=scrap,
            text=db.get_extracted_text(scrap_id),
            markdown=build_markdown_repository(db).get(scrap_id),
            capture=capture,
            transitions=db.get_capture_transitions(capture.id) if capture else [],
            extractor_rows=extractor_rows,
            screenshot_url=evidence_store_provider().presigned_url(
                capture.screenshot_key if capture else None
            ),
        )

    @app.get("/scraps/<int:scrap_id>/download/html")
    def download_html(scrap_id: int) -> FlaskResponse:
        content = database_provider().get_html_content(scrap_id)
        if content is None:
            abort(404)
        return FlaskResponse(
            content,
            mimetype="text/html",
            headers={"Content-Disposition": f"attachment; filename=scrap-{scrap_id}.html"},
        )

    @app.get("/scraps/<int:scrap_id>/download/text")
    def download_text(scrap_id: int) -> FlaskResponse:
        text = database_provider().get_extracted_text(scrap_id)
        if text is None:
            abort(404)
        return FlaskResponse(
            text,
            mimetype="text/plain",
            headers={"Content-Disposition": f"attachment; filename=scrap-{scrap_id}.txt"},
        )

    @app.get("/scraps/<int:scrap_id>/download/markdown")
    def download_markdown(scrap_id: int) -> FlaskResponse:
        """Serve the structured rendering, or 404 when it was never generated."""
        markdown = build_markdown_repository(database_provider()).get(scrap_id)
        if markdown is None:
            abort(404)
        return FlaskResponse(
            markdown,
            mimetype="text/markdown",
            headers={"Content-Disposition": f"attachment; filename=scrap-{scrap_id}.md"},
        )

    @app.get("/scraps/<int:scrap_id>/extractions/<int:extractor_id>/download")
    def download_extraction(scrap_id: int, extractor_id: int) -> FlaskResponse:
        service = extraction_service_provider()
        stored = service.list_results_for_capture(scrap_id)
        result = next((r for r in stored if r.extractor_id == extractor_id), None)
        if result is None:
            abort(404)
        try:
            extractor_name = service.get_extractor(extractor_id).name
        except ExtractorNotFound:
            extractor_name = None
        payload = {
            "scrap_id": result.scrap_id,
            "extractor_id": result.extractor_id,
            "extractor_name": extractor_name,
            "rule_hash": result.rule_hash,
            "created_at": str(result.created_at) if result.created_at else None,
            "records": result.records,
            "errors": result.errors,
            "dropped": result.dropped,
        }
        return FlaskResponse(
            json.dumps(payload, ensure_ascii=False, indent=2),
            mimetype="application/json",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=scrap-{scrap_id}-extractor-{extractor_id}.json"
                )
            },
        )

    @app.post("/scraps/<int:scrap_id>/delete")
    def delete_scrap(scrap_id: int) -> Response:
        if database_provider().delete_scrap(scrap_id):
            flash(f"Scrap {scrap_id} and its extracted text were deleted.", "success")
        else:
            flash(f"Scrap {scrap_id} was not found.", "error")
        return redirect(url_for("scraps"))

    @app.post("/scraps/<int:scrap_id>/requeue")
    def requeue_scrap(scrap_id: int) -> Response:
        db = database_provider()
        if db.get_scrap_by_id(scrap_id) is None:
            abort(404)
        try:
            event_id = db.enqueue_extraction(scrap_id)
            if event_id is None:
                raise LookupError("Capture record is missing")
            flash(
                f"Scrap {scrap_id} durably queued for text extraction (outbox #{event_id}).",
                "success",
            )
        except Exception:
            logger.exception("Failed to persist extraction request for scrap %s", scrap_id)
            flash("Could not persist the extraction request — nothing was queued.", "error")
        return redirect(url_for("scrap_detail", scrap_id=scrap_id))
