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
    current_app,
    g,
    request,
)
from flask import (
    Response as FlaskResponse,
)

from src.admin.capture_routes import register_capture_routes
from src.admin.collection_routes import register_collection_routes
from src.admin.crawl_routes import register_crawl_routes
from src.admin.extractor_routes import register_extractor_routes
from src.admin.maintenance import register_maintenance_routes
from src.admin.schedule_routes import register_schedule_routes
from src.admin.scrap_routes import register_scrap_routes
from src.application.extraction import (
    DatabaseCaptureReader,
    ExtractionService,
)
from src.config import configure_logging, settings
from src.db.collection_repositories import (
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
from src.db.schedule_repositories import (
    PostgresScheduleRepository,
    build_schedule_repository,
    ensure_schedule_schema,
)
from src.domain.capture_job import CaptureState
from src.domain.crawl_job import CrawlJob, CrawlState
from src.domain.extraction.model import (
    DuplicateExtractorName,
)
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


def create_app() -> Flask:
    """Assemble the admin application while preserving route registration order."""
    configure_logging(settings.log_level)
    app = Flask(__name__)
    app.secret_key = settings.admin_secret_key.get_secret_value()
    app.jinja_env.filters["timeago"] = _format_timestamp
    app.jinja_env.filters["compact"] = _format_size

    register_scrap_routes(
        app,
        database_provider=get_db,
        embedder_provider=get_embedder,
        evidence_store_provider=get_evidence_store,
        extraction_service_provider=get_extraction_service,
        scrap_to_dict=_scrap_to_dict,
        content_preview_chars=CONTENT_PREVIEW_CHARS,
    )
    register_extractor_routes(
        app,
        extraction_service_provider=get_extraction_service,
        database_provider=get_db,
        form_values=_extractor_form_values,
        form_error=_form_error,
        bundle_download=_bundle_download,
    )
    register_capture_routes(
        app,
        database_provider=get_db,
        evidence_store_provider=get_evidence_store,
        submitter=lambda url: submit_scrape(url),
        request_interaction=lambda capture_id: request_capture_interaction(capture_id),
        resolve_interaction=lambda session_id: resolve_capture_interaction(session_id),
        cancel_interaction=lambda session_id: cancel_capture_interaction(session_id),
        api_detail=_api_detail,
    )
    register_schedule_routes(
        app,
        repository_provider=get_schedule_repository,
        cron_presets=CRON_PRESETS,
        run_history_limit=SCHEDULE_RUN_HISTORY_LIMIT,
    )
    register_crawl_routes(
        app,
        repository_provider=get_crawl_repository,
        database_provider=get_db,
        stall_classifier=_crawl_is_stalled,
        page_size_provider=lambda: CRAWL_CAPTURE_PAGE_SIZE,
    )
    register_collection_routes(
        app,
        collection_repository_provider=get_collection_repository,
        database_provider=get_db,
    )
    register_maintenance_routes(app, get_db)
    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5007)
