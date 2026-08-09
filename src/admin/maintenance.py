"""Operator maintenance desk: see and clear work that stranded.

Several states in this system have no automatic escape. An interaction session
whose deadline passed stays ``active`` in PostgreSQL unless an operator happens
to call resolve, and because a partial unique index allows only one open session
per capture, that single row permanently blocks any further attempt on the page.
A capture whose extraction worker died stays ``extracting`` forever, and the
per-row requeue on the capture page cannot rescue it because ``EXTRACTING ->
CAPTURED`` is not a legal edge. Published outbox rows are never read again yet
are never deleted.

This module is the one place an operator can observe those conditions and clear
them. It deliberately owns no rendering rules and no state machine of its own:
every mutation goes through the same validated adapter methods the workers use,
so a maintenance action can never write a state the normal pipeline could not.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from flask import Flask, abort, current_app, flash, redirect, render_template, request, url_for
from flask import Response as FlaskResponse
from werkzeug.wrappers import Response

from src.admin.portability import DumpRejected, import_dump, stream_dump
from src.config import settings
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory
from src.domain.capture_job import CaptureRecord, CaptureState, InvalidCaptureTransition
from src.domain.interaction_session import InteractionSession, InteractionState

logger = logging.getLogger(__name__)

#: Stuck-state listings are diagnostic, not an inventory. A screenful is enough
#: to decide whether something is wrong; the counts carry the real magnitude.
STUCK_CAPTURE_LIMIT = 50

#: States a capture cannot leave without a worker that may never come back.
#: ``AWAITING_HUMAN`` is excluded on purpose: it is waiting for a person by
#: design, and the capture page already offers the interaction flow for it.
STRANDED_CAPTURE_STATES: tuple[CaptureState, ...] = (
    CaptureState.QUEUED,
    CaptureState.NAVIGATING,
    CaptureState.EXTRACTING,
)


@dataclass(frozen=True)
class StrandedSession:
    """One open interaction session paired with the verdict on its deadline."""

    session: InteractionSession
    is_expired: bool


def terminal_state_for_close(
    session: InteractionSession, intent: InteractionState
) -> InteractionState:
    """Choose a terminal state the session can legally reach.

    A session that never left ``requested`` — provisioning died before the
    browser came up — can only move to ``failed``; ``expired`` and ``cancelled``
    are reachable from ``active`` alone. Closing such a row is exactly what
    frees the capture, so the desk records the honest outcome rather than
    widening the state machine to accept a nicer-looking one.
    """
    if session.state is InteractionState.REQUESTED:
        return InteractionState.FAILED
    return intent


@dataclass(frozen=True)
class MaintenanceReport:
    """Everything the desk renders in one read-only pass."""

    sessions: tuple[StrandedSession, ...]
    stuck_captures: tuple[tuple[CaptureState, tuple[CaptureRecord, ...]], ...]
    pending_outbox: int
    awaiting_human: int = 0

    @property
    def expired_sessions(self) -> int:
        """Count sessions that are open but already past their deadline."""
        return sum(1 for entry in self.sessions if entry.is_expired)

    @property
    def stuck_capture_count(self) -> int:
        """Count every listed capture across all stranded states."""
        return sum(len(captures) for _, captures in self.stuck_captures)

    @property
    def is_clear(self) -> bool:
        """Report whether the desk found nothing needing an operator."""
        return not self.sessions and self.stuck_capture_count == 0


def build_report(database: IDatabase, *, now: datetime | None = None) -> MaintenanceReport:
    """Collect the current maintenance picture without mutating anything."""
    moment = now or datetime.now(UTC)
    sessions = tuple(
        StrandedSession(session=session, is_expired=session.is_expired(moment))
        for session in database.list_open_interaction_sessions()
    )
    stuck = tuple(
        (state, tuple(database.list_captures_in_state(state, STUCK_CAPTURE_LIMIT)))
        for state in STRANDED_CAPTURE_STATES
    )
    return MaintenanceReport(
        sessions=sessions,
        stuck_captures=tuple((state, captures) for state, captures in stuck if captures),
        pending_outbox=database.count_pending_outbox_events(),
        # Counted rather than listed: AWAITING_HUMAN is not a stranded state and
        # gets no per-row listing, but the operator still needs its magnitude to
        # decide whether the bulk action is worth taking.
        awaiting_human=database.count_captures_in_state(CaptureState.AWAITING_HUMAN),
    )


def reap_expired_sessions(database: IDatabase, *, now: datetime | None = None) -> int:
    """Close every open session past its deadline and report the count.

    Each row is closed independently so one failure cannot hide the rest: the
    adapter settles the session and its capture in a single transaction, and a
    row that raises is logged and skipped rather than aborting the sweep.
    """
    moment = now or datetime.now(UTC)
    reaped = 0
    for session in database.list_open_interaction_sessions():
        if not session.is_expired(moment):
            continue
        try:
            database.fail_interaction_session(
                session.id,
                terminal_state_for_close(session, InteractionState.EXPIRED),
                error_code="interaction_expired",
                message="Interaction session expired and was reaped by an operator.",
            )
        except Exception:
            logger.exception("Failed to reap interaction session %s", session.id)
            continue
        reaped += 1
    return reaped


def recover_stuck_capture(database: IDatabase, capture: CaptureRecord) -> int:
    """Return a stranded capture to the extraction queue.

    ``EXTRACTING`` has no edge back to ``CAPTURED``, so a capture abandoned by a
    dead extraction worker is first failed with an explicit reason. That keeps
    the state machine honest — the extraction really did not finish — and lands
    the row on ``FAILED``, from which the normal requeue path is legal.
    """
    if capture.scrap_id is None:
        raise LookupError("Capture has no stored page to re-extract")
    if capture.state is CaptureState.EXTRACTING:
        database.transition_capture(
            capture.id,
            CaptureState.FAILED,
            error_code="extraction_abandoned",
            message="Extraction did not finish; requeued from the maintenance desk.",
        )
    event_id = database.enqueue_extraction(capture.scrap_id)
    if event_id is None:
        raise LookupError("Capture record is missing")
    return event_id


def register_maintenance_routes(app: Flask, get_db: object) -> None:
    """Register the maintenance desk against the app's request-scoped database.

    ``get_db`` is passed in rather than imported to keep this module free of a
    circular import back into ``src.admin.app``.
    """
    resolve_db: object = get_db

    def database() -> IDatabase:
        return resolve_db()  # type: ignore[operator,no-any-return]

    def export_database_opener() -> Callable[[], IDatabase]:
        """Bind an adapter factory while the application context still exists.

        ``current_app`` is unavailable by the time a streamed body is consumed,
        so the ``DB_PROVIDER`` seam has to be read here, inside the request, and
        handed to the generator as a plain callable.
        """
        provider = current_app.config.get("DB_PROVIDER")
        if provider is not None:
            return provider  # type: ignore[no-any-return]
        return lambda: DatabaseFactory.from_settings(settings)

    @app.get("/maintenance")
    def maintenance() -> str:
        """Render the read-only picture of everything needing an operator.

        A degraded database must still render: this page is where an operator
        lands after an action fails, and answering with a 500 would hide the
        very message explaining what went wrong.
        """
        try:
            report = build_report(database())
        except Exception:
            logger.exception("Could not build the maintenance report")
            flash("Could not read maintenance state — the figures below are unavailable.", "error")
            report = MaintenanceReport(sessions=(), stuck_captures=(), pending_outbox=0)
        return render_template(
            "maintenance.html", report=report, stuck_capture_limit=STUCK_CAPTURE_LIMIT
        )

    @app.post("/maintenance/interaction-sessions/reap")
    def maintenance_reap_sessions() -> Response:
        """Close every interaction session whose deadline has passed."""
        try:
            reaped = reap_expired_sessions(database())
        except Exception:
            logger.exception("Interaction session reap failed")
            flash("Could not reap interaction sessions — nothing was changed.", "error")
            return redirect(url_for("maintenance"))
        if reaped:
            flash(
                f"Reaped {reaped} stranded interaction session"
                f"{'' if reaped == 1 else 's'}; their captures are free again.",
                "success",
            )
        else:
            flash("No stranded interaction sessions to reap.", "success")
        return redirect(url_for("maintenance"))

    @app.post("/maintenance/interaction-sessions/<session_id>/cancel")
    def maintenance_cancel_session(session_id: str) -> Response:
        """Close one named session, whether or not its deadline has passed."""
        db = database()
        session = db.get_interaction_session(session_id)
        if session is None:
            abort(404)
        if not session.is_open:
            flash(f"Session {session_id} is already closed.", "error")
            return redirect(url_for("maintenance"))
        try:
            db.fail_interaction_session(
                session_id,
                terminal_state_for_close(session, InteractionState.CANCELLED),
                error_code="operator_cancelled",
                message="Cancelled from the maintenance desk.",
            )
        except Exception:
            logger.exception("Failed to cancel interaction session %s", session_id)
            flash(f"Could not cancel session {session_id}.", "error")
            return redirect(url_for("maintenance"))
        flash(f"Session {session_id} cancelled; capture #{session.capture_id} is free.", "success")
        return redirect(url_for("maintenance"))

    @app.post("/maintenance/captures/<int:capture_id>/recover")
    def maintenance_recover_capture(capture_id: int) -> Response:
        """Requeue one stranded capture for extraction."""
        db = database()
        capture = db.get_capture(capture_id)
        if capture is None:
            abort(404)
        try:
            event_id = recover_stuck_capture(db, capture)
        except LookupError as exc:
            flash(f"Capture #{capture_id} has {exc}.", "error")
            return redirect(url_for("maintenance"))
        except InvalidCaptureTransition:
            flash(
                f"Capture #{capture_id} is in {capture.state} and cannot be requeued.",
                "error",
            )
            return redirect(url_for("maintenance"))
        except Exception:
            logger.exception("Failed to recover capture %s", capture_id)
            flash(f"Could not recover capture #{capture_id} — nothing was queued.", "error")
            return redirect(url_for("maintenance"))
        flash(
            f"Capture #{capture_id} requeued for extraction (outbox #{event_id}).",
            "success",
        )
        return redirect(url_for("maintenance"))

    @app.post("/maintenance/captures/fail-awaiting-human")
    def maintenance_fail_awaiting_human() -> Response:
        """Abandon every capture parked on a human challenge.

        Scoped strictly to ``AWAITING_HUMAN``. A queued or navigating capture
        may simply be mid-flight in a healthy worker, so failing those would
        race the pipeline rather than rescue anything; the per-row recovery
        above already covers captures a dead worker really did strand.

        The result is reversible — ``FAILED -> CAPTURED`` stays legal — so a
        page abandoned by mistake can be requeued rather than re-crawled.
        """
        try:
            failed = database().fail_captures_awaiting_human(
                error_code="abandoned_by_operator",
                message="Abandoned in bulk from the maintenance desk.",
            )
        except Exception:
            logger.exception("Bulk fail of awaiting-human captures failed")
            flash("Could not fail the parked captures — nothing was changed.", "error")
            return redirect(url_for("maintenance"))
        if failed:
            flash(
                f"Failed {failed} capture{'' if failed == 1 else 's'} awaiting a human. "
                "Each can still be requeued from its capture page.",
                "success",
            )
        else:
            flash("No captures are awaiting a human.", "success")
        return redirect(url_for("maintenance"))

    @app.post("/maintenance/outbox/prune")
    def maintenance_prune_outbox() -> Response:
        """Delete already-published outbox rows, which nothing reads again."""
        try:
            removed = database().delete_published_outbox_events()
        except Exception:
            logger.exception("Outbox prune failed")
            flash("Could not prune the outbox — nothing was deleted.", "error")
            return redirect(url_for("maintenance"))
        if removed:
            flash(
                f"Pruned {removed} published outbox event{'' if removed == 1 else 's'}.",
                "success",
            )
        else:
            flash("No published outbox events to prune.", "success")
        return redirect(url_for("maintenance"))

    @app.get("/maintenance/export")
    def maintenance_export() -> FlaskResponse | Response:
        """Stream a full logical dump of every table as NDJSON.

        The dump is streamed rather than assembled: on a real instance it is
        gigabytes, and buffering it held one full copy of the database in this
        process while the operator's browser sat on an idle socket.

        Streaming needs a connection that outlives the request, because Flask's
        teardown closes the request-scoped adapter as soon as this view returns —
        before Werkzeug consumes the body. :func:`stream_dump` therefore opens
        and closes one of its own, and ``open_export_database`` is resolved here,
        inside the request, so the generator never touches ``g``.
        """
        filename = f"scrapper-dump-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.ndjson"
        return FlaskResponse(
            stream_dump(export_database_opener()),
            mimetype="application/x-ndjson",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                # Without this an nginx or similar in front of the admin buffers
                # the whole response to disk, reintroducing exactly the wait
                # streaming removes.
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/maintenance/import")
    def maintenance_import() -> Response:
        """Apply an uploaded dump, skipping every row already present."""
        upload = request.files.get("dump")
        if upload is None or not upload.filename:
            flash("Choose a dump file to import.", "error")
            return redirect(url_for("maintenance"))
        try:
            report = import_dump(database(), upload.stream)
        except DumpRejected as exc:
            flash(str(exc), "error")
            return redirect(url_for("maintenance"))
        except Exception:
            logger.exception("Logical import failed")
            flash("Could not read the dump — nothing was imported.", "error")
            return redirect(url_for("maintenance"))
        flash(report.summary(), "error" if report.failed else "success")
        for detail in report.errors:
            flash(detail, "error")
        return redirect(url_for("maintenance"))
