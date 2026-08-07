"""Contract tests for the schedule repositories and refetch capture linking.

The behavioral suite runs against real SQLite always, and against real
Postgres when PG_CONTRACT_DSN is set. Both adapters must agree: shared
HTML bodies, independent capture rows, and append-only run history.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from src.db.postgres_db import PostgresDB
from src.db.schedule_repositories import (
    DuplicateSchedule,
    LostScheduleClaim,
    PostgresScheduleRepository,
    SqliteScheduleRepository,
    attach_capture_content_postgres,
    build_schedule_repository,
    ensure_schedule_schema,
    find_content_by_hash_postgres,
)
from src.db.sqlite_db import SQLiteDB
from src.domain.schedule import RefetchSchedule, ScheduleRun, ScheduleRunOutcome
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.scheduler import RefetchScheduler

URL = "https://www.estadao.com.br"


def at(spec: str) -> datetime:
    return datetime.fromisoformat(spec).replace(tzinfo=UTC)


def observation(
    sha: str,
    content: str = "<html>a</html>",
    *,
    unresolved_resources: tuple[str, ...] = (),
) -> CaptureObservation:
    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=URL,
        final_url=URL,
        title="Estadao",
        elapsed_seconds=1.25,
        content_sha256=sha,
        content=content,
        unresolved_resources=unresolved_resources,
    )


class ScheduleRepositoryContract:
    """Behavioral contract both schedule adapters satisfy identically."""

    @pytest.fixture
    def repo(self) -> object:  # pragma: no cover - overridden by bindings
        raise NotImplementedError

    @pytest.fixture
    def db(self) -> object:  # pragma: no cover - overridden by bindings
        raise NotImplementedError

    # -- schedule CRUD ------------------------------------------------------

    def test_add_assigns_an_id_and_round_trips(self, repo) -> None:  # type: ignore[no-untyped-def]
        schedule = RefetchSchedule.create(
            url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00")
        )
        saved = repo.add(schedule)

        assert saved.id is not None
        fetched = repo.get(saved.id)
        assert fetched is not None
        assert fetched.url == URL
        assert str(fetched.cron) == "0 */2 * * *"
        assert fetched.enabled is True
        assert fetched.next_run_at == at("2026-08-06T10:00:00")
        assert fetched.last_run_at is None

    def test_get_missing_schedule_returns_none(self, repo) -> None:  # type: ignore[no-untyped-def]
        assert repo.get(9999) is None

    def test_rejects_duplicate_url_and_cron_pair(self, repo) -> None:  # type: ignore[no-untyped-def]
        schedule = RefetchSchedule.create(
            url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00")
        )
        repo.add(schedule)
        with pytest.raises(ValueError, match="already scheduled"):
            repo.add(schedule)

    def test_same_url_may_hold_two_distinct_cadences(self, repo) -> None:  # type: ignore[no-untyped-def]
        now = at("2026-08-06T09:15:00")
        repo.add(RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=now))
        repo.add(RefetchSchedule.create(url=URL, cron="*/15 * * * *", now=now))
        assert len(repo.list_all()) == 2

    def test_list_all_returns_every_schedule(self, repo) -> None:  # type: ignore[no-untyped-def]
        now = at("2026-08-06T09:15:00")
        repo.add(RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=now))
        repo.add(RefetchSchedule.create(url="https://example.com", cron="0 3 * * *", now=now))
        assert {s.url for s in repo.list_all()} == {URL, "https://example.com"}

    def test_save_persists_advanced_cadence(self, repo) -> None:  # type: ignore[no-untyped-def]
        saved = repo.add(
            RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
        )
        repo.save(saved.mark_run(at("2026-08-06T10:00:00")))

        reloaded = repo.get(saved.id)
        assert reloaded.last_run_at == at("2026-08-06T10:00:00")
        assert reloaded.next_run_at == at("2026-08-06T12:00:00")

    def test_save_persists_disabled_state(self, repo) -> None:  # type: ignore[no-untyped-def]
        saved = repo.add(
            RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
        )
        repo.save(saved.disable())

        reloaded = repo.get(saved.id)
        assert reloaded.enabled is False
        assert reloaded.next_run_at is None

    def test_delete_removes_the_schedule(self, repo) -> None:  # type: ignore[no-untyped-def]
        saved = repo.add(
            RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
        )
        assert repo.delete(saved.id) is True
        assert repo.get(saved.id) is None
        assert repo.delete(saved.id) is False

    # -- due selection ------------------------------------------------------

    def test_list_due_selects_only_armed_and_arrived_schedules(self, repo) -> None:  # type: ignore[no-untyped-def]
        now = at("2026-08-06T09:15:00")
        due = repo.add(RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=now))
        later = repo.add(
            RefetchSchedule.create(url="https://example.com", cron="0 3 * * *", now=now)
        )
        paused = repo.add(
            RefetchSchedule.create(url="https://paused.com", cron="0 */2 * * *", now=now)
        )
        repo.save(paused.disable())

        selected = repo.list_due(at("2026-08-06T10:00:00"), limit=10)

        assert [s.id for s in selected] == [due.id]
        assert later.id not in {s.id for s in selected}

    def test_list_due_honors_the_limit(self, repo) -> None:  # type: ignore[no-untyped-def]
        now = at("2026-08-06T09:15:00")
        for i in range(3):
            repo.add(
                RefetchSchedule.create(url=f"https://example.com/{i}", cron="0 */2 * * *", now=now)
            )
        assert len(repo.list_due(at("2026-08-06T10:00:00"), limit=2)) == 2

    def test_disabled_schedule_is_never_due(self, repo) -> None:  # type: ignore[no-untyped-def]
        saved = repo.add(
            RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
        )
        repo.save(saved.disable())
        assert repo.list_due(at("2026-08-09T10:00:00"), limit=10) == []

    def test_claim_due_and_complete_claim_advance_one_schedule(self, repo) -> None:  # type: ignore[no-untyped-def]
        saved = repo.add(
            RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
        )

        claimed = repo.claim_due(at("2026-08-06T10:00:00"), limit=1)
        completed = repo.complete_claim(claimed[0].mark_run(at("2026-08-06T10:00:00")))

        assert [schedule.id for schedule in claimed] == [saved.id]
        assert completed.last_run_at == at("2026-08-06T10:00:00")
        assert completed.next_run_at == at("2026-08-06T12:00:00")

    # -- run history --------------------------------------------------------

    def test_record_run_is_append_only(self, repo) -> None:  # type: ignore[no-untyped-def]
        saved = repo.add(
            RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
        )
        repo.record_run(
            ScheduleRun.captured(
                schedule_id=saved.id,
                capture_id=1,
                content_id=1,
                started_at=at("2026-08-06T10:00:00"),
            )
        )
        repo.record_run(
            ScheduleRun.failed(
                schedule_id=saved.id,
                capture_id=2,
                started_at=at("2026-08-06T12:00:00"),
                error_code="navigation_failed",
                message="timeout",
            )
        )

        runs = repo.list_runs(saved.id, limit=10)
        assert len(runs) == 2
        # Newest first.
        assert runs[0].outcome is ScheduleRunOutcome.FAILED
        assert runs[0].error_code == "navigation_failed"
        assert runs[1].outcome is ScheduleRunOutcome.CAPTURED

    def test_records_unchanged_flag(self, repo) -> None:  # type: ignore[no-untyped-def]
        saved = repo.add(
            RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
        )
        repo.record_run(
            ScheduleRun.captured(
                schedule_id=saved.id,
                capture_id=3,
                content_id=9,
                started_at=at("2026-08-06T10:00:00"),
                unchanged=True,
            )
        )
        assert repo.list_runs(saved.id, limit=10)[0].unchanged is True

    def test_deleting_a_schedule_cascades_its_runs(self, repo) -> None:  # type: ignore[no-untyped-def]
        saved = repo.add(
            RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
        )
        repo.record_run(
            ScheduleRun.failed(
                schedule_id=saved.id,
                capture_id=None,
                started_at=at("2026-08-06T10:00:00"),
                error_code="boom",
            )
        )
        repo.delete(saved.id)
        assert repo.list_runs(saved.id, limit=10) == []


# ---------------------------------------------------------------------------
# SQLite binding — plus the capture-linking tests that need a real adapter
# ---------------------------------------------------------------------------


@pytest.fixture
def sqlite_database(tmp_path: Path) -> Iterator[SQLiteDB]:
    database = SQLiteDB(tmp_path / "schedules.db")
    ensure_schedule_schema(database)
    yield database
    database.close()


class TestSqliteScheduleRepository(ScheduleRepositoryContract):
    """Runs the shared contract against SQLite."""

    @pytest.fixture
    def db(self, sqlite_database: SQLiteDB) -> SQLiteDB:
        return sqlite_database

    @pytest.fixture
    def repo(self, sqlite_database: SQLiteDB) -> SqliteScheduleRepository:
        return SqliteScheduleRepository(sqlite_database.connection)

    def test_schema_changes_are_recorded_as_ordered_migrations(
        self, sqlite_database: SQLiteDB
    ) -> None:
        rows = sqlite_database.connection.execute(
            "SELECT version, name FROM schema_version "
            "WHERE component = 'scheduler' ORDER BY version"
        ).fetchall()

        assert rows == [
            (1, "bootstrap"),
            (2, "shared capture content"),
            (3, "expiring schedule claims"),
        ]

    def test_recreated_tables_match_latest_schema_when_history_remains(
        self, sqlite_database: SQLiteDB
    ) -> None:
        """Bootstrap DDL must stay current when migration history survives a restore."""
        connection = sqlite_database.connection
        with connection:
            connection.execute("DROP TABLE schedule_runs")
            connection.execute("DROP TABLE refetch_schedules")

        SqliteScheduleRepository(connection).create_schema()

        columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(refetch_schedules)")
        }
        assert {"claim_token", "claimed_until"} <= columns


class TestSqliteRefetchLinking:
    """Content-addressed reuse: many captures, one HTML body."""

    def test_find_content_by_hash_locates_a_stored_body(self, sqlite_database: SQLiteDB) -> None:
        content_id = sqlite_database.store_scrap(URL, "<html>a</html>")
        digest = sqlite_database.generate_content_hash("<html>a</html>")

        assert sqlite_database.find_content_by_hash(URL, digest) == content_id

    def test_find_content_by_hash_is_scoped_to_the_url(self, sqlite_database: SQLiteDB) -> None:
        sqlite_database.store_scrap(URL, "<html>a</html>")
        digest = sqlite_database.generate_content_hash("<html>a</html>")

        assert sqlite_database.find_content_by_hash("https://other.com", digest) is None

    def test_missing_hash_returns_none(self, sqlite_database: SQLiteDB) -> None:
        assert sqlite_database.find_content_by_hash(URL, "deadbeef") is None

    def test_two_captures_share_one_body(self, sqlite_database: SQLiteDB) -> None:
        # This is the constraint change that makes "one record per fetch" work:
        # capture_jobs.scrap_id must no longer be UNIQUE.
        content_id = sqlite_database.store_scrap(URL, "<html>a</html>")
        assert content_id is not None
        obs = observation(sqlite_database.generate_content_hash("<html>a</html>"))

        first = sqlite_database.create_capture(URL)
        sqlite_database.transition_capture(first.id, "navigating")
        linked_first = sqlite_database.attach_capture_content(first.id, content_id, obs)

        second = sqlite_database.create_capture(URL)
        sqlite_database.transition_capture(second.id, "navigating")
        linked_second = sqlite_database.attach_capture_content(second.id, content_id, obs)

        assert linked_first.id != linked_second.id
        assert linked_first.scrap_id == linked_second.scrap_id == content_id
        assert linked_first.state == "captured"
        assert linked_second.state == "captured"

    def test_attach_records_a_state_transition(self, sqlite_database: SQLiteDB) -> None:
        content_id = sqlite_database.store_scrap(URL, "<html>a</html>")
        assert content_id is not None
        obs = observation(sqlite_database.generate_content_hash("<html>a</html>"))

        capture = sqlite_database.create_capture(URL)
        sqlite_database.transition_capture(capture.id, "navigating")
        sqlite_database.attach_capture_content(capture.id, content_id, obs)

        states = [t.to_state for t in sqlite_database.get_capture_transitions(capture.id)]
        assert states == ["queued", "navigating", "captured"]

    def test_attach_persists_unresolved_resource_evidence(self, sqlite_database: SQLiteDB) -> None:
        content_id = sqlite_database.store_scrap(URL, "<html>a</html>")
        assert content_id is not None
        capture = sqlite_database.create_capture(URL)
        sqlite_database.transition_capture(capture.id, "navigating")

        linked = sqlite_database.attach_capture_content(
            capture.id,
            content_id,
            observation(
                "sha-a",
                unresolved_resources=("https://dead.example/tracker.js",),
            ),
        )

        assert linked.unresolved_resources == ("https://dead.example/tracker.js",)

    def test_attach_rejects_an_unknown_capture(self, sqlite_database: SQLiteDB) -> None:
        content_id = sqlite_database.store_scrap(URL, "<html>a</html>")
        assert content_id is not None
        with pytest.raises(KeyError):
            sqlite_database.attach_capture_content(4242, content_id, observation("sha-a"))


# ---------------------------------------------------------------------------
# Postgres binding — real server only
# ---------------------------------------------------------------------------

PG_DSN = os.environ.get("PG_CONTRACT_DSN")


@pytest.mark.skipif(not PG_DSN, reason="PG_CONTRACT_DSN not set")
class TestPostgresScheduleRepository(ScheduleRepositoryContract):
    """Runs the shared contract against a real Postgres server."""

    @pytest.fixture
    def db(self) -> Iterator[object]:
        import psycopg

        connection = psycopg.connect(PG_DSN, autocommit=True)
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS schedule_runs, refetch_schedules CASCADE")
        yield connection
        connection.close()

    @pytest.fixture
    def repo(self, db) -> PostgresScheduleRepository:  # type: ignore[no-untyped-def]
        repository = PostgresScheduleRepository(db)
        repository.create_schema()
        return repository


@pytest.mark.skipif(not PG_DSN, reason="PG_CONTRACT_DSN not set")
def test_postgres_two_concurrent_sweeps_create_one_capture_record() -> None:
    """A due row leased by one worker is skipped by the other worker."""
    import psycopg

    url = f"https://schedule-{uuid4().hex}.example"
    connections = [psycopg.connect(PG_DSN, autocommit=True) for _ in range(2)]
    databases = [PostgresDB(connection=connection) for connection in connections]
    for database in databases:
        ensure_schedule_schema(database)
    repositories = [
        PostgresScheduleRepository(connection, worker_token=f"worker-{index}")
        for index, connection in enumerate(connections)
    ]
    repositories[0].add(
        RefetchSchedule.create(url=url, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
    )

    class FailingGateway:
        def capture(self, requested_url: str, **_kwargs: object) -> CaptureObservation:
            return CaptureObservation(
                outcome=CaptureOutcome.NAVIGATION_FAILED,
                requested_url=requested_url,
                error_code="navigation_failed",
            )

    schedulers = [
        RefetchScheduler(repository, database=database, gateway=FailingGateway())
        for repository, database in zip(repositories, databases, strict=True)
    ]
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            fired = list(
                executor.map(
                    lambda scheduler: scheduler.run_due(now=at("2026-08-06T10:00:00")),
                    schedulers,
                )
            )
        with connections[0].cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM capture_jobs WHERE requested_url = %s", (url,))
            row = cursor.fetchone()
        assert sum(fired) == 1
        assert row is not None and int(row[0]) == 1
    finally:
        with connections[0].cursor() as cursor:
            cursor.execute("DELETE FROM refetch_schedules WHERE url = %s", (url,))
            cursor.execute("DELETE FROM capture_jobs WHERE requested_url = %s", (url,))
        for database in databases:
            database.close()


# ---------------------------------------------------------------------------
# Postgres plumbing (mocked connection, always runs)
#
# Mirrors tests/db/test_postgres_extractor_repository.py: prove SQL shape,
# parameter passing and error translation without needing a live server.
# ---------------------------------------------------------------------------


def make_mocks() -> tuple[MagicMock, MagicMock]:
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    return connection, cursor


def schedule_row() -> tuple[object, ...]:
    return (7, URL, "0 */2 * * *", True, at("2026-08-06T10:00:00"), None)


def run_row() -> tuple[object, ...]:
    return (3, 7, 11, 22, "captured", True, at("2026-08-06T10:00:00"), None, None)


def test_postgres_add_returns_the_stored_schedule() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.side_effect = [(7,), schedule_row()]
    repo = PostgresScheduleRepository(connection)

    stored = repo.add(
        RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
    )

    assert stored.id == 7
    assert str(stored.cron) == "0 */2 * * *"
    insert_sql = cursor.execute.call_args_list[0].args[0]
    assert "INSERT INTO refetch_schedules" in insert_sql
    assert "RETURNING id" in insert_sql


def test_postgres_add_translates_a_unique_violation() -> None:
    import psycopg

    connection, cursor = make_mocks()
    cursor.execute.side_effect = psycopg.errors.UniqueViolation("dup")
    repo = PostgresScheduleRepository(connection)

    with pytest.raises(DuplicateSchedule, match="already scheduled"):
        repo.add(RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00")))


def test_postgres_get_returns_none_when_absent() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = None
    assert PostgresScheduleRepository(connection).get(7) is None


def test_postgres_list_due_filters_on_enabled_and_next_run() -> None:
    connection, cursor = make_mocks()
    cursor.fetchall.return_value = [schedule_row()]
    repo = PostgresScheduleRepository(connection)

    due = repo.list_due(at("2026-08-06T10:00:00"), limit=5)

    assert [s.id for s in due] == [7]
    sql = cursor.execute.call_args.args[0]
    assert "enabled = TRUE" in sql
    assert "next_run_at <= %s" in sql
    assert cursor.execute.call_args.args[1][1] == 5


def test_postgres_claim_due_uses_skip_locked_and_an_expiring_worker_token() -> None:
    connection, cursor = make_mocks()
    cursor.fetchall.return_value = [schedule_row()]
    repo = PostgresScheduleRepository(
        connection,
        worker_token="worker-a",
        claim_lease_seconds=900,
    )

    claimed = repo.claim_due(at("2026-08-06T10:00:00"), limit=1)

    assert [schedule.id for schedule in claimed] == [7]
    sql, parameters = cursor.execute.call_args.args
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "RETURNING schedule.id, schedule.url" in sql
    assert "claimed_until" in sql
    assert "claim_token" in sql
    assert parameters[2] == 1
    assert "worker-a" in parameters


def test_postgres_complete_claim_is_owned_and_clears_the_lease() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.side_effect = [(7,), schedule_row()]
    repo = PostgresScheduleRepository(connection, worker_token="worker-a")
    schedule = RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
    schedule = RefetchSchedule(**{**schedule.__dict__, "id": 7})

    completed = repo.complete_claim(schedule.mark_run(at("2026-08-06T10:00:00")))

    assert completed.id == 7
    sql, parameters = cursor.execute.call_args_list[0].args
    assert "claim_token = NULL" in sql
    assert "claimed_until = NULL" in sql
    assert parameters[-1] == "worker-a"


def test_postgres_complete_claim_rejects_a_reclaimed_schedule() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = None
    repo = PostgresScheduleRepository(connection, worker_token="worker-a")
    schedule = RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
    schedule = RefetchSchedule(**{**schedule.__dict__, "id": 7})

    with pytest.raises(LostScheduleClaim, match="no longer claimed"):
        repo.complete_claim(schedule)


def test_postgres_save_requires_an_id() -> None:
    connection, _ = make_mocks()
    schedule = RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
    with pytest.raises(ValueError, match="no id"):
        PostgresScheduleRepository(connection).save(schedule)


def test_postgres_delete_reports_whether_a_row_was_removed() -> None:
    connection, cursor = make_mocks()
    cursor.rowcount = 1
    assert PostgresScheduleRepository(connection).delete(7) is True
    cursor.rowcount = 0
    assert PostgresScheduleRepository(connection).delete(7) is False


def test_postgres_record_run_persists_the_unchanged_flag() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = (3,)
    repo = PostgresScheduleRepository(connection)

    stored = repo.record_run(
        ScheduleRun.captured(
            schedule_id=7,
            capture_id=11,
            content_id=22,
            started_at=at("2026-08-06T10:00:00"),
            unchanged=True,
        )
    )

    assert stored.id == 3
    assert cursor.execute.call_args.args[1][4] is True


def test_postgres_list_runs_maps_rows_newest_first() -> None:
    connection, cursor = make_mocks()
    cursor.fetchall.return_value = [run_row()]
    repo = PostgresScheduleRepository(connection)

    runs = repo.list_runs(7, limit=10)

    assert runs[0].unchanged is True
    assert runs[0].outcome is ScheduleRunOutcome.CAPTURED
    assert "ORDER BY started_at DESC" in cursor.execute.call_args.args[0]


def test_postgres_create_schema_drops_the_legacy_unique_constraint() -> None:
    connection, cursor = make_mocks()
    PostgresScheduleRepository(connection).create_schema()

    statements = " ".join(call.args[0] for call in cursor.execute.call_args_list)
    assert "CREATE TABLE IF NOT EXISTS refetch_schedules" in statements
    assert "CREATE TABLE IF NOT EXISTS schedule_runs" in statements
    assert "DROP CONSTRAINT IF EXISTS capture_jobs_scrap_id_key" in statements


def test_postgres_create_schema_tolerates_a_missing_capture_table() -> None:
    import psycopg

    connection, cursor = make_mocks()

    def fail_on_alter(sql: str, *args: object) -> None:
        if "ALTER TABLE capture_jobs" in sql:
            raise psycopg.errors.UndefinedTable("no capture_jobs yet")

    cursor.execute.side_effect = fail_on_alter
    # Must not raise: capture_jobs is owned by PostgresDB and may not exist yet.
    PostgresScheduleRepository(connection).create_schema()


def test_postgres_find_content_by_hash_scopes_on_url_and_digest() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = (42,)

    assert find_content_by_hash_postgres(connection, URL, "sha-a") == 42
    assert cursor.execute.call_args.args[1] == (URL, "sha-a")

    cursor.fetchone.return_value = None
    assert find_content_by_hash_postgres(connection, URL, "sha-b") is None


def test_postgres_attach_capture_content_links_and_logs_the_transition() -> None:
    from src.domain.capture_job import CaptureRecord, CaptureState

    connection, cursor = make_mocks()
    navigating = CaptureRecord(
        id=5,
        requested_url=URL,
        final_url=None,
        state=CaptureState.NAVIGATING,
        outcome=None,
        title="",
        elapsed_seconds=0.0,
        content_sha256=None,
        error_code=None,
        message=None,
        scrap_id=None,
        created_at=at("2026-08-06T10:00:00"),
        updated_at=at("2026-08-06T10:00:00"),
    )

    attach_capture_content_postgres(
        connection, 5, 42, observation("sha-a"), load=lambda _id: navigating
    )

    statements = " ".join(call.args[0] for call in cursor.execute.call_args_list)
    assert "UPDATE capture_jobs" in statements
    assert "INSERT INTO capture_transitions" in statements


def test_postgres_attach_capture_content_rejects_an_unknown_capture() -> None:
    connection, _ = make_mocks()
    with pytest.raises(KeyError):
        attach_capture_content_postgres(
            connection, 5, 42, observation("sha-a"), load=lambda _id: None
        )


def test_build_schedule_repository_selects_the_postgres_adapter() -> None:
    adapter = MagicMock()
    adapter.connection = MagicMock()  # not a sqlite3.Connection
    assert isinstance(build_schedule_repository(adapter), PostgresScheduleRepository)


def test_ensure_schedule_schema_binds_postgres_operations() -> None:
    adapter = MagicMock()
    adapter.connection = MagicMock()
    ensure_schedule_schema(adapter)
    assert callable(adapter.find_content_by_hash)
    assert callable(adapter.attach_capture_content)
