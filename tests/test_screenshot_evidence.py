"""Screenshot evidence must survive the capture that produced it.

``grab_screenshot`` has always worked, but the bytes landed on an in-memory
dataclass field that nothing read: a challenge screenshot was collected and
then garbage-collected. These tests fix the whole path — observation to object
store to capture row to every read surface — and guard the design rule that the
PNG never travels inside a capture row or a JSON response body.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.application.capture_use_cases import capture_and_store
from src.domain.capture_job import CaptureRecord, CaptureState
from src.services.capture import CaptureObservation, CaptureOutcome

PNG = b"\x89PNG\r\n\x1a\n" + b"screenshot-bytes"


class _RecordingStore:
    """Evidence store that remembers what it was asked to keep."""

    def __init__(self, key: str | None = "captures/1/shot.png") -> None:
        self.key = key
        self.puts: list[tuple[int, bytes]] = []

    def put_screenshot(self, *, capture_id: int, payload: bytes | None) -> str | None:
        if not payload:
            return None
        self.puts.append((capture_id, payload))
        return self.key

    def presigned_url(self, key: str | None) -> str | None:
        return f"https://storage.test/{key}" if key else None

    def fetch(self, key: str | None) -> bytes | None:
        return PNG if key else None


class _Gateway:
    def __init__(self, observation: CaptureObservation) -> None:
        self.observation = observation

    def capture(self, url: str, *, capture_id: int | None = None) -> CaptureObservation:
        return self.observation


def _challenge(screenshot: bytes | None = PNG) -> CaptureObservation:
    return CaptureObservation(
        outcome=CaptureOutcome.CHALLENGE_DETECTED,
        requested_url="https://blocked.test/a",
        final_url="https://blocked.test/a",
        title="Just a moment",
        elapsed_seconds=1.0,
        content_sha256="deadbeef",
        error_code="challenge_detected",
        message="An anti-bot challenge blocked capture.",
        screenshot=screenshot,
    )


class TestPersistenceOnChallenge:
    """A blocked capture keeps its evidence and points at it."""

    def test_challenge_screenshot_is_stored_and_referenced_by_the_capture(
        self, postgres_db: Any
    ) -> None:
        store = _RecordingStore()
        capture = postgres_db.create_capture("https://blocked.test/a")

        result = capture_and_store(
            "https://blocked.test/a",
            database=postgres_db,
            gateway=_Gateway(_challenge()),
            capture=capture,
            evidence_store=store,
        )

        assert store.puts == [(capture.id, PNG)], "the screenshot was never handed to the store"
        assert result.capture.screenshot_key == store.key
        reread = postgres_db.get_capture(capture.id)
        assert reread is not None
        assert reread.screenshot_key == store.key, "the key did not survive a reread"

    def test_capture_reaches_awaiting_human_with_its_evidence(self, postgres_db: Any) -> None:
        store = _RecordingStore()
        capture = postgres_db.create_capture("https://blocked.test/b")

        result = capture_and_store(
            "https://blocked.test/b",
            database=postgres_db,
            gateway=_Gateway(_challenge()),
            capture=capture,
            evidence_store=store,
        )

        assert result.capture.state is CaptureState.AWAITING_HUMAN
        assert result.capture.screenshot_key is not None

    def test_a_storage_failure_still_leaves_a_durable_capture(self, postgres_db: Any) -> None:
        """PALS: unavailable evidence storage must not lose the capture itself."""
        store = _RecordingStore(key=None)
        capture = postgres_db.create_capture("https://blocked.test/c")

        result = capture_and_store(
            "https://blocked.test/c",
            database=postgres_db,
            gateway=_Gateway(_challenge()),
            capture=capture,
            evidence_store=store,
        )

        assert result.capture.state is CaptureState.AWAITING_HUMAN
        assert result.capture.screenshot_key is None

    def test_successful_capture_stores_no_screenshot(self, postgres_db: Any) -> None:
        """Evidence is failure evidence: a good capture already has its HTML."""
        store = _RecordingStore()
        observation = CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://ok.test/a",
            final_url="https://ok.test/a",
            title="Fine",
            elapsed_seconds=0.5,
            content_sha256="cafe",
            content="<html><body>ok</body></html>",
        )
        capture = postgres_db.create_capture("https://ok.test/a")

        result = capture_and_store(
            "https://ok.test/a",
            database=postgres_db,
            gateway=_Gateway(observation),
            capture=capture,
            evidence_store=store,
        )

        assert store.puts == [], "a successful capture paid for a screenshot"
        assert result.capture.screenshot_key is None


class TestCaptureRecordContract:
    def test_screenshot_key_defaults_to_absent(self) -> None:
        record = CaptureRecord(
            id=1,
            requested_url="https://x.test",
            final_url=None,
            state=CaptureState.QUEUED,
            outcome=None,
            title="",
            elapsed_seconds=0.0,
            content_sha256=None,
            error_code=None,
            message=None,
            scrap_id=None,
            created_at="now",
            updated_at="now",
        )
        assert record.screenshot_key is None

    def test_record_carries_the_key_not_the_bytes(self) -> None:
        """A row read must never drag a PNG with it."""
        annotations = CaptureRecord.__annotations__
        assert "screenshot_key" in annotations
        assert "screenshot" not in annotations, "raw bytes leaked into the durable record"
        assert "bytes" not in str(annotations["screenshot_key"])


class TestMigration:
    def test_rows_predating_the_column_are_migrated(self, postgres_dsn: str) -> None:
        """An existing deployment upgrades without losing its capture history."""
        import psycopg

        from src.db.migrations import CORE_POSTGRES_MIGRATIONS, apply_postgres_migrations

        with psycopg.connect(postgres_dsn) as connection:
            with connection.cursor() as cursor:
                cursor.execute("DROP TABLE IF EXISTS capture_jobs CASCADE")
                cursor.execute("DROP TABLE IF EXISTS schema_version CASCADE")
                cursor.execute(
                    """
                    CREATE TABLE capture_jobs (
                        id SERIAL PRIMARY KEY,
                        requested_url TEXT NOT NULL,
                        final_url TEXT,
                        state TEXT NOT NULL,
                        outcome TEXT,
                        title TEXT NOT NULL DEFAULT '',
                        elapsed_seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
                        content_sha256 TEXT,
                        error_code TEXT,
                        message TEXT,
                        scrap_id INTEGER,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
                cursor.execute(
                    "INSERT INTO capture_jobs (requested_url, state) VALUES (%s, %s)",
                    ("https://legacy.test/a", "captured"),
                )
            connection.commit()

            apply_postgres_migrations(
                connection, migrations=CORE_POSTGRES_MIGRATIONS, component="core"
            )

            with connection.cursor() as cursor:
                cursor.execute("SELECT requested_url, screenshot_key FROM capture_jobs ORDER BY id")
                rows = cursor.fetchall()

        assert rows == [("https://legacy.test/a", None)]

    def test_the_migration_ladder_stays_ordered_and_gapless(self) -> None:
        """The ladder is forward-only, so order and continuity are the invariant.

        Asserting that *this* migration is last was self-defeating: every later
        migration broke a screenshot test that has nothing to do with it. What
        actually matters is that the screenshot migration is registered, and
        that the ladder it joined stays well-formed.
        """
        from src.db.migrations import CORE_POSTGRES_MIGRATIONS

        versions = [m.version for m in CORE_POSTGRES_MIGRATIONS]
        assert versions == sorted(versions), "migrations must be ordered"
        assert versions == list(range(1, len(versions) + 1)), "versions must be gapless"
        assert any("screenshot" in m.name.lower() for m in CORE_POSTGRES_MIGRATIONS)


class TestServiceResponseDoesNotLeakBytes:
    """The capture service response must never carry raw PNG bytes."""

    def test_observation_bytes_are_dropped_explicitly(self) -> None:
        from src.capture_app import CaptureServiceResponse

        response = CaptureServiceResponse.from_observation(_challenge())

        assert not hasattr(response, "screenshot")
        assert "screenshot" not in response.model_dump_json()

    def test_a_new_field_cannot_silently_start_leaking_bytes(self) -> None:
        """Regression: from_observation splatted **__dict__ into the model."""
        from src.capture_app import CaptureServiceResponse

        assert "screenshot" not in CaptureServiceResponse.model_fields


class TestApiSurface:
    def test_capture_metadata_exposes_a_screenshot_url(self) -> None:
        from src.api.schemas import CaptureMetadataResponse

        record = CaptureRecord(
            id=3,
            requested_url="https://blocked.test/a",
            final_url="https://blocked.test/a",
            state=CaptureState.AWAITING_HUMAN,
            outcome=CaptureOutcome.CHALLENGE_DETECTED,
            title="Just a moment",
            elapsed_seconds=1.0,
            content_sha256="a" * 64,
            error_code="challenge_detected",
            message="blocked",
            scrap_id=None,
            created_at="now",
            updated_at="now",
            screenshot_key="captures/3/shot.png",
        )

        response = CaptureMetadataResponse.from_record(
            record, screenshot_url="https://storage.test/captures/3/shot.png"
        )

        assert response.screenshot_url == "https://storage.test/captures/3/shot.png"
        assert "screenshot_key" not in response.model_dump(), "internal key leaked to clients"

    def test_absent_evidence_yields_a_null_url(self) -> None:
        from src.api.schemas import CaptureMetadataResponse

        record = CaptureRecord(
            id=4,
            requested_url="https://ok.test/a",
            final_url=None,
            state=CaptureState.QUEUED,
            outcome=None,
            title="",
            elapsed_seconds=0.0,
            content_sha256=None,
            error_code=None,
            message=None,
            scrap_id=None,
            created_at="now",
            updated_at="now",
        )
        assert CaptureMetadataResponse.from_record(record).screenshot_url is None

    def test_get_capture_returns_the_url_for_a_blocked_capture(self, postgres_db: Any) -> None:
        """End-to-end through the real route, not just the schema."""
        import asyncio

        import httpx
        from fastapi import FastAPI

        from src.api import routes as api_routes
        from src.api.routes import get_database, router

        database = postgres_db
        capture = database.create_capture("https://blocked.test/api")
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        database.transition_capture(
            capture.id,
            CaptureState.AWAITING_HUMAN,
            outcome=CaptureOutcome.CHALLENGE_DETECTED,
            error_code="challenge_detected",
            screenshot_key="captures/x/shot.png",
        )

        application = FastAPI()
        application.include_router(router)
        application.dependency_overrides[get_database] = lambda: database
        application.dependency_overrides[api_routes.get_evidence_store] = lambda: _RecordingStore()

        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.get(f"/captures/{capture.id}")

        response = asyncio.run(send())

        assert response.status_code == 200, response.text
        assert response.json()["screenshot_url"] is not None


class TestMcpSurface:
    def test_get_capture_tool_exposes_the_screenshot_url(self) -> None:
        """The MCP surface must expose the capability the REST API does."""
        import inspect

        from src.mcp_server import server

        source = inspect.getsource(server)
        assert "screenshot_url" in source, "MCP get_capture hides the evidence"

    def test_mcp_documents_the_evidence_field(self) -> None:
        import inspect

        from src.mcp_server import server

        doc = inspect.getsource(server)
        assert "screenshot" in doc.lower()


class TestNoVncCollectsEvidence:
    """The interactive path is where a human most needs to see the block."""

    def test_snapshot_passes_a_screenshot_to_classification(self) -> None:
        import inspect

        from src.services import novnc

        source = inspect.getsource(novnc.NoVNCSessionManager.snapshot)
        assert "screenshot=" in source, "the interactive snapshot collects no evidence"


@pytest.mark.parametrize(
    "outcome",
    [CaptureOutcome.CHALLENGE_DETECTED, CaptureOutcome.NAVIGATION_FAILED],
)
def test_every_non_success_outcome_can_carry_evidence(
    postgres_db: Any, outcome: CaptureOutcome
) -> None:
    """Evidence is retained for any failure, not only anti-bot challenges."""
    store = _RecordingStore()
    observation = CaptureObservation(
        outcome=outcome,
        requested_url="https://blocked.test/z",
        final_url="https://blocked.test/z",
        title="nope",
        elapsed_seconds=0.2,
        error_code=outcome.value,
        message="failed",
        screenshot=PNG,
    )
    capture = postgres_db.create_capture("https://blocked.test/z")

    result = capture_and_store(
        "https://blocked.test/z",
        database=postgres_db,
        gateway=_Gateway(observation),
        capture=capture,
        evidence_store=store,
    )

    assert result.capture.screenshot_key is not None


def test_screenshot_key_is_read_by_name_not_by_physical_position(postgres_db: Any) -> None:
    """Capture reads project columns by name, so physical order cannot break them.

    This test used to assert ``screenshot_key`` sat at physical index 17, because
    ``_capture_from_row`` decoded the result of ``SELECT *`` positionally. That
    made the *table's* column order -- bootstrap DDL order followed by migration
    registration order -- a load-bearing contract: interposing a migration ahead
    of this column shifted every later field into the wrong slot, decoding a
    timestamp as a URL with nothing to catch it.

    The adapter now names its columns (``_CAPTURE_COLUMNS``), so the invariant
    worth pinning is the *decoupling*: the column must be reachable by name and
    absent from any positional projection. Verified by interposing a migration
    ahead of ``screenshot_key`` -- every capture-decode test still passed while
    the old index assertion failed, which is exactly the coupling being removed.
    """
    from src.db.postgres_db import _CAPTURE_COLUMNS

    with postgres_db.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_name = 'capture_jobs' AND column_name = 'screenshot_key'
            """
        )
        assert cursor.fetchone() is not None, "capture_jobs has no screenshot_key column"

    projection = [column.strip() for column in _CAPTURE_COLUMNS.split(",")]

    assert "screenshot_key" in projection, (
        "screenshot_key dropped out of the named capture projection; "
        "every read would return it as absent"
    )
    assert "*" not in _CAPTURE_COLUMNS, (
        "capture reads reverted to a star projection, which reinstates the "
        "positional column-order contract this column previously depended on"
    )


def test_capture_worker_hands_evidence_storage_to_the_use_case() -> None:
    """The worker is where real captures happen; without this the feature is dead.

    A screenshot persisted only in tests is the exact defect this work closes:
    ``grab_screenshot`` already worked before, and still nothing was retained,
    because no production caller passed a store.
    """
    import inspect

    from src.workers import capture_worker

    source = inspect.getsource(capture_worker)
    assert "evidence_store=" in source, "the worker captures evidence and then drops it"


class TestAdminSurface:
    """An operator diagnosing a block needs to see what blocked it."""

    def test_capture_status_page_renders_the_retained_screenshot(self, postgres_db: Any) -> None:
        from src.admin.app import create_app

        capture = postgres_db.create_capture("https://blocked.test/admin")
        postgres_db.transition_capture(capture.id, CaptureState.NAVIGATING)
        postgres_db.transition_capture(
            capture.id,
            CaptureState.AWAITING_HUMAN,
            outcome=CaptureOutcome.CHALLENGE_DETECTED,
            error_code="challenge_detected",
            screenshot_key="captures/admin/shot.png",
        )

        app = create_app()
        app.config.update(
            TESTING=True,
            DB_PROVIDER=lambda: postgres_db,
            EVIDENCE_PROVIDER=lambda: _RecordingStore(),
        )
        with app.test_client() as client:
            page = client.get(f"/captures/{capture.id}").get_data(as_text=True)

        assert "storage.test" in page, "the screenshot is not shown to the operator"
        assert "<img" in page, "evidence must render as an image, not a bare link"

    def test_page_without_evidence_shows_no_broken_image(self, postgres_db: Any) -> None:
        from src.admin.app import create_app

        capture = postgres_db.create_capture("https://ok.test/admin")

        app = create_app()
        app.config.update(
            TESTING=True,
            DB_PROVIDER=lambda: postgres_db,
            EVIDENCE_PROVIDER=lambda: _RecordingStore(key=None),
        )
        with app.test_client() as client:
            page = client.get(f"/captures/{capture.id}").get_data(as_text=True)

        assert "storage.test" not in page


class TestComposeWiring:
    """Evidence settings must reach the processes that read them.

    Object storage was deployed in Compose long before any code used it. The
    inverse failure is just as silent: code that reads MINIO_* while no service
    receives those variables retains nothing, and the only symptom is a
    permanently null screenshot_url.
    """

    def _compose(self) -> str:
        from pathlib import Path

        return Path(__file__).resolve().parents[1].joinpath("docker-compose.yml").read_text()

    def test_the_shared_data_environment_carries_object_storage_settings(self) -> None:
        compose = self._compose()
        anchor = compose.split("x-capture-environment:")[0]

        for key in ("MINIO_ENDPOINT", "MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD", "MINIO_BUCKET"):
            assert key in anchor, (
                f"{key} is absent from the shared data environment, so the API, admin, "
                "and capture worker cannot retain or serve evidence in Compose"
            )

    def test_the_evidence_writer_depends_on_the_bucket_being_ready(self) -> None:
        """A writer that starts before the bucket exists would log warnings for nothing."""
        compose = self._compose()
        assert "minio_bootstrap" in compose


class TestSuccessScreenshotSetting:
    """A rendered page can keep its own screenshot, when the operator asks for it.

    Failure evidence is free: a blocked capture discards its body, so the image
    replaces something already lost. A successful capture is different — the
    HTML is retained, so the PNG is a pure addition, paid on every crawled page.
    It is therefore opt-in rather than the default.
    """

    def test_default_keeps_the_screenshot_off_for_a_successful_capture(self) -> None:
        from src.config import Settings

        assert Settings().screenshot_on_success is False, (
            "retaining an image for every captured page must be a deliberate choice"
        )

    def test_a_successful_capture_retains_no_screenshot_when_disabled(self) -> None:
        from src.services.capture import classify_rendered_page

        observation = classify_rendered_page(
            requested_url="https://ok.test/a",
            final_url="https://ok.test/a",
            title="Fine",
            content="<html><body>a real document</body></html>",
            elapsed_seconds=0.4,
            screenshot=PNG,
            keep_on_success=False,
        )

        assert observation.outcome is CaptureOutcome.CAPTURED
        assert observation.screenshot is None

    def test_a_successful_capture_retains_its_screenshot_when_enabled(self) -> None:
        from src.services.capture import classify_rendered_page

        observation = classify_rendered_page(
            requested_url="https://ok.test/a",
            final_url="https://ok.test/a",
            title="Fine",
            content="<html><body>a real document</body></html>",
            elapsed_seconds=0.4,
            screenshot=PNG,
            keep_on_success=True,
        )

        assert observation.outcome is CaptureOutcome.CAPTURED
        assert observation.screenshot == PNG

    def test_a_challenge_keeps_its_evidence_regardless_of_the_setting(self) -> None:
        """Failure evidence is never governed by the success-retention switch."""
        from src.services.capture import classify_rendered_page

        for keep in (True, False):
            observation = classify_rendered_page(
                requested_url="https://blocked.test/a",
                final_url="https://blocked.test/a",
                title="Just a moment",
                content="<html>_cf_chl_opt</html>",
                elapsed_seconds=0.4,
                screenshot=PNG,
                keep_on_success=keep,
            )
            assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
            assert observation.screenshot == PNG, "failure evidence was dropped"


class TestSuccessfulCaptureEvidenceIsPersisted:
    """A retained success screenshot must reach storage and the capture row."""

    def test_a_captured_page_stores_its_screenshot(self, postgres_db: Any) -> None:
        store = _RecordingStore()
        observation = CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://ok.test/shot",
            final_url="https://ok.test/shot",
            title="Fine",
            elapsed_seconds=0.5,
            content_sha256="c" * 64,
            content="<html><body>ok</body></html>",
            screenshot=PNG,
        )
        capture = postgres_db.create_capture("https://ok.test/shot")

        capture_and_store(
            "https://ok.test/shot",
            database=postgres_db,
            gateway=_Gateway(observation),
            capture=capture,
            evidence_store=store,
        )

        assert store.puts == [(capture.id, PNG)], "a retained success image never reached storage"
        reread = postgres_db.get_capture(capture.id)
        assert reread is not None
        assert reread.screenshot_key == store.key, "the key did not survive the success path"

    def test_a_captured_page_without_a_screenshot_stores_nothing(self, postgres_db: Any) -> None:
        store = _RecordingStore()
        observation = CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://ok.test/none",
            final_url="https://ok.test/none",
            title="Fine",
            elapsed_seconds=0.5,
            content_sha256="d" * 64,
            content="<html><body>ok</body></html>",
        )
        capture = postgres_db.create_capture("https://ok.test/none")

        capture_and_store(
            "https://ok.test/none",
            database=postgres_db,
            gateway=_Gateway(observation),
            capture=capture,
            evidence_store=store,
        )

        assert store.puts == []


class TestScrapDetailShowsEvidence:
    """The page an operator actually lands on must show the image."""

    def test_scrap_detail_renders_the_screenshot(self, postgres_db: Any) -> None:
        from src.admin.app import create_app

        observation = CaptureObservation(
            outcome=CaptureOutcome.CAPTURED,
            requested_url="https://ok.test/scrap",
            final_url="https://ok.test/scrap",
            title="Fine",
            elapsed_seconds=0.4,
            content_sha256="e" * 64,
            content="<html><body>ok</body></html>",
            screenshot=PNG,
        )
        capture = postgres_db.create_capture("https://ok.test/scrap")
        result = capture_and_store(
            "https://ok.test/scrap",
            database=postgres_db,
            gateway=_Gateway(observation),
            capture=capture,
            evidence_store=_RecordingStore(),
        )
        content_id = result.content_id
        assert content_id is not None

        app = create_app()
        app.config.update(
            TESTING=True,
            DB_PROVIDER=lambda: postgres_db,
            EVIDENCE_PROVIDER=lambda: _RecordingStore(),
        )
        with app.test_client() as client:
            page = client.get(f"/scraps/{content_id}").get_data(as_text=True)

        assert "storage.test" in page, "the rendered page's screenshot is not shown here"
        assert "<img" in page

    def test_the_capture_service_receives_the_success_setting(self) -> None:
        """The renderer builds CaptureConfig from its OWN environment.

        src/capture_app.py calls capture_config(settings) inside the isolated
        capture container, so the flag must be on the capture environment
        anchor. Setting it only on the app services would leave the switch
        permanently off with no error anywhere.
        """
        from pathlib import Path

        compose = Path(__file__).resolve().parents[1].joinpath("docker-compose.yml").read_text()
        capture_env = compose.split("x-capture-environment:")[1].split("x-app-service:")[0]

        assert "SCREENSHOT_ON_SUCCESS" in capture_env, (
            "the renderer cannot see the setting, so success screenshots are silently never taken"
        )
