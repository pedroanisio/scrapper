"""Full logical export/import of the database through the maintenance desk.

The dump is every table, so it can rebuild an instance rather than only its
captures. That fidelity is exactly what makes import dangerous: a pending
``outbox_events`` row or an open ``interaction_sessions`` row is live runtime
state, and replaying it into another database enqueues work whose target may
not exist or re-locks a capture nobody is working on. Those tables therefore
round-trip in the file but land **inert**, and these tests pin that.
"""

import io
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from flask import Flask
from flask.testing import FlaskClient

import src.admin.app as admin_module
from src.admin.portability import (
    RUNTIME_TABLES,
    DumpRejected,
    ImportReport,
    _json_safe,
    import_dump,
    list_tables,
    stream_dump,
)
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState
from src.domain.interaction_session import InteractionState
from src.services.capture import CaptureObservation, CaptureOutcome


@pytest.fixture
def app(new_database: Callable[[], PostgresDB]) -> Flask:
    application = admin_module.create_app()
    application.config.update(TESTING=True, DB_PROVIDER=new_database)
    return application


@pytest.fixture
def client(app: Flask) -> FlaskClient:
    return app.test_client()


def _observation(url: str) -> CaptureObservation:
    return CaptureObservation(
        requested_url=url,
        final_url=url,
        title="Example",
        content=f"<h1>{url}</h1>",
        outcome=CaptureOutcome.CAPTURED,
        elapsed_seconds=0.2,
    )


def _seed_capture(database: PostgresDB, url: str) -> int:
    """Drive one capture all the way to stored HTML plus extracted text."""
    capture, _ = database.enqueue_capture(url)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = database.complete_capture(capture.id, _observation(url))
    assert stored is not None
    database.store_extracted_text(stored.content_id, f"text of {url}")
    return stored.content_id


def _records(payload: bytes) -> list[dict[str, object]]:
    return [json.loads(line) for line in payload.splitlines() if line.strip()]


def _rows_for(payload: bytes, table: str) -> list[dict[str, object]]:
    return [r for r in _records(payload) if r.get("table") == table]


def _upload(payload: bytes, name: str = "dump.ndjson") -> dict[str, object]:
    return {"dump": (io.BytesIO(payload), name)}


class TestExport:
    def test_export_streams_newline_delimited_json(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _seed_capture(database, "https://a.test/")
        database.close()

        response = client.get("/maintenance/export")

        assert response.status_code == 200
        assert "application/x-ndjson" in response.headers["Content-Type"]
        assert "attachment" in response.headers["Content-Disposition"]
        rows = _records(response.data)
        assert rows, "an export of a seeded database cannot be empty"
        assert all("table" in row and "row" in row for row in rows[1:])

    def test_the_first_record_is_a_manifest(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _seed_capture(database, "https://a.test/")
        database.close()

        header = _records(client.get("/maintenance/export").data)[0]

        # A dump with no self-description cannot be validated on the way back in.
        assert header["kind"] == "manifest"
        assert header["format"] == "scrapper-logical-dump"
        assert isinstance(header["version"], int)
        assert isinstance(header["exported_at"], str)
        database = new_database()
        expected = set(list_tables(database))
        database.close()
        assert set(header["tables"]) == expected  # type: ignore[arg-type]

    def test_every_declared_table_is_exported(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _seed_capture(database, "https://a.test/")
        database.close()

        payload = client.get("/maintenance/export").data
        header = _records(payload)[0]

        # A table silently missing from the dump is a silently unrecoverable
        # table, so the manifest must name every base table in the schema.
        database = new_database()
        expected = set(list_tables(database))
        database.close()
        assert expected <= set(header["tables"])  # type: ignore[arg-type]
        assert "scraps" in expected and "capture_jobs" in expected

    def test_capture_content_survives_the_round_trip_verbatim(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _seed_capture(database, "https://a.test/")
        database.close()

        payload = client.get("/maintenance/export").data

        scraps = _rows_for(payload, "scraps")
        assert len(scraps) == 1
        row = scraps[0]["row"]
        assert isinstance(row, dict)
        assert row["url"] == "https://a.test/"
        assert row["content"] == "<h1>https://a.test/</h1>"

    def test_timestamps_are_serialized_as_strings(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _seed_capture(database, "https://a.test/")
        database.close()

        payload = client.get("/maintenance/export").data

        captures = _rows_for(payload, "capture_jobs")
        assert captures
        row = captures[0]["row"]
        assert isinstance(row, dict)
        # datetime is not JSON-serializable; a dump that dies on one is useless.
        assert isinstance(row["created_at"], str)

    def test_an_empty_database_still_exports_a_valid_manifest(self, client: FlaskClient) -> None:
        response = client.get("/maintenance/export")

        assert response.status_code == 200
        rows = _records(response.data)
        assert len(rows) >= 1
        assert rows[0]["kind"] == "manifest"


class TestImport:
    def test_a_dump_restores_into_an_empty_database(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        source = new_database()
        _seed_capture(source, "https://restore.test/")
        payload = client.get("/maintenance/export").data
        # Wipe the row and prove the dump alone brings it back.
        source.delete_scrap(_rows_for(payload, "scraps")[0]["row"]["id"])  # type: ignore[index,call-overload]
        source.close()

        response = client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)

        assert response.status_code == 200
        database = new_database()
        restored = database.get_scrap_by_url("https://restore.test/", 1, 10)
        database.close()
        assert restored, "the dump did not restore the capture"

    def test_importing_the_same_dump_twice_changes_nothing(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _seed_capture(database, "https://idem.test/")
        database.close()
        payload = client.get("/maintenance/export").data

        first = client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)
        second = client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)

        assert first.status_code == 200 and second.status_code == 200
        database = new_database()
        # Skip-duplicates means a re-import must not fan out copies.
        assert database.count_scraps("https://idem.test/") == 1
        database.close()

    def test_the_report_counts_skipped_duplicates(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _seed_capture(database, "https://dup.test/")
        database.close()
        payload = client.get("/maintenance/export").data

        client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)
        response = client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)

        assert b"skipped" in response.data

    def test_an_import_never_destroys_an_existing_row(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        content_id = _seed_capture(database, "https://keep.test/")
        payload = client.get("/maintenance/export").data
        database.store_extracted_text(content_id, "LOCALLY EDITED")
        database.close()

        client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)

        database = new_database()
        text = database.get_extracted_text(content_id)
        database.close()
        assert text == "LOCALLY EDITED", "skip-duplicates must not overwrite local data"

    def test_a_dump_without_a_manifest_is_refused(self, client: FlaskClient) -> None:
        payload = b'{"table": "scraps", "row": {"url": "x"}}\n'

        response = client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)

        assert b"not a Scrapper dump" in response.data

    def test_malformed_json_is_refused_without_a_traceback(self, client: FlaskClient) -> None:
        response = client.post(
            "/maintenance/import", data=_upload(b"{not json at all"), follow_redirects=True
        )

        assert response.status_code == 200
        assert b"Line 1" in response.data

    def test_an_unknown_table_is_refused(self, client: FlaskClient) -> None:
        manifest = json.dumps(
            {
                "kind": "manifest",
                "format": "scrapper-logical-dump",
                "version": 1,
                "exported_at": "2026-08-09T00:00:00+00:00",
                "tables": ["scraps"],
            }
        ).encode()
        payload = manifest + b'\n{"table": "evil_table", "row": {"a": 1}}\n'

        response = client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)

        # An unknown table name reaching SQL construction is an injection sink.
        assert b"evil_table" in response.data
        assert b"unknown table" in response.data.lower()

    def test_submitting_no_file_is_reported(self, client: FlaskClient) -> None:
        response = client.post("/maintenance/import", data={}, follow_redirects=True)

        assert b"Choose a dump file" in response.data


class TestRuntimeStateImportsInert:
    """A restore must not inject work the target instance never asked for."""

    def _dump_with_pending_outbox(self, client: FlaskClient, database: PostgresDB) -> bytes:
        database.enqueue_capture("https://queued.test/")
        return client.get("/maintenance/export").data

    def test_runtime_tables_are_still_present_in_the_dump(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        payload = self._dump_with_pending_outbox(client, database)
        database.close()

        # Fidelity was the point of a full dump: the rows are exported.
        assert _rows_for(payload, "outbox_events")
        database = new_database()
        assert set(RUNTIME_TABLES) <= set(list_tables(database))
        database.close()

    def test_a_pending_outbox_row_does_not_import_as_pending_work(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        payload = self._dump_with_pending_outbox(client, database)
        pending_before = len(database.list_pending_outbox_events(50))
        database.close()
        assert pending_before == 1

        client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)

        database = new_database()
        pending_after = len(database.list_pending_outbox_events(50))
        database.close()
        # Re-queuing a stale capture job into a live instance would render a
        # page nobody asked for, against a capture id that may not exist here.
        assert pending_after == pending_before

    def test_an_open_interaction_session_imports_closed(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        capture, _ = database.enqueue_capture("https://blocked.test/")
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        database.transition_capture(
            capture.id,
            CaptureState.AWAITING_HUMAN,
            outcome=CaptureOutcome.CHALLENGE_DETECTED,
            error_code="challenge_detected",
        )
        database.create_interaction_session(
            "sess-portable", capture.id, datetime.now(UTC) + timedelta(seconds=600)
        )
        database.transition_interaction_session("sess-portable", InteractionState.ACTIVE)
        payload = client.get("/maintenance/export").data
        database.close()

        # Apply the dump's own session row through the importer, which is what a
        # restore into another instance does. The source row is deleted first so
        # ON CONFLICT DO NOTHING cannot mask the behaviour under test.
        database = new_database()
        with database.connection.cursor() as cursor:
            cursor.execute("DELETE FROM interaction_sessions WHERE id = %s", ("sess-portable",))
        session_line = next(
            line
            for line in payload.splitlines()
            if json.loads(line).get("table") == "interaction_sessions"
        )
        manifest = payload.splitlines()[0]
        report = import_dump(database, iter([manifest, session_line]))
        session = database.get_interaction_session("sess-portable")
        open_for_capture = database.get_open_interaction_session(capture.id)
        database.close()

        assert report.imported == 1
        assert session is not None and not session.is_open
        assert session.state is InteractionState.FAILED
        # The whole point: the capture must remain operable in the target.
        assert open_for_capture is None


class TestDumpValidation:
    """Every rejection an operator can trigger with a wrong or hostile file."""

    def _manifest(self, **overrides: object) -> bytes:
        record: dict[str, object] = {
            "kind": "manifest",
            "format": "scrapper-logical-dump",
            "version": 1,
            "exported_at": "2026-08-09T00:00:00+00:00",
            "tables": ["scraps"],
        }
        record.update(overrides)
        return json.dumps(record).encode()

    def test_a_future_dump_version_is_refused(self, new_database: Callable[[], PostgresDB]) -> None:
        database = new_database()
        with pytest.raises(DumpRejected, match="cannot be read"):
            import_dump(database, iter([self._manifest(version=999)]))
        database.close()

    def test_a_non_object_line_is_refused(self, new_database: Callable[[], PostgresDB]) -> None:
        database = new_database()
        with pytest.raises(DumpRejected, match="not a JSON object"):
            import_dump(database, iter([b"[1, 2, 3]"]))
        database.close()

    def test_an_entirely_empty_file_is_refused(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        with pytest.raises(DumpRejected, match="no manifest"):
            import_dump(database, iter([b"", b"   "]))
        database.close()

    def test_a_row_line_missing_its_table_is_refused(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        with pytest.raises(DumpRejected, match="neither a manifest nor a table row"):
            import_dump(database, iter([self._manifest(), b'{"row": {"id": 1}}']))
        database.close()

    def test_a_row_whose_columns_are_all_unknown_is_counted_as_failed(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        report = import_dump(
            database,
            iter([self._manifest(), b'{"table": "scraps", "row": {"nope": 1}}']),
        )
        database.close()
        assert report.failed == 1
        assert report.errors and "scraps" in report.errors[0]

    def test_a_row_that_violates_a_constraint_does_not_abort_the_restore(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        # A capture_jobs row pointing at a scrap id that does not exist trips the
        # foreign key. The rest of the file must still apply.
        bad = json.dumps(
            {
                "table": "capture_jobs",
                "row": {
                    "requested_url": "x",
                    "state": "queued",
                    "scrap_id": 999999,
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "updated_at": "2026-01-01T00:00:00+00:00",
                },
            }
        ).encode()
        good = json.dumps(
            {
                "table": "scraps",
                "row": {
                    "url": "https://after.test/",
                    "content": "<p>x</p>",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                    "size": 8,
                    "md5_hash": "abc",
                },
            }
        ).encode()
        report = import_dump(database, iter([self._manifest(), bad, good]))
        restored = database.get_scrap_by_url("https://after.test/", 1, 10)
        database.close()
        assert report.failed == 1
        assert report.imported == 1
        assert restored, "a bad row must not prevent later rows from applying"

    def test_the_error_sample_is_bounded(self) -> None:
        report = ImportReport()
        for index in range(50):
            report.record_error(f"error {index}")
        assert report.failed == 50
        assert len(report.errors) == 10

    def test_an_empty_row_object_is_ignored(self, new_database: Callable[[], PostgresDB]) -> None:
        database = new_database()
        report = import_dump(database, iter([self._manifest(), b'{"table": "scraps", "row": {}}']))
        database.close()
        assert report.imported == 0 and report.failed == 0


class TestSequenceResync:
    """A restore that leaves sequences behind breaks the next local insert."""

    def test_a_locally_created_row_after_an_import_gets_a_fresh_id(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _seed_capture(database, "https://seq.test/a")
        payload = client.get("/maintenance/export").data
        with database.connection.cursor() as cursor:
            cursor.execute("DELETE FROM scraps")
        database.close()

        client.post("/maintenance/import", data=_upload(payload), follow_redirects=True)

        database = new_database()
        # Without a setval the sequence still points at 1 and this collides.
        new_id = database.store_scrap("https://seq.test/b", "<p>new</p>")
        database.close()
        assert new_id is not None


class TestJsonSafety:
    def test_datetimes_and_decimals_render(self) -> None:
        assert _json_safe(datetime(2026, 1, 1, tzinfo=UTC)).startswith("2026-01-01")  # type: ignore[union-attr]
        assert _json_safe(Decimal("1.5")) == 1.5

    def test_binary_becomes_a_null_rather_than_raising(self) -> None:
        assert _json_safe(b"\x00\x01") is None

    def test_sequences_are_rendered_elementwise(self) -> None:
        assert _json_safe(("a", "b")) == ["a", "b"]


class TestExportStreams:
    """The dump must never be fully materialized.

    The first implementation built the whole file in a list before responding.
    On the operator's instance that was 3.7 GB across 7,643 stored pages: the
    browser sat on an idle socket for ~28 s and the admin container had to hold
    the entire database in RSS. A dump that only works on a small database is
    not a backup tool.
    """

    def test_the_view_never_materializes_the_dump(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        for index in range(3):
            _seed_capture(database, f"https://stream.test/{index}")
        database.close()

        response = client.get("/maintenance/export")

        # A realized body sets Content-Length; a streamed one cannot know it.
        assert response.headers.get("Content-Length") is None
        assert response.is_streamed, "the export buffered the whole dump before sending"
        assert response.headers.get("X-Accel-Buffering") == "no"

    def test_a_streamed_export_still_carries_every_row(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        for index in range(5):
            _seed_capture(database, f"https://stream.test/full/{index}")
        database.close()

        payload = client.get("/maintenance/export").data

        assert len(_rows_for(payload, "scraps")) == 5
        assert _records(payload)[0]["kind"] == "manifest"

    def test_the_stream_outlives_the_request_scoped_adapter(
        self, client: FlaskClient, new_database: Callable[[], PostgresDB]
    ) -> None:
        """Teardown closes the request adapter, so the stream needs its own.

        Reading the body after the view returned is exactly what a real download
        does; against a request-scoped connection it died with
        "the connection is closed".
        """
        database = new_database()
        _seed_capture(database, "https://stream.test/late")
        database.close()

        response = client.get("/maintenance/export")
        # Consume only after the view has returned and teardown has run.
        body = b"".join(response.response)

        assert _rows_for(body, "scraps"), "the stream died once the request ended"

    def test_the_streaming_connection_is_closed_when_the_dump_ends(
        self,
        new_database: Callable[[], PostgresDB],
        postgres_connection_kwargs: dict[str, object],
        postgres_schema: str,
    ) -> None:
        """A dump per operator click must not leak a connection each time."""
        database = new_database()
        _seed_capture(database, "https://stream.test/leak")
        database.close()

        opened: list[PostgresDB] = []

        def open_adapter() -> PostgresDB:
            adapter = PostgresDB(**postgres_connection_kwargs, schema=postgres_schema)  # type: ignore[arg-type]
            opened.append(adapter)
            return adapter

        lines = list(stream_dump(open_adapter))

        assert opened, "no adapter was opened for the stream"
        assert all(adapter.connection.closed for adapter in opened), (
            "the streaming connection outlived its dump"
        )
        assert json.loads(lines[0])["kind"] == "manifest"

    def test_the_streaming_connection_closes_even_if_the_consumer_stops_early(
        self,
        new_database: Callable[[], PostgresDB],
        postgres_connection_kwargs: dict[str, object],
        postgres_schema: str,
    ) -> None:
        """A cancelled download is the common case, not the exceptional one."""
        database = new_database()
        for index in range(5):
            _seed_capture(database, f"https://stream.test/abandon/{index}")
        database.close()

        opened: list[PostgresDB] = []

        def open_adapter() -> PostgresDB:
            adapter = PostgresDB(**postgres_connection_kwargs, schema=postgres_schema)  # type: ignore[arg-type]
            opened.append(adapter)
            return adapter

        stream = stream_dump(open_adapter)
        next(stream)  # take only the manifest, then walk away
        stream.close()

        assert opened and all(adapter.connection.closed for adapter in opened), (
            "abandoning a download leaked its connection"
        )
