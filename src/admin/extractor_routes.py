"""Flask admin routes for HXL extractor management."""

import json
from collections.abc import Callable
from typing import Any

from flask import Flask, abort, flash, redirect, render_template, request, url_for
from flask import Response as FlaskResponse
from werkzeug.wrappers import Response

from src.application.extraction import CaptureNotFound, ExtractorNotFound
from src.application.extraction.use_cases import ImportConflictError, UnsupportedBundleFormat
from src.domain.extraction.model import (
    DuplicateExtractorName,
    InvalidHxlRule,
    InvalidUrlScope,
)


def register_extractor_routes(
    app: Flask,
    *,
    extraction_service_provider: Callable[[], Any],
    database_provider: Callable[[], Any],
    form_values: Callable[[], dict[str, str]],
    form_error: Callable[[Exception], str],
    bundle_download: Callable[[dict[str, Any], str], FlaskResponse],
) -> None:
    """Register extractor CRUD, portability, result, and dry-run routes."""

    @app.get("/extractors")
    def extractors_list() -> str:
        return render_template(
            "extractors.html", extractors=extraction_service_provider().list_extractors()
        )

    @app.get("/extractors/export")
    def extractors_export() -> FlaskResponse:
        bundle = extraction_service_provider().export_all_extractors()
        stamp = str(bundle.get("exported_at", ""))[:10].replace("-", "")
        return bundle_download(bundle, f"scrapper-extractors-{stamp}.json")

    @app.get("/extractors/<int:extractor_id>/export")
    def extractor_export(extractor_id: int) -> FlaskResponse | Response:
        try:
            bundle = extraction_service_provider().export_extractor(extractor_id)
        except ExtractorNotFound:
            abort(404)
        name = bundle["extractors"][0]["name"]
        return bundle_download(bundle, f"scrapper-extractor-{name}.json")

    @app.route("/extractors/import", methods=["GET", "POST"])
    def extractors_import() -> str | Response:
        if request.method == "GET":
            return render_template("extractor_import.html", report=None, error=None)
        upload = request.files.get("bundle")
        if upload is None or not upload.filename:
            return render_template(
                "extractor_import.html", report=None, error="Choose a bundle file to import."
            )
        on_conflict = request.form.get("on_conflict", "skip")
        dry_run = request.form.get("dry_run") == "on"
        try:
            bundle = json.loads(upload.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return render_template(
                "extractor_import.html", report=None, error=f"Not valid JSON: {exc}"
            )
        try:
            report = extraction_service_provider().import_extractors(
                bundle, on_conflict=on_conflict, dry_run=dry_run
            )
        except (
            UnsupportedBundleFormat,
            ImportConflictError,
            InvalidHxlRule,
            InvalidUrlScope,
            DuplicateExtractorName,
            ValueError,
        ) as exc:
            return render_template("extractor_import.html", report=None, error=form_error(exc))
        if not dry_run:
            flash(
                f"Imported: {report['created']} created, {report['replaced']} replaced, "
                f"{report['skipped']} skipped.",
                "success",
            )
        return render_template("extractor_import.html", report=report, error=None)

    @app.route("/extractors/new", methods=["GET", "POST"])
    def extractor_new() -> str | Response:
        if request.method == "GET":
            return render_template("extractor_form.html", definition=None, values={}, error=None)
        values = form_values()
        try:
            definition = extraction_service_provider().create_extractor(
                name=values["name"],
                scope_kind=values["scope_kind"],
                scope_value=values["scope_value"],
                rule_source=values["rule_source"],
            )
        except (InvalidHxlRule, InvalidUrlScope, DuplicateExtractorName, ValueError) as exc:
            return render_template(
                "extractor_form.html", definition=None, values=values, error=form_error(exc)
            )
        flash(f"Extractor “{definition.name}” created.", "success")
        return redirect(url_for("extractors_list"))

    @app.route("/extractors/<int:extractor_id>/edit", methods=["GET", "POST"])
    def extractor_edit(extractor_id: int) -> str | Response:
        service = extraction_service_provider()
        try:
            definition = service.get_extractor(extractor_id)
        except ExtractorNotFound:
            abort(404)
        if request.method == "GET":
            values = {
                "name": definition.name,
                "scope_kind": definition.scope.kind.value,
                "scope_value": definition.scope.value,
                "rule_source": definition.rule.source,
            }
            return render_template(
                "extractor_form.html", definition=definition, values=values, error=None
            )
        values = form_values()
        try:
            service.update_extractor(
                extractor_id,
                name=values["name"],
                scope_kind=values["scope_kind"],
                scope_value=values["scope_value"],
                rule_source=values["rule_source"],
            )
        except (InvalidHxlRule, InvalidUrlScope, DuplicateExtractorName, ValueError) as exc:
            return render_template(
                "extractor_form.html",
                definition=definition,
                values=values,
                error=form_error(exc),
            )
        flash(f"Extractor “{values['name']}” updated.", "success")
        return redirect(url_for("extractors_list"))

    @app.post("/extractors/<int:extractor_id>/toggle")
    def extractor_toggle(extractor_id: int) -> Response:
        service = extraction_service_provider()
        try:
            definition = service.get_extractor(extractor_id)
            service.update_extractor(extractor_id, enabled=not definition.enabled)
        except ExtractorNotFound:
            abort(404)
        state = "disabled" if definition.enabled else "enabled"
        flash(f"Extractor “{definition.name}” {state}.", "success")
        return redirect(url_for("extractors_list"))

    @app.post("/extractors/<int:extractor_id>/delete")
    def extractor_delete(extractor_id: int) -> Response:
        service = extraction_service_provider()
        try:
            service.delete_extractor(extractor_id)
        except ExtractorNotFound:
            abort(404)
        flash(f"Extractor #{extractor_id} and its stored results were deleted.", "success")
        return redirect(url_for("extractors_list"))

    @app.route("/extractors/<int:extractor_id>/test", methods=["GET", "POST"])
    def extractor_test(extractor_id: int) -> str:
        service = extraction_service_provider()
        try:
            definition = service.get_extractor(extractor_id)
        except ExtractorNotFound:
            abort(404)
        outcome, error, records_json = None, None, None
        content_id = request.form.get("content_id", type=int)
        if request.method == "POST":
            if content_id is None:
                error = "capture not found: a numeric content_id is required"
            else:
                try:
                    outcome = service.test_extractor(extractor_id, content_id=content_id)
                    records_json = json.dumps(outcome.records, ensure_ascii=False, indent=2)
                except CaptureNotFound as exc:
                    error = str(exc)
        return render_template(
            "extractor_test.html",
            definition=definition,
            recent=database_provider().list_scrap_summaries(page=1, per_page=15),
            outcome=outcome,
            records_json=records_json,
            error=error,
            content_id=content_id,
        )
