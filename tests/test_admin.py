import io
import json
import sqlite3
import urllib.error
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from flask import Flask
from flask.testing import FlaskClient

import src.admin.app as admin_module
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState
from src.services.capture import CaptureObservation, CaptureOutcome


@pytest.fixture
def app(new_database: Callable[[], PostgresDB], tmp_path: Path) -> Flask:
    application = admin_module.create_app()
    application.config.update(
        TESTING=True,
        DB_PROVIDER=new_database,
    )
    return application


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return app.test_client()


@pytest.fixture
def seeded_ids(
    new_database: Callable[[], PostgresDB], tmp_path: Path, app: Flask
) -> tuple[int, int]:
    database = new_database()

    def capture(url: str, content: str) -> int:
        queued, _ = database.enqueue_capture(url)
        claimed = database.claim_capture(queued.id)
        assert claimed is not None
        stored = database.complete_capture(
            claimed.id,
            CaptureObservation(
                requested_url=url,
                final_url=url,
                outcome=CaptureOutcome.CAPTURED,
                content=content,
                content_sha256=database.generate_content_hash(content),
            ),
        )
        assert stored is not None
        return stored.content_id

    first = capture("https://example.com/a", "<h1>A</h1>")
    second = capture("https://other.test/b", "<h1>B</h1>")
    database.begin_extraction(first)
    database.complete_extraction(first, "extracted text a")
    for event in database.list_pending_outbox_events(100):
        database.mark_outbox_published(event.id)
    database.delete_published_outbox_events()
    database.close()
    return first, second


def test_dashboard_shows_counts(client: FlaskClient, seeded_ids: tuple[int, int]) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert b"Stored captures" in response.data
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
    new_database: Callable[[], PostgresDB],
    client: FlaskClient,
    seeded_ids: tuple[int, int],
    tmp_path: Path,
) -> None:
    first, _ = seeded_ids

    response = client.post(f"/scraps/{first}/requeue", follow_redirects=True)

    assert response.status_code == 200
    assert b"durably queued" in response.data
    database = new_database()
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

    def explode(_self: PostgresDB, content_id: int) -> None:
        raise sqlite3.OperationalError(f"cannot queue {content_id}")

    monkeypatch.setattr(PostgresDB, "enqueue_extraction", explode)

    response = client.post(f"/scraps/{first}/requeue", follow_redirects=True)

    assert b"Could not persist the extraction request" in response.data


def test_scrape_form_submits_to_api(
    new_database: Callable[[], PostgresDB],
    client: FlaskClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submitted: list[str] = []
    database = new_database()
    capture = database.create_capture("https://example.com")
    database.close()

    def fake_submit(url: str) -> tuple[int, str, int | None]:
        submitted.append(url)
        return 202, f"Capture #{capture.id} queued — rendering in the background.", capture.id

    monkeypatch.setattr(admin_module, "submit_scrape", fake_submit)

    form_page = client.get("/scrape")
    response = client.post("/scrape", data={"url": "https://example.com"}, follow_redirects=True)
    empty = client.post("/scrape", data={"url": "  "}, follow_redirects=True)

    assert form_page.status_code == 200
    assert f"Capture #{capture.id} queued".encode() in response.data
    assert submitted == ["https://example.com"]
    assert b"A URL is required." in empty.data


def test_queued_scrape_redirects_to_capture_status(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The form cannot report an outcome it no longer waits for."""
    monkeypatch.setattr(
        admin_module,
        "submit_scrape",
        lambda url: (202, "Capture #3 queued — rendering.", 3),
    )

    response = client.post("/scrape", data={"url": "https://example.com"})

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/captures/3")


def test_failed_scrape_submission_stays_on_the_form(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        admin_module, "submit_scrape", lambda url: (502, "Scraper API unreachable", None)
    )

    response = client.post("/scrape", data={"url": "https://example.com"})

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/scrape")


def test_scrape_page_does_not_promise_a_synchronous_render(client: FlaskClient) -> None:
    """The old copy told operators to hold the tab open while Chrome rendered."""
    page = client.get("/scrape")

    assert b"leave this tab open" not in page.data
    assert b"Rendering\xe2\x80\xa6 hold on" not in page.data
    assert b"queued instantly" in page.data


def test_metadata_cards_wrap_prose_at_word_boundaries(client: FlaskClient) -> None:
    """dl.meta dd holds prose on /scrape; break-all shattered words mid-word."""
    page = client.get("/scrape")

    assert page.status_code == 200
    assert b"word-break: break-all" not in page.data
    assert b"overflow-wrap: anywhere" in page.data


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
        admin_module.urllib.request,
        "urlopen",
        lambda *a, **k: _fake_response(202, {"capture_id": 3}),
    )
    assert admin_module.submit_scrape("https://example.com") == (
        202,
        "Capture #3 queued — rendering in the background.",
        3,
    )

    monkeypatch.setattr(
        admin_module.urllib.request,
        "urlopen",
        lambda *a, **k: _fake_response(208, {"detail": "Content already exists"}),
    )
    assert admin_module.submit_scrape("https://example.com") == (
        208,
        "Content already exists",
        None,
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
        None,
    )

    def raise_challenge(*args: object, **kwargs: object) -> None:
        raise urllib.error.HTTPError(
            "https://example.com",
            502,
            "Bad Gateway",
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
        502,
        "An anti-bot challenge blocked capture. [challenge_detected]",
        None,
    )

    def raise_url_error(*args: object, **kwargs: object) -> None:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(admin_module.urllib.request, "urlopen", raise_url_error)
    status, detail, capture_id = admin_module.submit_scrape("https://example.com")
    assert status == 502
    assert "unreachable" in detail
    assert capture_id is None


def test_capture_status_offers_manual_novnc_only_for_challenge(
    new_database: Callable[[], PostgresDB], client: FlaskClient, tmp_path: Path
) -> None:
    database = new_database()
    capture = database.create_capture("https://example.com/challenge")
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    database.transition_capture(
        capture.id,
        CaptureState.AWAITING_HUMAN,
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        error_code="challenge_detected",
        message="An anti-bot challenge blocked capture.",
    )
    database.close()

    response = client.get(f"/captures/{capture.id}")

    assert response.status_code == 200
    assert b"Start noVNC session" in response.data
    assert b"does not solve or bypass" in response.data


def test_admin_start_interaction_renders_return_once_viewer_url(
    new_database: Callable[[], PostgresDB],
    client: FlaskClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = new_database()
    capture = database.create_capture("https://example.com/challenge")
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    database.transition_capture(capture.id, CaptureState.AWAITING_HUMAN)
    database.close()
    monkeypatch.setattr(
        admin_module,
        "request_capture_interaction",
        lambda capture_id: (
            201,
            {
                "session_id": "session-1",
                "state": "active",
                "viewer_url": "http://127.0.0.1:6080/vnc.html?token=viewer-token",
            },
        ),
    )

    response = client.post(f"/captures/{capture.id}/interaction")

    assert response.status_code == 200
    assert b"token=viewer-token" in response.data
    assert b"shown only on this response" in response.data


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

    # Assert the capability by its endpoint, not its label: the button text is
    # contextual ("Download" under an "HTML" group heading) but the route is the
    # actual contract.
    html_download = f"/scraps/{first}/download/html".encode()
    text_download = f"/scraps/{first}/download/text".encode()

    assert html_download in with_text.data
    assert text_download in with_text.data
    assert b"data-copy-url" in with_text.data
    assert f"/scraps/{second}/download/html".encode() in without_text.data
    assert f"/scraps/{second}/download/text".encode() not in without_text.data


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


HXL_RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'


@pytest.fixture
def extractor_scrap(
    new_database: Callable[[], PostgresDB], tmp_path: Path, app: Flask
) -> tuple[int, int]:
    """Returns (extractor_id, scrap_id) with a live extractor matching the scrap URL."""
    from src.db.factory import DatabaseFactory
    from src.domain.extraction.model import ExtractorDefinition, HxlRule, ScopeKind, UrlScope

    database = new_database()
    extractors, _ = DatabaseFactory.extractor_repositories(database)
    extractor_id = extractors.add(
        ExtractorDefinition.create(
            name="estadao-article",
            scope=UrlScope(ScopeKind.DOMAIN, "estadao.com.br"),
            rule=HxlRule(HXL_RULE),
        )
    )
    scrap_id = database.store_scrap("https://estadao.com.br/x", "<h1>A Title</h1>")
    assert scrap_id is not None
    database.close()
    return extractor_id, scrap_id


def _store_result(new_database: Callable[[], PostgresDB], scrap_id: int, extractor_id: int) -> None:
    from src.db.factory import DatabaseFactory
    from src.domain.extraction.model import ExtractionResult

    database = new_database()
    _, results = DatabaseFactory.extractor_repositories(database)
    results.upsert(
        ExtractionResult(
            scrap_id=scrap_id,
            extractor_id=extractor_id,
            rule_hash="abc123",
            records={"title": "A Title"},
            errors=[],
            dropped=0,
        )
    )
    database.close()


def test_scrap_detail_offers_extractor_data_when_live_extractor_has_result(
    new_database: Callable[[], PostgresDB],
    client: FlaskClient,
    tmp_path: Path,
    extractor_scrap: tuple[int, int],
) -> None:
    extractor_id, scrap_id = extractor_scrap
    _store_result(new_database, scrap_id, extractor_id)

    response = client.get(f"/scraps/{scrap_id}")

    assert response.status_code == 200
    assert b"Extractor data" in response.data
    assert b"estadao-article" in response.data
    assert f"/scraps/{scrap_id}/extractions/{extractor_id}/download".encode() in response.data


def test_scrap_detail_marks_matching_extractor_without_result_as_pending(
    client: FlaskClient, extractor_scrap: tuple[int, int]
) -> None:
    extractor_id, scrap_id = extractor_scrap

    response = client.get(f"/scraps/{scrap_id}")

    assert b"Extractor data" in response.data
    assert b"estadao-article" in response.data
    assert b"no result yet" in response.data
    assert f"/scraps/{scrap_id}/extractions/{extractor_id}/download".encode() not in response.data


def test_scrap_detail_states_when_no_extractor_is_scoped_to_the_url(
    client: FlaskClient, seeded_ids: tuple[int, int]
) -> None:
    """Hiding the section made "no extractors configured" and "extractors exist
    but none match" render identically — silence the operator cannot act on."""
    first, _ = seeded_ids

    response = client.get(f"/scraps/{first}")

    assert b"Extractor data" in response.data
    assert b"No extractor is scoped to this URL" in response.data


def test_download_extraction_result_returns_json_attachment(
    new_database: Callable[[], PostgresDB],
    client: FlaskClient,
    tmp_path: Path,
    extractor_scrap: tuple[int, int],
) -> None:
    extractor_id, scrap_id = extractor_scrap
    _store_result(new_database, scrap_id, extractor_id)

    response = client.get(f"/scraps/{scrap_id}/extractions/{extractor_id}/download")

    assert response.status_code == 200
    assert response.mimetype == "application/json"
    disposition = response.headers["Content-Disposition"]
    assert f"scrap-{scrap_id}-extractor-{extractor_id}.json" in disposition
    payload = json.loads(response.data)
    assert payload["records"] == {"title": "A Title"}
    assert payload["extractor_name"] == "estadao-article"
    assert payload["scrap_id"] == scrap_id


def test_download_extraction_result_missing_returns_404(
    client: FlaskClient, extractor_scrap: tuple[int, int]
) -> None:
    extractor_id, scrap_id = extractor_scrap

    assert client.get(f"/scraps/{scrap_id}/extractions/{extractor_id}/download").status_code == 404
    assert client.get(f"/scraps/999/extractions/{extractor_id}/download").status_code == 404


def test_scrap_detail_places_extractor_data_above_extracted_text(
    new_database: Callable[[], PostgresDB],
    client: FlaskClient,
    tmp_path: Path,
    extractor_scrap: tuple[int, int],
) -> None:
    """Structured extractor output is the high-signal payload and must not sit
    below an unbounded dump of extracted text."""
    extractor_id, scrap_id = extractor_scrap
    _store_result(new_database, scrap_id, extractor_id)

    body = client.get(f"/scraps/{scrap_id}").data

    assert body.index(b"Extractor data") < body.index(b"Extracted text")


def test_scrap_detail_collapses_extracted_text_into_a_disclosure(
    new_database: Callable[[], PostgresDB],
    client: FlaskClient,
    tmp_path: Path,
    extractor_scrap: tuple[int, int],
) -> None:
    extractor_id, scrap_id = extractor_scrap
    _store_result(new_database, scrap_id, extractor_id)
    database = new_database()
    database.store_extracted_text(scrap_id, "A Title")
    database.close()

    body = client.get(f"/scraps/{scrap_id}").data.decode()

    summary = body.index("<summary>Extracted text")
    opening = body.rindex("<details", 0, summary)
    assert "</details>" not in body[opening:summary]
    assert "A Title" in body
