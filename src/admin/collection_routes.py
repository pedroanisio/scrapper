"""Flask admin routes for capture collections."""

from collections.abc import Callable
from typing import Any

from flask import Flask, abort, flash, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from src.application.collection import (
    CollectionNotFound,
    add_capture_to_collection,
    exclude_capture_from_collection,
    remove_capture_from_collection,
    resolve_collection_request,
)
from src.db.collection_repositories import DuplicateCollectionName
from src.domain.collection import InvalidCollection


def register_collection_routes(
    app: Flask,
    *,
    collection_repository_provider: Callable[[], Any],
    database_provider: Callable[[], Any],
) -> None:
    """Register collection browsing and membership-edit routes."""

    def _scrap_id_from_form() -> int:
        raw = request.form.get("scrap_id", "").strip()
        if not raw.isdigit():
            raise ValueError("scrap_id must be numeric")
        return int(raw)

    @app.get("/collections")
    def collections_list() -> str:
        repository = collection_repository_provider()
        rows = []
        for collection in repository.list_all():
            assert collection.id is not None
            rows.append(
                {
                    "collection": collection,
                    "kind": repository.membership_kind(collection.id),
                    "member_count": repository.count_members(collection.id),
                }
            )
        return render_template("collections.html", rows=rows)

    @app.route("/collections/new", methods=["GET", "POST"])
    def collection_new() -> str | Response:
        if request.method == "POST":
            name = request.form.get("name", "")
            description = request.form.get("description", "").strip() or None
            scope_kind = request.form.get("scope_kind", "").strip() or None
            scope_value = request.form.get("scope_value", "").strip() or None
            values = {
                "name": name,
                "description": description or "",
                "scope_kind": scope_kind or "",
                "scope_value": scope_value or "",
            }
            try:
                scope = resolve_collection_request(scope_kind=scope_kind, scope_value=scope_value)
                created = collection_repository_provider().add(
                    name=name, description=description, scope=scope
                )
            except DuplicateCollectionName as exc:
                return render_template(
                    "collection_form.html",
                    error=f"collection name already in use: {exc}",
                    values=values,
                )
            except (InvalidCollection, ValueError) as exc:
                return render_template("collection_form.html", error=str(exc), values=values)
            flash(f"Collection '{created.name}' created.", "success")
            return redirect(url_for("collection_detail", collection_id=created.id))
        return render_template("collection_form.html", error=None, values={})

    @app.get("/collections/<int:collection_id>")
    def collection_detail(collection_id: int) -> str:
        repository = collection_repository_provider()
        collection = repository.get(collection_id)
        if collection is None:
            abort(404)
        return render_template(
            "collection_detail.html",
            collection=collection,
            kind=repository.membership_kind(collection_id),
            members=repository.list_members(collection_id),
        )

    @app.post("/collections/<int:collection_id>/pin")
    def collection_pin(collection_id: int) -> Response:
        repository = collection_repository_provider()
        try:
            add_capture_to_collection(
                collection_id,
                _scrap_id_from_form(),
                store=repository,
                captures=database_provider(),
            )
            flash("Capture pinned.", "success")
        except CollectionNotFound:
            abort(404)
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("collection_detail", collection_id=collection_id))

    @app.post("/collections/<int:collection_id>/exclude")
    def collection_exclude(collection_id: int) -> Response:
        repository = collection_repository_provider()
        try:
            exclude_capture_from_collection(
                collection_id,
                _scrap_id_from_form(),
                store=repository,
                captures=database_provider(),
            )
            flash("Capture excluded.", "success")
        except CollectionNotFound:
            abort(404)
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("collection_detail", collection_id=collection_id))

    @app.post("/collections/<int:collection_id>/clear")
    def collection_clear(collection_id: int) -> Response:
        repository = collection_repository_provider()
        try:
            cleared = remove_capture_from_collection(
                collection_id, _scrap_id_from_form(), store=repository
            )
        except CollectionNotFound:
            abort(404)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("collection_detail", collection_id=collection_id))
        flash("Edit cleared." if cleared else "No hand edit to clear.", "success")
        return redirect(url_for("collection_detail", collection_id=collection_id))

    @app.post("/collections/<int:collection_id>/delete")
    def collection_delete(collection_id: int) -> Response:
        if not collection_repository_provider().delete(collection_id):
            abort(404)
        flash("Collection deleted.", "success")
        return redirect(url_for("collections_list"))
