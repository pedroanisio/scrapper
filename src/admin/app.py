"""Flask admin interface for browsing and managing scraped content."""

import asyncio
import json
import logging
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any

import aio_pika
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

from src.config import configure_logging, settings
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory

logger = logging.getLogger(__name__)

SCRAPE_QUEUE = "scrape_queue"
CONTENT_PREVIEW_CHARS = 50_000


def get_db() -> IDatabase:
    """Return the request-scoped database, creating it on first use."""
    if "db" not in g:
        provider = current_app.config.get("DB_PROVIDER")
        g.db = provider() if provider else DatabaseFactory.from_settings(settings)
    return g.db  # type: ignore[no-any-return]


async def _publish(queue_name: str, body: str) -> None:
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    async with connection:
        channel = await connection.channel()
        await channel.declare_queue(queue_name, durable=True)
        await channel.default_exchange.publish(
            aio_pika.Message(
                body=body.encode(),
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            ),
            routing_key=queue_name,
        )


def publish_extraction_job(content_id: int) -> None:
    """Re-queue a stored scrap so the worker extracts its text again."""
    asyncio.run(_publish(SCRAPE_QUEUE, str(content_id)))


def submit_scrape(url: str) -> tuple[int, str]:
    """Ask the scraper API to fetch a URL; return (status code, human detail)."""
    api_request = urllib.request.Request(
        f"{settings.scraper_api_url}/scrape",
        data=json.dumps({"url": url}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(api_request, timeout=180) as response:
            payload = json.loads(response.read().decode() or "{}")
            detail = payload.get("detail", "")
            if 200 <= response.status < 300 and not detail:
                detail = "Scrape stored and queued for text extraction."
            return response.status, str(detail)
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read().decode()).get("detail", error.reason)
        except ValueError:
            detail = error.reason
        return error.code, str(detail)
    except urllib.error.URLError as error:
        return 502, f"Scraper API unreachable: {error.reason}"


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
    configure_logging(settings.log_level)
    app = Flask(__name__)
    app.secret_key = settings.admin_secret_key.get_secret_value()
    app.jinja_env.filters["timeago"] = _format_timestamp
    app.jinja_env.filters["compact"] = _format_size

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
        return render_template(
            "scrap_detail.html",
            scrap=scrap,
            text=db.get_extracted_text(scrap_id),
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

    @app.post("/scraps/<int:scrap_id>/delete")
    def delete_scrap(scrap_id: int) -> Response:
        if get_db().delete_scrap(scrap_id):
            flash(f"Scrap {scrap_id} and its extracted text were deleted.", "success")
        else:
            flash(f"Scrap {scrap_id} was not found.", "error")
        return redirect(url_for("scraps"))

    @app.post("/scraps/<int:scrap_id>/requeue")
    def requeue_scrap(scrap_id: int) -> Response:
        if get_db().get_scrap_by_id(scrap_id) is None:
            abort(404)
        try:
            publish_extraction_job(scrap_id)
            flash(f"Scrap {scrap_id} re-queued for text extraction.", "success")
        except Exception:
            logger.exception("Failed to publish extraction job for scrap %s", scrap_id)
            flash("Could not reach RabbitMQ — extraction was not queued.", "error")
        return redirect(url_for("scrap_detail", scrap_id=scrap_id))

    @app.route("/scrape", methods=["GET", "POST"])
    def scrape_new() -> str | Response:
        if request.method == "POST":
            url = request.form.get("url", "").strip()
            if not url:
                flash("A URL is required.", "error")
            else:
                status, detail = submit_scrape(url)
                flash(f"[{status}] {detail}", "success" if status < 300 else "error")
            return redirect(url_for("scrape_new"))
        return render_template("scrape_new.html")

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5007)
