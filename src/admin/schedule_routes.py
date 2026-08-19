"""Flask admin routes for recurring refetch schedules."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from flask import Flask, abort, flash, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from src.db.schedule_repositories import DuplicateSchedule
from src.domain.schedule import InvalidCronExpression, RefetchSchedule


def register_schedule_routes(
    app: Flask,
    *,
    repository_provider: Callable[[], Any],
    cron_presets: tuple[tuple[str, str], ...],
    run_history_limit: int,
) -> None:
    """Register recurring-refetch schedule routes."""

    @app.get("/schedules")
    def schedules_list() -> str:
        repository = repository_provider()
        return render_template("schedules.html", schedules=repository.list_all())

    @app.route("/schedules/new", methods=["GET", "POST"])
    def schedule_new() -> str | Response:
        if request.method == "POST":
            url = request.form.get("url", "").strip()
            cron = request.form.get("cron", "").strip()
            try:
                schedule = RefetchSchedule.create(url=url, cron=cron, now=datetime.now(UTC))
            except (InvalidCronExpression, ValueError) as exc:
                # Re-render with the submitted values so nothing is retyped.
                return render_template(
                    "schedule_form.html",
                    presets=cron_presets,
                    error=str(exc),
                    values={"url": url, "cron": cron},
                )
            try:
                repository_provider().add(schedule)
            except DuplicateSchedule as exc:
                flash(str(exc), "error")
                return redirect(url_for("schedule_new"))
            flash(f"Scheduled {schedule.url} — next run {schedule.next_run_at}.", "success")
            return redirect(url_for("schedules_list"))
        return render_template("schedule_form.html", presets=cron_presets, values={})

    @app.route("/schedules/<int:schedule_id>/edit", methods=["GET", "POST"])
    def schedule_edit(schedule_id: int) -> str | Response:
        repository = repository_provider()
        schedule = repository.get(schedule_id)
        if schedule is None:
            abort(404)

        error: str | None = None
        if request.method == "POST":
            cron = request.form.get("cron", "").strip()
            try:
                updated = schedule.with_cron(cron, now=datetime.now(UTC))
            except (InvalidCronExpression, ValueError) as exc:
                error = str(exc)
            else:
                repository.save(updated)
                flash(f"Cadence updated to “{cron}”.", "success")
                return redirect(url_for("schedules_list"))

        return render_template(
            "schedule_form.html",
            presets=cron_presets,
            schedule=schedule,
            error=error,
            values={"url": schedule.url, "cron": str(schedule.cron)},
            runs=repository.list_runs(schedule_id, run_history_limit),
        )

    @app.post("/schedules/<int:schedule_id>/toggle")
    def schedule_toggle(schedule_id: int) -> Response:
        repository = repository_provider()
        schedule = repository.get(schedule_id)
        if schedule is None:
            abort(404)
        # Resuming re-arms from now, so a long pause never fires a backlog.
        updated = schedule.disable() if schedule.enabled else schedule.enable(now=datetime.now(UTC))
        repository.save(updated)
        flash(
            f"Schedule #{schedule_id} {'paused' if schedule.enabled else 'resumed'}.",
            "success",
        )
        return redirect(url_for("schedules_list"))

    @app.post("/schedules/<int:schedule_id>/delete")
    def schedule_delete(schedule_id: int) -> Response:
        repository = repository_provider()
        if not repository.delete(schedule_id):
            abort(404)
        flash(f"Schedule #{schedule_id} and its run history were deleted.", "success")
        return redirect(url_for("schedules_list"))
