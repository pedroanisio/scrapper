"""Flask admin routes for capture submission and human interaction."""

from collections.abc import Callable
from typing import Any

from flask import Flask, abort, flash, redirect, render_template, request, url_for
from werkzeug.wrappers import Response


def register_capture_routes(
    app: Flask,
    *,
    database_provider: Callable[[], Any],
    evidence_store_provider: Callable[[], Any],
    submitter: Callable[[str], tuple[int, str, int | None]],
    request_interaction: Callable[[int], tuple[int, dict[str, Any]]],
    resolve_interaction: Callable[[str], tuple[int, dict[str, Any]]],
    cancel_interaction: Callable[[str], tuple[int, dict[str, Any]]],
    api_detail: Callable[[object], str],
) -> None:
    """Register capture submission, status, and human-interaction routes."""

    @app.route("/scrape", methods=["GET", "POST"])
    def scrape_new() -> str | Response:
        if request.method == "POST":
            url = request.form.get("url", "").strip()
            if not url:
                flash("A URL is required.", "error")
            else:
                status, detail, capture_id = submitter(url)
                if status < 300:
                    flash(detail, "success")
                    if capture_id is not None:
                        return redirect(url_for("capture_status", capture_id=capture_id))
                    return redirect(url_for("scraps"))
                flash(f"[{status}] {detail}", "error")
            return redirect(url_for("scrape_new"))
        return render_template("scrape_new.html")

    @app.get("/captures/<int:capture_id>")
    def capture_status(capture_id: int) -> str:
        """Show queue progress and operator actions for one capture workflow."""
        capture = database_provider().get_capture(capture_id)
        if capture is None:
            abort(404)
        interaction = database_provider().get_open_interaction_session(capture_id)
        return render_template(
            "capture_status.html",
            capture=capture,
            interaction=interaction,
            viewer_url=None,
            screenshot_url=evidence_store_provider().presigned_url(capture.screenshot_key),
        )

    @app.post("/captures/<int:capture_id>/interaction")
    def capture_interaction_start(capture_id: int) -> str | Response:
        """Provision noVNC and show its viewer URL exactly once."""
        capture = database_provider().get_capture(capture_id)
        if capture is None:
            abort(404)
        status_code, payload = request_interaction(capture_id)
        if status_code >= 300:
            flash(f"[{status_code}] {api_detail(payload.get('detail'))}", "error")
            return redirect(url_for("capture_status", capture_id=capture_id))
        interaction = database_provider().get_interaction_session(
            str(payload.get("session_id", ""))
        )
        return render_template(
            "capture_status.html",
            capture=database_provider().get_capture(capture_id) or capture,
            interaction=interaction or payload,
            viewer_url=payload.get("viewer_url"),
        )

    @app.post("/captures/<int:capture_id>/interaction/<session_id>/resolve")
    def capture_interaction_resolve(capture_id: int, session_id: str) -> Response:
        status_code, payload = resolve_interaction(session_id)
        if status_code >= 300:
            flash(f"[{status_code}] {api_detail(payload.get('detail'))}", "error")
            return redirect(url_for("capture_status", capture_id=capture_id))
        flash("Visible page imported; extraction is queued.", "success")
        content_id = payload.get("content_id")
        if isinstance(content_id, int):
            return redirect(url_for("scrap_detail", scrap_id=content_id))
        return redirect(url_for("capture_status", capture_id=capture_id))

    @app.post("/captures/<int:capture_id>/interaction/<session_id>/cancel")
    def capture_interaction_cancel(capture_id: int, session_id: str) -> Response:
        status_code, payload = cancel_interaction(session_id)
        category = "success" if status_code < 300 else "error"
        detail = (
            "Interaction cancelled." if status_code < 300 else api_detail(payload.get("detail"))
        )
        flash(detail, category)
        return redirect(url_for("capture_status", capture_id=capture_id))
