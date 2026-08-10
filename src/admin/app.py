"""Flask admin interface for browsing and managing scraped content."""

import json
import logging
import re
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any

from flask import (
    Flask,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from flask import (
    Response as FlaskResponse,
)
from werkzeug.wrappers import Response

from src.admin.maintenance import register_maintenance_routes
from src.application.collection import (
    CollectionNotFound,
    add_capture_to_collection,
    exclude_capture_from_collection,
    remove_capture_from_collection,
    resolve_collection_request,
)
from src.application.crawl import resolve_crawl_request, start_crawl
from src.application.extraction import (
    CaptureNotFound,
    DatabaseCaptureReader,
    ExtractionService,
    ExtractorNotFound,
)
from src.application.extraction.use_cases import (
    ImportConflictError,
    UnsupportedBundleFormat,
)
from src.application.rag_use_cases import RetrievalUnavailable, index_status, semantic_search
from src.config import configure_logging, settings
from src.db.collection_repositories import (
    DuplicateCollectionName,
    PostgresCollectionRepository,
    build_collection_repository,
    ensure_collection_schema,
)
from src.db.crawl_repositories import (
    PostgresCrawlRepository,
    build_crawl_repository,
    ensure_crawl_schema,
)
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory
from src.db.markdown_repositories import build_markdown_repository
from src.db.schedule_repositories import (
    DuplicateSchedule,
    PostgresScheduleRepository,
    build_schedule_repository,
    ensure_schedule_schema,
)
from src.domain.capture_job import CaptureState
from src.domain.collection import InvalidCollection
from src.domain.crawl_job import CrawlJob, CrawlState, InvalidCrawlTransition
from src.domain.extraction.model import (
    DuplicateExtractorName,
    InvalidHxlRule,
    InvalidUrlScope,
)
from src.domain.schedule import InvalidCronExpression, RefetchSchedule
from src.services.embeddings import OllamaEmbedder
from src.services.evidence_store import EvidenceSink, build_evidence_store

logger = logging.getLogger(__name__)

EXTRACTOR_FORM_FIELDS = ("name", "scope_kind", "scope_value", "rule_source")

SCHEDULE_RUN_HISTORY_LIMIT = 25

# Cadences offered as one-click presets in the schedule form. The field stays a
# free-text cron input; these only save typing for the common cases.
CRON_PRESETS: tuple[tuple[str, str], ...] = (
    ("Every 15 minutes", "*/15 * * * *"),
    ("Every hour", "0 * * * *"),
    ("Every 2 hours", "0 */2 * * *"),
    ("Every 6 hours", "0 */6 * * *"),
    ("Daily at 03:00", "0 3 * * *"),
    ("Weekdays, business hours", "0 9-17 * * 1-5"),
)


def get_embedder() -> object:
    """Build the embedding client, honouring the app's test seam."""
    provider = current_app.config.get("EMBEDDER_PROVIDER")
    if provider is not None:
        return provider()
    return OllamaEmbedder(
        base_url=str(settings.ollama_base_url),
        model=settings.embedding_model,
        timeout=settings.embedding_request_timeout,
    )


def get_schedule_repository() -> PostgresScheduleRepository:
    """Build a schedule repository over the request-scoped connection."""
    database = get_db()
    ensure_schedule_schema(database)
    return build_schedule_repository(database)


def get_crawl_repository() -> PostgresCrawlRepository:
    """Build a crawl repository over the request-scoped connection."""
    database = get_db()
    ensure_crawl_schema(database)
    return build_crawl_repository(database)


def get_collection_repository() -> PostgresCollectionRepository:
    """Build a collection repository over the request-scoped connection."""
    database = get_db()
    ensure_collection_schema(database)
    return build_collection_repository(database)


def _register_collection_routes(app: Flask) -> None:
    """Register collection browsing and membership-edit routes."""

    def _scrap_id_from_form() -> int:
        raw = request.form.get("scrap_id", "").strip()
        if not raw.isdigit():
            raise ValueError("scrap_id must be numeric")
        return int(raw)

    @app.get("/collections")
    def collections_list() -> str:
        repository = get_collection_repository()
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
                created = get_collection_repository().add(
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
        repository = get_collection_repository()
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
        repository = get_collection_repository()
        try:
            add_capture_to_collection(
                collection_id,
                _scrap_id_from_form(),
                store=repository,
                captures=get_db(),
            )
            flash("Capture pinned.", "success")
        except CollectionNotFound:
            abort(404)
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("collection_detail", collection_id=collection_id))

    @app.post("/collections/<int:collection_id>/exclude")
    def collection_exclude(collection_id: int) -> Response:
        repository = get_collection_repository()
        try:
            exclude_capture_from_collection(
                collection_id,
                _scrap_id_from_form(),
                store=repository,
                captures=get_db(),
            )
            flash("Capture excluded.", "success")
        except CollectionNotFound:
            abort(404)
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("collection_detail", collection_id=collection_id))

    @app.post("/collections/<int:collection_id>/clear")
    def collection_clear(collection_id: int) -> Response:
        repository = get_collection_repository()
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
        if not get_collection_repository().delete(collection_id):
            abort(404)
        flash("Collection deleted.", "success")
        return redirect(url_for("collections_list"))


CRAWL_CAPTURE_PAGE_SIZE = 200


def get_extraction_service() -> ExtractionService:
    """Build the request-scoped extraction service over the admin database."""
    db = get_db()
    extractors, results = DatabaseFactory.extractor_repositories(db)
    return ExtractionService(
        extractors=extractors, results=results, captures=DatabaseCaptureReader(db)
    )


def _extractor_form_values() -> dict[str, str]:
    return {field: request.form.get(field, "").strip() for field in EXTRACTOR_FORM_FIELDS}


def _form_error(exc: Exception) -> str:
    if isinstance(exc, DuplicateExtractorName):
        return f"extractor name already in use: {exc}"
    return str(exc)


_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]")


def _bundle_download(bundle: dict[str, Any], filename: str) -> FlaskResponse:
    """Serve an extractor bundle as a JSON download.

    The filename is slugified so an extractor name cannot inject header content
    or a path separator into Content-Disposition.
    """
    safe = _UNSAFE_FILENAME.sub("-", filename)
    return FlaskResponse(
        json.dumps(bundle, indent=2, ensure_ascii=False),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="{safe}"'},
    )


CONTENT_PREVIEW_CHARS = 50_000


def get_db() -> IDatabase:
    """Return the request-scoped database, creating it on first use."""
    if "db" not in g:
        provider = current_app.config.get("DB_PROVIDER")
        g.db = provider() if provider else DatabaseFactory.from_settings(settings)
    return g.db  # type: ignore[no-any-return]


def get_evidence_store() -> EvidenceSink:
    """Return the request-scoped evidence store, creating it on first use."""
    if "evidence" not in g:
        provider = current_app.config.get("EVIDENCE_PROVIDER")
        g.evidence = (
            provider()
            if provider
            else build_evidence_store(
                endpoint=settings.minio_endpoint,
                access_key=settings.minio_root_user,
                secret_key=settings.minio_root_password.get_secret_value(),
                bucket=settings.minio_bucket,
                secure=settings.minio_secure,
                url_ttl_seconds=settings.evidence_url_ttl_seconds,
            )
        )
    return g.evidence  # type: ignore[no-any-return]


def _api_detail(value: object) -> str:
    if not isinstance(value, dict):
        return str(value)
    message = str(value.get("message") or value.get("error_code") or "Capture failed")
    outcome = value.get("outcome")
    return f"{message} [{outcome}]" if outcome else message


def submit_scrape(url: str) -> tuple[int, str, int | None]:
    """Queue a URL and return status, human detail, and capture identifier."""
    api_request = urllib.request.Request(
        f"{settings.scraper_api_url}/scrape",
        data=json.dumps({"url": url}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        # Enqueueing only writes two rows; rendering happens in the worker, so a
        # slow response here means the API is unhealthy, not that a page is heavy.
        with urllib.request.urlopen(api_request, timeout=15) as response:
            payload = json.loads(response.read().decode() or "{}")
            detail = payload.get("detail", "")
            capture_id = payload.get("capture_id")
            if 200 <= response.status < 300 and not detail:
                detail = f"Capture #{capture_id} queued — rendering in the background."
            return (
                response.status,
                _api_detail(detail),
                (int(capture_id) if capture_id is not None else None),
            )
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read().decode()).get("detail", error.reason)
        except ValueError:
            detail = error.reason
        return error.code, _api_detail(detail), None
    except urllib.error.URLError as error:
        return 502, f"Scraper API unreachable: {error.reason}", None


def _interaction_api_request(path: str, *, method: str) -> tuple[int, dict[str, Any]]:
    """Call an operator-only interaction endpoint with the configured token."""
    api_request = urllib.request.Request(
        f"{settings.scraper_api_url}{path}",
        data=b"" if method == "POST" else None,
        headers={
            "Content-Type": "application/json",
            "X-Interaction-Token": settings.interaction_operator_token.get_secret_value(),
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(api_request, timeout=35) as response:
            payload = json.loads(response.read().decode() or "{}")
            return response.status, payload if isinstance(payload, dict) else {}
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read().decode() or "{}")
        except ValueError:
            payload = {"detail": error.reason}
        return error.code, payload if isinstance(payload, dict) else {"detail": error.reason}
    except urllib.error.URLError:
        return 502, {"detail": "Scraper API unreachable"}


def request_capture_interaction(capture_id: int) -> tuple[int, dict[str, Any]]:
    """Start a return-once noVNC handoff for one capture."""
    return _interaction_api_request(f"/captures/{capture_id}/interaction-sessions", method="POST")


def resolve_capture_interaction(session_id: str) -> tuple[int, dict[str, Any]]:
    """Ask the API to import the current visible page."""
    return _interaction_api_request(f"/interaction-sessions/{session_id}/resolve", method="POST")


def cancel_capture_interaction(session_id: str) -> tuple[int, dict[str, Any]]:
    """Cancel and tear down one visible-browser session."""
    return _interaction_api_request(f"/interaction-sessions/{session_id}", method="DELETE")


def _format_timestamp(value: object) -> str:
    """Render a stored timestamp as a relative age like '5m ago'."""
    moment = value
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment)
        except ValueError:
            return str(value)
    if not isinstance(moment, datetime):
        return str(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    seconds = int((datetime.now(UTC) - moment).total_seconds())
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    if days < 30:
        return f"{days}d ago"
    return moment.strftime("%Y-%m-%d")


def _format_size(value: object) -> str:
    """Compact a character count: 512, 12.3K, 3.5M."""
    try:
        size = float(int(value))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return str(value)
    for unit in ("", "K", "M"):
        if size < 1000:
            return f"{size:,.0f}" if unit == "" else f"{size:.1f}{unit}"
        size /= 1000
    return f"{size:.1f}G"


# Captures that will still move on their own. Anything else has settled, so a
# frontier made only of settled captures will not grow without intervention.
_CRAWL_IN_FLIGHT_STATES = frozenset(
    {
        # "unlinked" is state_counts' label for a URL admitted to the frontier
        # that has no capture row yet — the earliest stage of outstanding work.
        "unlinked",
        CaptureState.QUEUED.value,
        CaptureState.NAVIGATING.value,
        # CAPTURED means the HTML is stored but text extraction has not run, and
        # expansion runs off extraction — so this capture can still admit URLs.
        CaptureState.CAPTURED.value,
        CaptureState.EXTRACTING.value,
    }
)


def _crawl_is_stalled(
    crawl: CrawlJob, state_counts: dict[str, int], *, frontier_exhausted: bool = False
) -> str | None:
    """Explain why a running crawl can no longer grow, or None if it still can.

    A crawl only expands when a capture finishes text extraction, so once every
    admitted URL has settled the frontier is final — even though the crawl row
    still says "running". Reporting that as ordinary progress is what let crawl
    #2 sit at 1/128 with a green badge after its seed came back as an
    interstitial with no links.

    ``frontier_exhausted`` distinguishes *finished* from *stalled*, which this
    function could not do while it reasoned over capture states alone. A crawl
    whose every URL sits at the depth budget has simply run out of budget: crawl
    #4 (java.com) reached 81/81 READY at ``max_depth`` and was reported as
    "no new URLs ... check for an unexpectedly small stored page", which was
    false — those pages did yield links, and the budget refused them.
    """
    if crawl.state is not CrawlState.RUNNING or not state_counts:
        return None
    if any(state_counts.get(state) for state in _CRAWL_IN_FLIGHT_STATES):
        return None
    # A challenge outranks exhaustion: resolving it can still grow the frontier.
    if state_counts.get(CaptureState.AWAITING_HUMAN.value):
        return "awaiting_human"
    if state_counts.get(CaptureState.FAILED.value) and not state_counts.get(
        CaptureState.READY.value
    ):
        return "all_failed"
    if frontier_exhausted:
        return None  # spent its depth or page budget: complete, not stalled
    return "no_new_urls"


def _scrap_to_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "url": row[1],
        "content": row[2],
        "timestamp": row[3],
        "size": row[4],
        "md5_hash": row[5],
    }


def _register_scrap_routes(app: Flask) -> None:
    """Register database lifecycle, dashboard, and stored-capture routes."""

    @app.teardown_appcontext
    def close_db(exception: BaseException | None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.get("/")
    def dashboard() -> str:
        db = get_db()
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
        database = get_db()
        embedder = get_embedder()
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
        db = get_db()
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
        db = get_db()
        row = db.get_scrap_by_id(scrap_id)
        if row is None:
            abort(404)
        scrap = _scrap_to_dict(row)
        scrap["content_preview"] = scrap["content"][:CONTENT_PREVIEW_CHARS]
        scrap["content_truncated"] = len(scrap["content"]) > CONTENT_PREVIEW_CHARS
        capture = db.get_capture_for_scrap(scrap_id)
        service = get_extraction_service()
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
            screenshot_url=get_evidence_store().presigned_url(
                capture.screenshot_key if capture else None
            ),
        )

    @app.get("/scraps/<int:scrap_id>/download/html")
    def download_html(scrap_id: int) -> FlaskResponse:
        content = get_db().get_html_content(scrap_id)
        if content is None:
            abort(404)
        return FlaskResponse(
            content,
            mimetype="text/html",
            headers={"Content-Disposition": f"attachment; filename=scrap-{scrap_id}.html"},
        )

    @app.get("/scraps/<int:scrap_id>/download/text")
    def download_text(scrap_id: int) -> FlaskResponse:
        text = get_db().get_extracted_text(scrap_id)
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
        markdown = build_markdown_repository(get_db()).get(scrap_id)
        if markdown is None:
            abort(404)
        return FlaskResponse(
            markdown,
            mimetype="text/markdown",
            headers={"Content-Disposition": f"attachment; filename=scrap-{scrap_id}.md"},
        )

    @app.get("/scraps/<int:scrap_id>/extractions/<int:extractor_id>/download")
    def download_extraction(scrap_id: int, extractor_id: int) -> FlaskResponse:
        service = get_extraction_service()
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
        if get_db().delete_scrap(scrap_id):
            flash(f"Scrap {scrap_id} and its extracted text were deleted.", "success")
        else:
            flash(f"Scrap {scrap_id} was not found.", "error")
        return redirect(url_for("scraps"))

    @app.post("/scraps/<int:scrap_id>/requeue")
    def requeue_scrap(scrap_id: int) -> Response:
        db = get_db()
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


def _register_extractor_routes(app: Flask) -> None:
    """Register extractor CRUD, portability, result, and dry-run routes."""

    @app.get("/extractors")
    def extractors_list() -> str:
        return render_template(
            "extractors.html", extractors=get_extraction_service().list_extractors()
        )

    @app.get("/extractors/export")
    def extractors_export() -> FlaskResponse:
        bundle = get_extraction_service().export_all_extractors()
        stamp = str(bundle.get("exported_at", ""))[:10].replace("-", "")
        return _bundle_download(bundle, f"scrapper-extractors-{stamp}.json")

    @app.get("/extractors/<int:extractor_id>/export")
    def extractor_export(extractor_id: int) -> FlaskResponse | Response:
        try:
            bundle = get_extraction_service().export_extractor(extractor_id)
        except ExtractorNotFound:
            abort(404)
        name = bundle["extractors"][0]["name"]
        return _bundle_download(bundle, f"scrapper-extractor-{name}.json")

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
            report = get_extraction_service().import_extractors(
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
            return render_template("extractor_import.html", report=None, error=_form_error(exc))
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
        values = _extractor_form_values()
        try:
            definition = get_extraction_service().create_extractor(
                name=values["name"],
                scope_kind=values["scope_kind"],
                scope_value=values["scope_value"],
                rule_source=values["rule_source"],
            )
        except (InvalidHxlRule, InvalidUrlScope, DuplicateExtractorName, ValueError) as exc:
            return render_template(
                "extractor_form.html", definition=None, values=values, error=_form_error(exc)
            )
        flash(f"Extractor “{definition.name}” created.", "success")
        return redirect(url_for("extractors_list"))

    @app.route("/extractors/<int:extractor_id>/edit", methods=["GET", "POST"])
    def extractor_edit(extractor_id: int) -> str | Response:
        service = get_extraction_service()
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
        values = _extractor_form_values()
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
                error=_form_error(exc),
            )
        flash(f"Extractor “{values['name']}” updated.", "success")
        return redirect(url_for("extractors_list"))

    @app.post("/extractors/<int:extractor_id>/toggle")
    def extractor_toggle(extractor_id: int) -> Response:
        service = get_extraction_service()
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
        service = get_extraction_service()
        try:
            service.delete_extractor(extractor_id)
        except ExtractorNotFound:
            abort(404)
        flash(f"Extractor #{extractor_id} and its stored results were deleted.", "success")
        return redirect(url_for("extractors_list"))

    @app.route("/extractors/<int:extractor_id>/test", methods=["GET", "POST"])
    def extractor_test(extractor_id: int) -> str:
        service = get_extraction_service()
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
            recent=get_db().list_scrap_summaries(page=1, per_page=15),
            outcome=outcome,
            records_json=records_json,
            error=error,
            content_id=content_id,
        )


def _register_capture_workflow_routes(app: Flask) -> None:
    """Register capture submission, status, and human-interaction routes."""

    @app.route("/scrape", methods=["GET", "POST"])
    def scrape_new() -> str | Response:
        if request.method == "POST":
            url = request.form.get("url", "").strip()
            if not url:
                flash("A URL is required.", "error")
            else:
                status, detail, capture_id = submit_scrape(url)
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
        capture = get_db().get_capture(capture_id)
        if capture is None:
            abort(404)
        interaction = get_db().get_open_interaction_session(capture_id)
        return render_template(
            "capture_status.html",
            capture=capture,
            interaction=interaction,
            viewer_url=None,
            screenshot_url=get_evidence_store().presigned_url(capture.screenshot_key),
        )

    @app.post("/captures/<int:capture_id>/interaction")
    def capture_interaction_start(capture_id: int) -> str | Response:
        """Provision noVNC and show its viewer URL exactly once."""
        capture = get_db().get_capture(capture_id)
        if capture is None:
            abort(404)
        status_code, payload = request_capture_interaction(capture_id)
        if status_code >= 300:
            flash(f"[{status_code}] {_api_detail(payload.get('detail'))}", "error")
            return redirect(url_for("capture_status", capture_id=capture_id))
        interaction = get_db().get_interaction_session(str(payload.get("session_id", "")))
        return render_template(
            "capture_status.html",
            capture=get_db().get_capture(capture_id) or capture,
            interaction=interaction or payload,
            viewer_url=payload.get("viewer_url"),
        )

    @app.post("/captures/<int:capture_id>/interaction/<session_id>/resolve")
    def capture_interaction_resolve(capture_id: int, session_id: str) -> Response:
        status_code, payload = resolve_capture_interaction(session_id)
        if status_code >= 300:
            flash(f"[{status_code}] {_api_detail(payload.get('detail'))}", "error")
            return redirect(url_for("capture_status", capture_id=capture_id))
        flash("Visible page imported; extraction is queued.", "success")
        content_id = payload.get("content_id")
        if isinstance(content_id, int):
            return redirect(url_for("scrap_detail", scrap_id=content_id))
        return redirect(url_for("capture_status", capture_id=capture_id))

    @app.post("/captures/<int:capture_id>/interaction/<session_id>/cancel")
    def capture_interaction_cancel(capture_id: int, session_id: str) -> Response:
        status_code, payload = cancel_capture_interaction(session_id)
        category = "success" if status_code < 300 else "error"
        detail = (
            "Interaction cancelled." if status_code < 300 else _api_detail(payload.get("detail"))
        )
        flash(detail, category)
        return redirect(url_for("capture_status", capture_id=capture_id))


def _register_schedule_routes(app: Flask) -> None:
    """Register recurring-refetch schedule routes."""

    @app.get("/schedules")
    def schedules_list() -> str:
        repository = get_schedule_repository()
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
                    presets=CRON_PRESETS,
                    error=str(exc),
                    values={"url": url, "cron": cron},
                )
            try:
                get_schedule_repository().add(schedule)
            except DuplicateSchedule as exc:
                flash(str(exc), "error")
                return redirect(url_for("schedule_new"))
            flash(f"Scheduled {schedule.url} — next run {schedule.next_run_at}.", "success")
            return redirect(url_for("schedules_list"))
        return render_template("schedule_form.html", presets=CRON_PRESETS, values={})

    @app.route("/schedules/<int:schedule_id>/edit", methods=["GET", "POST"])
    def schedule_edit(schedule_id: int) -> str | Response:
        repository = get_schedule_repository()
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
            presets=CRON_PRESETS,
            schedule=schedule,
            error=error,
            values={"url": schedule.url, "cron": str(schedule.cron)},
            runs=repository.list_runs(schedule_id, SCHEDULE_RUN_HISTORY_LIMIT),
        )

    @app.post("/schedules/<int:schedule_id>/toggle")
    def schedule_toggle(schedule_id: int) -> Response:
        repository = get_schedule_repository()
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
        repository = get_schedule_repository()
        if not repository.delete(schedule_id):
            abort(404)
        flash(f"Schedule #{schedule_id} and its run history were deleted.", "success")
        return redirect(url_for("schedules_list"))


def _register_crawl_routes(app: Flask) -> None:
    """Register depth-bounded crawl routes."""

    @app.get("/crawls")
    def crawls_list() -> str:
        repository = get_crawl_repository()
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
            database = get_db()
            crawl, _ = start_crawl(
                seed_url=seed_url,
                max_depth=max_depth,
                scope=scope,
                max_pages=pages,
                database=database,
                crawl_repo=get_crawl_repository(),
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
        repository = get_crawl_repository()
        crawl = repository.get(crawl_id)
        if crawl is None:
            abort(404)
        page = max(request.args.get("page", 1, type=int) or 1, 1)
        urls_total = repository.count_urls(crawl_id)
        state_counts = repository.state_counts(crawl_id)
        stalled = _crawl_is_stalled(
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
            captures=repository.list_captures(crawl_id, page, CRAWL_CAPTURE_PAGE_SIZE),
            page=page,
            pages=max(-(-urls_total // CRAWL_CAPTURE_PAGE_SIZE), 1),
        )

    @app.post("/crawls/<int:crawl_id>/cancel")
    def crawl_cancel(crawl_id: int) -> Response:
        repository = get_crawl_repository()
        if repository.get(crawl_id) is None:
            abort(404)
        try:
            repository.set_state(crawl_id, CrawlState.CANCELLED)
        except InvalidCrawlTransition:
            flash(f"Crawl #{crawl_id} is already finished.", "error")
            return redirect(url_for("crawl_detail", crawl_id=crawl_id))
        flash(f"Crawl #{crawl_id} cancelled; queued captures still finish.", "success")
        return redirect(url_for("crawl_detail", crawl_id=crawl_id))


def create_app() -> Flask:
    """Assemble the admin application while preserving route registration order."""
    configure_logging(settings.log_level)
    app = Flask(__name__)
    app.secret_key = settings.admin_secret_key.get_secret_value()
    app.jinja_env.filters["timeago"] = _format_timestamp
    app.jinja_env.filters["compact"] = _format_size

    _register_scrap_routes(app)
    _register_extractor_routes(app)
    _register_capture_workflow_routes(app)
    _register_schedule_routes(app)
    _register_crawl_routes(app)
    _register_collection_routes(app)
    register_maintenance_routes(app, get_db)
    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5007)
