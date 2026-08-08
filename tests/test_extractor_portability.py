"""Extractor export/import: bundle format, conflict policies, atomicity.

Acceptance criteria for docs/extractor-portability.md. Covers the service
layer, the REST surface, and the round-trip property that makes the feature
worth having: an exported bundle re-imports to an identical extractor set.
"""

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from src.api import extractor_routes
from src.api.routes import get_database
from src.app import create_app
from src.application.extraction.use_cases import (
    BUNDLE_FORMAT,
    ExtractionService,
    ImportConflictError,
    UnsupportedBundleFormat,
)
from src.db.factory import DatabaseFactory
from src.db.postgres_db import PostgresDB

RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'
OTHER_RULE = 'extract "other" { field body = $("p") | text | collapse }'
BAD_RULE = 'extract "bad" { field a = $("h1") | frobnicate }'


class ASGIClient:
    def __init__(self, app: FastAPI) -> None:
        self.app = app

    def request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(send())


def make_service(database: PostgresDB) -> ExtractionService:
    extractors, results = DatabaseFactory.extractor_repositories(database)
    return ExtractionService(
        extractors=extractors,
        results=results,
        captures=extractor_routes.DatabaseCaptureReader(database),
    )


@pytest.fixture
def service(new_database: Callable[[], PostgresDB], tmp_path: Path) -> Iterator[ExtractionService]:
    database = new_database()
    yield make_service(database)
    database.close()


@pytest.fixture
def harness(
    new_database: Callable[[], PostgresDB], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[ASGIClient, PostgresDB]]:
    database = new_database()
    app = create_app()

    async def inline(function: object, *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)  # type: ignore[operator]

    async def override_database() -> PostgresDB:
        return database

    async def override_service() -> object:
        return extractor_routes.get_extraction_service(database)

    monkeypatch.setattr(extractor_routes, "run_in_threadpool", inline)
    app.dependency_overrides[get_database] = override_database
    app.dependency_overrides[extractor_routes.get_extraction_service] = override_service
    yield ASGIClient(app), database
    database.close()


def entry(name: str, *, rule: str = RULE, kind: str = "domain", value: str = "e.com") -> Any:
    return {"name": name, "scope_kind": kind, "scope_value": value, "rule_source": rule}


def seed(service: ExtractionService, name: str, **kwargs: Any) -> Any:
    item = entry(name, **kwargs)
    return service.create_extractor(**item)


class TestBundleFormat:
    def test_export_one_returns_a_single_entry_bundle(self, service: ExtractionService) -> None:
        created = seed(service, "veja-article")
        bundle = service.export_extractor(created.id)
        assert bundle["format"] == BUNDLE_FORMAT
        assert [e["name"] for e in bundle["extractors"]] == ["veja-article"]

    def test_exported_entry_carries_exactly_the_behavioural_fields(
        self, service: ExtractionService
    ) -> None:
        created = seed(service, "veja-article", kind="exact", value="https://e.com/")
        [item] = service.export_extractor(created.id)["extractors"]
        assert item == {
            "name": "veja-article",
            "scope_kind": "exact",
            "scope_value": "https://e.com/",
            "rule_source": RULE,
        }

    def test_export_omits_instance_local_identity(self, service: ExtractionService) -> None:
        created = seed(service, "veja-article")
        [item] = service.export_extractor(created.id)["extractors"]
        for field in ("id", "created_at", "updated_at", "enabled"):
            assert field not in item

    def test_export_all_is_sorted_by_name_for_diffability(self, service: ExtractionService) -> None:
        for name in ("zulu", "alpha", "mike"):
            seed(service, name, value=f"{name}.com")
        bundle = service.export_all_extractors()
        assert [e["name"] for e in bundle["extractors"]] == ["alpha", "mike", "zulu"]

    def test_export_all_on_empty_instance_is_an_empty_bundle(
        self, service: ExtractionService
    ) -> None:
        bundle = service.export_all_extractors()
        assert bundle["extractors"] == []
        assert bundle["format"] == BUNDLE_FORMAT

    def test_export_all_includes_disabled_extractors(self, service: ExtractionService) -> None:
        created = seed(service, "off")
        service.update_extractor(created.id, enabled=False)
        assert [e["name"] for e in service.export_all_extractors()["extractors"]] == ["off"]


class TestImportRoundTrip:
    def test_export_all_then_import_into_empty_instance_reproduces_the_set(
        self, new_database: Callable[[], PostgresDB], service: ExtractionService, tmp_path: Path
    ) -> None:
        seed(service, "a-one", value="one.com")
        seed(service, "b-two", rule=OTHER_RULE, value="two.com")
        bundle = service.export_all_extractors()

        target_db = new_database()
        target = make_service(target_db)
        report = target.import_extractors(bundle)
        assert report["created"] == 2
        assert target.export_all_extractors()["extractors"] == bundle["extractors"]
        target_db.close()

    def test_reimporting_own_export_with_skip_is_a_noop(self, service: ExtractionService) -> None:
        seed(service, "veja-article")
        before = service.export_all_extractors()
        report = service.import_extractors(before, on_conflict="skip")
        assert (report["created"], report["skipped"]) == (0, 1)
        # `exported_at` is a fresh timestamp per call, so compare the payload.
        assert service.export_all_extractors()["extractors"] == before["extractors"]

    def test_disabled_state_is_not_preserved_across_a_round_trip(
        self, new_database: Callable[[], PostgresDB], service: ExtractionService, tmp_path: Path
    ) -> None:
        """Documented lossy edge: imports always land enabled.

        Pinned so the asymmetry in docs/extractor-portability.md cannot change
        silently. An operator disabling a rule then restoring from backup gets
        an enabled rule back.
        """
        created = seed(service, "off")
        service.update_extractor(created.id, enabled=False)
        bundle = service.export_all_extractors()

        target_db = new_database()
        target = make_service(target_db)
        target.import_extractors(bundle)
        [restored] = target.list_extractors()
        assert restored.enabled is True
        target_db.close()


class TestConflictPolicies:
    def test_skip_leaves_the_stored_definition_untouched(self, service: ExtractionService) -> None:
        original = seed(service, "dup", value="original.com")
        report = service.import_extractors(
            {"format": BUNDLE_FORMAT, "extractors": [entry("dup", value="incoming.com")]},
            on_conflict="skip",
        )
        assert report["skipped"] == 1
        assert service.get_extractor(original.id).scope.value == "original.com"

    def test_replace_updates_in_place_and_preserves_id(self, service: ExtractionService) -> None:
        """id must survive: extraction_results FK-cascades on extractor delete."""
        original = seed(service, "dup", value="original.com")
        report = service.import_extractors(
            {
                "format": BUNDLE_FORMAT,
                "extractors": [entry("dup", rule=OTHER_RULE, value="incoming.com")],
            },
            on_conflict="replace",
        )
        assert report["replaced"] == 1
        updated = service.get_extractor(original.id)
        assert updated.id == original.id
        assert updated.scope.value == "incoming.com"
        assert updated.rule.source == OTHER_RULE

    def test_fail_aborts_and_persists_nothing(self, service: ExtractionService) -> None:
        seed(service, "dup", value="original.com")
        bundle = {
            "format": BUNDLE_FORMAT,
            "extractors": [entry("fresh", value="fresh.com"), entry("dup", value="x.com")],
        }
        with pytest.raises(ImportConflictError):
            service.import_extractors(bundle, on_conflict="fail")
        assert {d.name for d in service.list_extractors()} == {"dup"}

    def test_default_policy_is_skip(self, service: ExtractionService) -> None:
        seed(service, "dup", value="original.com")
        report = service.import_extractors(
            {"format": BUNDLE_FORMAT, "extractors": [entry("dup", value="incoming.com")]}
        )
        assert report["skipped"] == 1


class TestAtomicity:
    def test_one_invalid_rule_prevents_every_entry_from_persisting(
        self, service: ExtractionService
    ) -> None:
        bundle = {
            "format": BUNDLE_FORMAT,
            "extractors": [
                entry("good-one", value="a.com"),
                entry("good-two", value="b.com"),
                entry("broken", rule=BAD_RULE, value="c.com"),
            ],
        }
        with pytest.raises(ValueError):
            service.import_extractors(bundle)
        assert service.list_extractors() == []

    def test_invalid_scope_prevents_persistence(self, service: ExtractionService) -> None:
        bundle = {
            "format": BUNDLE_FORMAT,
            "extractors": [entry("ok", value="a.com"), entry("bad", kind="domain", value="!!!")],
        }
        with pytest.raises(ValueError):
            service.import_extractors(bundle)
        assert service.list_extractors() == []

    def test_duplicate_names_within_a_bundle_are_rejected(self, service: ExtractionService) -> None:
        bundle = {
            "format": BUNDLE_FORMAT,
            "extractors": [entry("same", value="a.com"), entry("same", value="b.com")],
        }
        with pytest.raises(ValueError, match="duplicate"):
            service.import_extractors(bundle)
        assert service.list_extractors() == []


class TestDryRun:
    def test_dry_run_reports_actions_without_persisting(self, service: ExtractionService) -> None:
        seed(service, "existing", value="existing.com")
        report = service.import_extractors(
            {
                "format": BUNDLE_FORMAT,
                "extractors": [entry("existing", value="x.com"), entry("fresh", value="f.com")],
            },
            on_conflict="replace",
            dry_run=True,
        )
        assert report["dry_run"] is True
        assert (report["replaced"], report["created"]) == (1, 1)
        assert {d.name for d in service.list_extractors()} == {"existing"}

    def test_dry_run_creates_report_prospective_ids_as_none(
        self, service: ExtractionService
    ) -> None:
        report = service.import_extractors(
            {"format": BUNDLE_FORMAT, "extractors": [entry("fresh", value="f.com")]},
            dry_run=True,
        )
        assert report["items"][0] == {
            "index": 0,
            "name": "fresh",
            "action": "created",
            "id": None,
        }


class TestBundleValidation:
    def test_unknown_format_is_rejected_and_names_what_is_accepted(
        self, service: ExtractionService
    ) -> None:
        with pytest.raises(UnsupportedBundleFormat, match=BUNDLE_FORMAT):
            service.import_extractors({"format": "scrapper.extractors/v2", "extractors": []})

    def test_missing_format_is_rejected(self, service: ExtractionService) -> None:
        with pytest.raises(UnsupportedBundleFormat):
            service.import_extractors({"extractors": []})

    def test_extractors_must_be_a_list(self, service: ExtractionService) -> None:
        with pytest.raises(ValueError):
            service.import_extractors({"format": BUNDLE_FORMAT, "extractors": {}})

    def test_empty_bundle_is_a_valid_noop(self, service: ExtractionService) -> None:
        report = service.import_extractors({"format": BUNDLE_FORMAT, "extractors": []})
        assert report["total"] == 0
        assert service.list_extractors() == []

    def test_unknown_conflict_policy_is_rejected(self, service: ExtractionService) -> None:
        with pytest.raises(ValueError):
            service.import_extractors(
                {"format": BUNDLE_FORMAT, "extractors": []}, on_conflict="obliterate"
            )


class TestRestSurface:
    def create(self, client: ASGIClient, name: str, **kwargs: Any) -> Any:
        return client.request("POST", "/api/extractors", json=entry(name, **kwargs))

    def test_export_one(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        created = self.create(client, "veja-article").json()
        response = client.request("GET", f"/api/extractors/{created['id']}/export")
        assert response.status_code == 200
        assert response.json()["extractors"][0]["name"] == "veja-article"

    def test_export_one_sets_a_download_filename(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, _ = harness
        created = self.create(client, "veja-article").json()
        response = client.request("GET", f"/api/extractors/{created['id']}/export")
        disposition = response.headers["content-disposition"]
        assert "attachment" in disposition
        assert "scrapper-extractor-veja-article.json" in disposition

    def test_export_filename_is_slugified_against_header_injection(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, _ = harness
        created = self.create(client, 'a/b c"d').json()
        response = client.request("GET", f"/api/extractors/{created['id']}/export")
        disposition = response.headers["content-disposition"]
        assert '"' not in disposition.split("filename=")[1][1:-1]
        assert "/" not in disposition.split("filename=")[1]

    def test_export_unknown_extractor_is_404(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        assert client.request("GET", "/api/extractors/9999/export").status_code == 404

    def test_export_all(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        self.create(client, "b-two", value="two.com")
        self.create(client, "a-one", value="one.com")
        response = client.request("GET", "/api/extractors/export")
        assert response.status_code == 200
        assert [e["name"] for e in response.json()["extractors"]] == ["a-one", "b-two"]

    def test_import_creates(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        response = client.request(
            "POST",
            "/api/extractors/import",
            json={"format": BUNDLE_FORMAT, "extractors": [entry("fresh", value="f.com")]},
        )
        assert response.status_code == 200
        assert response.json()["created"] == 1

    def test_import_conflict_with_fail_is_409(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        self.create(client, "dup", value="d.com")
        response = client.request(
            "POST",
            "/api/extractors/import",
            json={
                "format": BUNDLE_FORMAT,
                "extractors": [entry("dup", value="d.com")],
                "on_conflict": "fail",
            },
        )
        assert response.status_code == 409

    def test_import_invalid_rule_is_422_and_persists_nothing(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, _ = harness
        response = client.request(
            "POST",
            "/api/extractors/import",
            json={
                "format": BUNDLE_FORMAT,
                "extractors": [entry("ok", value="a.com"), entry("bad", rule=BAD_RULE)],
            },
        )
        assert response.status_code == 422
        assert client.request("GET", "/api/extractors").json()["total"] == 0

    def test_import_unknown_format_is_400(self, harness: tuple[ASGIClient, PostgresDB]) -> None:
        client, _ = harness
        response = client.request(
            "POST",
            "/api/extractors/import",
            json={"format": "scrapper.extractors/v2", "extractors": []},
        )
        assert response.status_code == 400

    def test_rest_round_trip_export_then_import(
        self, harness: tuple[ASGIClient, PostgresDB]
    ) -> None:
        client, _ = harness
        self.create(client, "veja-article", value="veja.abril.com.br")
        exported = client.request("GET", "/api/extractors/export").json()
        report = client.request("POST", "/api/extractors/import", json=exported).json()
        assert report["skipped"] == 1
        assert (
            client.request("GET", "/api/extractors/export").json()["extractors"]
            == exported["extractors"]
        )
