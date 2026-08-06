import io
import json
import sqlite3
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from flask import Flask
from flask.testing import FlaskClient

import src.admin.app as admin_module
from src.db.sqlite_db import SQLiteDB
from src.domain.capture_job import CaptureState


@pytest.fixture
def app(tmp_path: Path) -> Flask:
    application = admin_module.create_app()
    application.config.update(
        TESTING=True,
        DB_PROVIDER=lambda: SQLiteDB(tmp_path / "admin.db"),
    )
    return application


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return app.test_client()


@pytest.fixture
def seeded_ids(tmp_path: Path, app: Flask) -> tuple[int, int]:
    database = SQLiteDB(tmp_path / "admin.db")
    first = database.store_scrap("https://example.com/a", "<h1>A</h1>")
    second = database.store_scrap("https://other.test/b", "<h1>B</h1>")
    assert first is not None and second is not None
    database.store_extracted_text(first, "extracted text a")
    database.close()
    return first, second


def test_dashboard_shows_counts(client: FlaskClient, seeded_ids: tuple[int, int]) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert b"Stored scraps" in response.data
    assert b"https://example.com/a" in response.data
    assert b"captured" in response.data
    assert b"ready" in response.data


def test_scraps_list_and_url_filter(client: FlaskClient, seeded_ids: tuple[int, int]) -> None:
    unfiltered = client.get("/scraps")
    filtered = client.get("/scraps?q=other.test")

    assert unfiltered.status_code == 200
    assert b"https://example.com/a" in unfiltered.data
    assert b"https://other.test/b" in unfiltered.data
    assert b"https://example.com/a" not in filtered.data
    assert b"https://other.test/b" in filtered.data


def test_scrap_detail_renders_content_and_text(
    client: FlaskClient, seeded_ids: tuple[int, int]
) -> None:
    first, second = seeded_ids

    with_text = client.get(f"/scraps/{first}")
    without_text = client.get(f"/scraps/{second}")

    assert with_text.status_code == 200
    assert b"extracted text a" in with_text.data
    assert b"&lt;h1&gt;A&lt;/h1&gt;" in with_text.data
    assert b"Capture state" in with_text.data
    assert b"ready" in with_text.data
    assert b"captured" in without_text.data
    assert b"No extracted text yet" in without_text.data
    assert client.get("/scraps/999").status_code == 404


def test_delete_scrap_removes_record(client: FlaskClient, seeded_ids: tuple[int, int]) -> None:
    first, _ = seeded_ids

    response = client.post(f"/scraps/{first}/delete", follow_redirects=True)

    assert response.status_code == 200
    assert b"deleted" in response.data
    assert client.get(f"/scraps/{first}").status_code == 404


def test_delete_missing_scrap_flashes_error(client: FlaskClient) -> None:
    response = client.post("/scraps/999/delete", follow_redirects=True)

    assert b"not found" in response.data


def test_requeue_persists_outbox_event_and_resets_state(
    client: FlaskClient, seeded_ids: tuple[int, int], tmp_path: Path
) -> None:
    first, _ = seeded_ids

    response = client.post(f"/scraps/{first}/requeue", follow_redirects=True)

    assert response.status_code == 200
    assert b"durably queued" in response.data
    database = SQLiteDB(tmp_path / "admin.db")
    capture = database.get_capture_for_scrap(first)
    events = database.list_pending_outbox_events(10)
    database.close()
    assert capture is not None and capture.state is CaptureState.CAPTURED
    assert len(events) == 1
    assert json.loads(events[0].payload)["content_id"] == first
    assert client.post("/scraps/999/requeue").status_code == 404


def test_requeue_reports_transaction_failure(
    client: FlaskClient, seeded_ids: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = seeded_ids

    def explode(_self: SQLiteDB, content_id: int) -> None:
        raise sqlite3.OperationalError(f"cannot queue {content_id}")

    monkeypatch.setattr(SQLiteDB, "enqueue_extraction", explode)

    response = client.post(f"/scraps/{first}/requeue", follow_redirects=True)

    assert b"Could not persist the extraction request" in response.data


def test_scrape_form_submits_to_api(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    submitted: list[str] = []

    def fake_submit(url: str) -> tuple[int, str]:
        submitted.append(url)
        return 200, "Scrape stored and queued for text extraction."

    monkeypatch.setattr(admin_module, "submit_scrape", fake_submit)

    form_page = client.get("/scrape")
    response = client.post("/scrape", data={"url": "https://example.com"}, follow_redirects=True)
    empty = client.post("/scrape", data={"url": "  "}, follow_redirects=True)

    assert form_page.status_code == 200
    assert b"[200]" in response.data
    assert submitted == ["https://example.com"]
    assert b"A URL is required." in empty.data


def _fake_response(status: int, payload: dict[str, Any]) -> Any:
    class FakeResponse:
        def __init__(self) -> None:
            self.status = status

        def read(self) -> bytes:
            return json.dumps(payload).encode()

        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    return FakeResponse()


def test_submit_scrape_maps_api_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        admin_module.urllib.request, "urlopen", lambda *a, **k: _fake_response(201, {})
    )
    assert admin_module.submit_scrape("https://example.com") == (
        201,
        "Scrape stored and queued for text extraction.",
    )

    monkeypatch.setattr(
        admin_module.urllib.request,
        "urlopen",
        lambda *a, **k: _fake_response(208, {"detail": "Content already exists"}),
    )
    assert admin_module.submit_scrape("https://example.com") == (
        208,
        "Content already exists",
    )


def test_submit_scrape_maps_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_http_error(*args: object, **kwargs: object) -> None:
        raise urllib.error.HTTPError(
            "https://example.com",
            400,
            "Bad Request",
            {},  # type: ignore[arg-type]
            io.BytesIO(b'{"detail": "Failed to navigate to the URL"}'),
        )

    monkeypatch.setattr(admin_module.urllib.request, "urlopen", raise_http_error)
    assert admin_module.submit_scrape("https://example.com") == (
        400,
        "Failed to navigate to the URL",
    )

    def raise_challenge(*args: object, **kwargs: object) -> None:
        raise urllib.error.HTTPError(
            "https://example.com",
            409,
            "Conflict",
            {},  # type: ignore[arg-type]
            io.BytesIO(
                json.dumps(
                    {
                        "detail": {
                            "outcome": "challenge_detected",
                            "error_code": "challenge_detected",
                            "message": "An anti-bot challenge blocked capture.",
                        }
                    }
                ).encode()
            ),
        )

    monkeypatch.setattr(admin_module.urllib.request, "urlopen", raise_challenge)
    assert admin_module.submit_scrape("https://example.com") == (
        409,
        "An anti-bot challenge blocked capture. [challenge_detected]",
    )

    def raise_url_error(*args: object, **kwargs: object) -> None:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(admin_module.urllib.request, "urlopen", raise_url_error)
    status, detail = admin_module.submit_scrape("https://example.com")
    assert status == 502
    assert "unreachable" in detail


def test_download_raw_html_and_text(client: FlaskClient, seeded_ids: tuple[int, int]) -> None:
    first, _ = seeded_ids

    html = client.get(f"/scraps/{first}/download/html")
    text = client.get(f"/scraps/{first}/download/text")

    assert html.status_code == 200
    assert html.data == b"<h1>A</h1>"
    assert html.mimetype == "text/html"
    assert html.headers["Content-Disposition"] == f"attachment; filename=scrap-{first}.html"
    assert text.status_code == 200
    assert text.data == b"extracted text a"
    assert text.mimetype == "text/plain"
    assert text.headers["Content-Disposition"] == f"attachment; filename=scrap-{first}.txt"


def test_download_missing_content_returns_404(
    client: FlaskClient, seeded_ids: tuple[int, int]
) -> None:
    _, second = seeded_ids

    assert client.get(f"/scraps/{second}/download/text").status_code == 404
    assert client.get("/scraps/999/download/html").status_code == 404
    assert client.get("/scraps/999/download/text").status_code == 404


def test_detail_page_offers_copy_and_download_actions(
    client: FlaskClient, seeded_ids: tuple[int, int]
) -> None:
    first, second = seeded_ids

    with_text = client.get(f"/scraps/{first}")
    without_text = client.get(f"/scraps/{second}")

    assert b"Download HTML" in with_text.data
    assert b"Copy HTML" in with_text.data
    assert b"Download text" in with_text.data
    assert b"data-copy-url" in with_text.data
    assert b"Download HTML" in without_text.data
    assert b"Download text" not in without_text.data


def test_template_filters_humanize_values() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    assert admin_module._format_timestamp(now) == "just now"
    assert admin_module._format_timestamp(now - timedelta(minutes=5)) == "5m ago"
    assert admin_module._format_timestamp((now - timedelta(hours=3)).isoformat()) == "3h ago"
    assert admin_module._format_timestamp(now - timedelta(days=2)) == "2d ago"
    assert admin_module._format_timestamp(now - timedelta(days=90)) == (
        now - timedelta(days=90)
    ).strftime("%Y-%m-%d")
    assert admin_module._format_timestamp("not-a-date") == "not-a-date"
    assert admin_module._format_timestamp(None) == "None"

    assert admin_module._format_size(512) == "512"
    assert admin_module._format_size(12_345) == "12.3K"
    assert admin_module._format_size(3_456_789) == "3.5M"
    assert admin_module._format_size(2_500_000_000) == "2.5G"
    assert admin_module._format_size("nope") == "nope"
