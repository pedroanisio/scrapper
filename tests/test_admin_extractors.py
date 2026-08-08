"""Admin UI for extractor management: list, create, edit, toggle, delete, dry-run preview.

Handlers must hold no business logic — they delegate to ExtractionService and
render what it returns (including line-annotated HXL compile errors).
"""

import io
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from flask import Flask
from flask.testing import FlaskClient

import src.admin.app as admin_module
from src.db.factory import DatabaseFactory
from src.db.postgres_db import PostgresDB
from src.domain.extraction.model import ExtractorDefinition, HxlRule, ScopeKind, UrlScope

RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'
OTHER_RULE = 'extract "other" { field body = $("p") | text | collapse }'
BAD_RULE = 'extract "x" { field a = @self | frobnicate }'
HTML = "<html><h1>  A   Title </h1><p>Body</p></html>"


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
def seeded(new_database: Callable[[], PostgresDB], tmp_path: Path, app: Flask) -> tuple[int, int]:
    """Returns (extractor_id, scrap_id) seeded directly through the repositories."""
    database = new_database()
    extractors, _ = DatabaseFactory.extractor_repositories(database)
    extractor_id = extractors.add(
        ExtractorDefinition.create(
            name="estadao-article",
            scope=UrlScope(ScopeKind.DOMAIN, "estadao.com.br"),
            rule=HxlRule(RULE),
        )
    )
    scrap_id = database.store_scrap("https://estadao.com.br/x", HTML)
    assert scrap_id is not None
    database.close()
    return extractor_id, scrap_id


def form(name: str = "new-extractor", rule: str = RULE, **overrides: str) -> dict[str, str]:
    data = {
        "name": name,
        "scope_kind": "domain",
        "scope_value": "example.com",
        "rule_source": rule,
    }
    data.update(overrides)
    return data


class TestListPage:
    def test_global_navigation_links_to_extractors(self, client: FlaskClient) -> None:
        response = client.get("/")

        assert response.status_code == 200
        assert b'href="/extractors"' in response.data
        assert b">Extractors</a>" in response.data

    def test_lists_definitions_with_scope_and_state(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        response = client.get("/extractors")
        assert response.status_code == 200
        assert b"estadao-article" in response.data
        assert b"estadao.com.br" in response.data
        assert b"enabled" in response.data.lower()

    def test_empty_state(self, client: FlaskClient) -> None:
        response = client.get("/extractors")
        assert response.status_code == 200
        assert b"No extractors" in response.data

    def test_empty_state_offers_the_create_action(self, client: FlaskClient) -> None:
        """An empty list must route the operator forward, not dead-end."""
        response = client.get("/extractors")

        body = response.data.decode()
        assert 'class="empty"' in body
        assert "/extractors/new" in body

    def test_state_renders_as_a_badge_not_bare_text(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        """State is scanned down a column; it needs the shared badge affordance."""
        response = client.get("/extractors")

        body = response.data.decode()
        assert '<span class="badge yes">enabled</span>' in body

    def test_disabled_extractor_uses_the_dormant_badge(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        """Disabled is dormant-but-healthy, so it must not borrow the warning colour."""
        extractor_id = seeded[0]
        client.post(f"/extractors/{extractor_id}/toggle")

        body = client.get("/extractors").data.decode()
        assert '<span class="badge off">disabled</span>' in body

    def test_destructive_action_is_marked_dangerous(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        """Delete must not look identical to the reversible toggle beside it."""
        body = client.get("/extractors").data.decode()

        assert 'class="danger"' in body

    def test_updated_timestamp_carries_its_absolute_value(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        """The relative age is the label; the exact instant stays reachable on hover."""
        body = client.get("/extractors").data.decode()

        assert "<time datetime=" in body

    def test_table_is_wrapped_in_a_panel(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        """Every other table in the admin sits inside a panel; this one too."""
        body = client.get("/extractors").data.decode()

        assert '<div class="panel">' in body


class TestCreate:
    def test_form_renders(self, client: FlaskClient) -> None:
        response = client.get("/extractors/new")
        assert response.status_code == 200
        assert b"rule_source" in response.data

    def test_valid_post_persists_and_redirects(self, client: FlaskClient) -> None:
        response = client.post("/extractors/new", data=form(), follow_redirects=True)
        assert response.status_code == 200
        assert b"new-extractor" in response.data

    def test_invalid_rule_rerenders_with_line_error_and_values(self, client: FlaskClient) -> None:
        response = client.post("/extractors/new", data=form(rule=BAD_RULE))
        assert response.status_code == 200
        assert b"line 1" in response.data
        assert b"frobnicate" in response.data  # entered rule preserved in the form

    def test_invalid_scope_value_rerenders_with_error(self, client: FlaskClient) -> None:
        response = client.post("/extractors/new", data=form(scope_kind="pattern", scope_value="["))
        assert response.status_code == 200
        assert b"invalid regex" in response.data

    def test_duplicate_name_rerenders_with_error(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        response = client.post("/extractors/new", data=form(name="estadao-article"))
        assert response.status_code == 200
        assert b"already in use" in response.data


class TestEditToggleDelete:
    def test_edit_form_prefilled(self, client: FlaskClient, seeded: tuple[int, int]) -> None:
        extractor_id, _ = seeded
        response = client.get(f"/extractors/{extractor_id}/edit")
        assert response.status_code == 200
        assert b"estadao-article" in response.data
        assert b"collapse | required" in response.data

    def test_edit_post_updates(self, client: FlaskClient, seeded: tuple[int, int]) -> None:
        extractor_id, _ = seeded
        response = client.post(
            f"/extractors/{extractor_id}/edit",
            data=form(name="renamed", rule=OTHER_RULE, scope_value="estadao.com.br"),
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert b"renamed" in response.data

    def test_edit_invalid_rule_rerenders_with_error(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        extractor_id, _ = seeded
        response = client.post(f"/extractors/{extractor_id}/edit", data=form(rule=BAD_RULE))
        assert response.status_code == 200
        assert b"line 1" in response.data

    def test_toggle_flips_enabled(self, client: FlaskClient, seeded: tuple[int, int]) -> None:
        extractor_id, _ = seeded
        response = client.post(f"/extractors/{extractor_id}/toggle", follow_redirects=True)
        assert response.status_code == 200
        assert b"disabled" in response.data.lower()

    def test_delete_removes(self, client: FlaskClient, seeded: tuple[int, int]) -> None:
        extractor_id, _ = seeded
        response = client.post(f"/extractors/{extractor_id}/delete", follow_redirects=True)
        assert response.status_code == 200
        assert b"estadao-article" not in response.data

    def test_unknown_extractor_404s(self, client: FlaskClient) -> None:
        assert client.get("/extractors/404/edit").status_code == 404
        assert client.post("/extractors/404/toggle").status_code == 404
        assert client.post("/extractors/404/delete").status_code == 404
        assert client.get("/extractors/404/test").status_code == 404


class TestDryRunPreview:
    def test_test_page_offers_capture_choice(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        extractor_id, _ = seeded
        response = client.get(f"/extractors/{extractor_id}/test")
        assert response.status_code == 200
        assert b"content_id" in response.data
        assert b"estadao.com.br/x" in response.data  # recent captures listed

    def test_dry_run_renders_records_and_coverage(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        extractor_id, scrap_id = seeded
        response = client.post(
            f"/extractors/{extractor_id}/test", data={"content_id": str(scrap_id)}
        )
        assert response.status_code == 200
        assert b"A Title" in response.data
        assert b"field coverage" in response.data
        assert b"OK" in response.data

    def test_dry_run_missing_capture_shows_error(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        extractor_id, _ = seeded
        response = client.post(f"/extractors/{extractor_id}/test", data={"content_id": "999"})
        assert response.status_code == 200
        # The id must appear, so an operator can tell WHICH capture was missing.
        assert b"capture 999 not found" in response.data.lower()


class TestPortability:
    """Export/import affordances in the admin UI (docs/extractor-portability.md §5)."""

    def test_export_all_downloads_a_bundle(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        response = client.get("/extractors/export")
        assert response.status_code == 200
        assert "attachment" in response.headers["Content-Disposition"]
        payload = json.loads(response.data)
        assert payload["format"] == "scrapper.extractors/v1"
        assert [e["name"] for e in payload["extractors"]] == ["estadao-article"]

    def test_export_one_downloads_a_single_entry_bundle(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        extractor_id, _ = seeded
        response = client.get(f"/extractors/{extractor_id}/export")
        assert response.status_code == 200
        assert (
            "scrapper-extractor-estadao-article.json" in (response.headers["Content-Disposition"])
        )

    def test_export_unknown_extractor_is_404(self, client: FlaskClient) -> None:
        assert client.get("/extractors/9999/export").status_code == 404

    def test_list_page_offers_import_and_export(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        body = client.get("/extractors").get_data(as_text=True)
        assert "/extractors/import" in body
        assert "/extractors/export" in body

    def test_import_round_trips_through_the_ui(
        self, client: FlaskClient, seeded: tuple[int, int]
    ) -> None:
        bundle = client.get("/extractors/export").data
        response = client.post(
            "/extractors/import",
            data={
                "bundle": (io.BytesIO(bundle), "b.json"),
                "on_conflict": "skip",
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert "skipped" in response.get_data(as_text=True)

    def test_import_dry_run_persists_nothing(self, client: FlaskClient) -> None:
        bundle = json.dumps(
            {
                "format": "scrapper.extractors/v1",
                "extractors": [
                    {
                        "name": "fresh",
                        "scope_kind": "domain",
                        "scope_value": "fresh.com",
                        "rule_source": RULE,
                    }
                ],
            }
        ).encode()
        response = client.post(
            "/extractors/import",
            data={"bundle": (io.BytesIO(bundle), "b.json"), "dry_run": "on"},
            content_type="multipart/form-data",
        )
        assert response.status_code == 200
        assert "Dry run" in response.get_data(as_text=True)
        assert "fresh" not in client.get("/extractors").get_data(as_text=True)

    def test_import_rejects_non_json_upload(self, client: FlaskClient) -> None:
        response = client.post(
            "/extractors/import",
            data={"bundle": (io.BytesIO(b"not json"), "b.json")},
            content_type="multipart/form-data",
        )
        assert response.status_code == 200
        assert "Not valid JSON" in response.get_data(as_text=True)

    def test_import_without_a_file_reports_an_error(self, client: FlaskClient) -> None:
        response = client.post("/extractors/import", data={}, content_type="multipart/form-data")
        assert "Choose a bundle file" in response.get_data(as_text=True)

    def test_import_surfaces_a_compile_error_without_persisting(self, client: FlaskClient) -> None:
        bundle = json.dumps(
            {
                "format": "scrapper.extractors/v1",
                "extractors": [
                    {
                        "name": "broken",
                        "scope_kind": "domain",
                        "scope_value": "b.com",
                        "rule_source": BAD_RULE,
                    }
                ],
            }
        ).encode()
        response = client.post(
            "/extractors/import",
            data={"bundle": (io.BytesIO(bundle), "b.json")},
            content_type="multipart/form-data",
        )
        assert "Import failed" in response.get_data(as_text=True)
        assert "broken" not in client.get("/extractors").get_data(as_text=True)
