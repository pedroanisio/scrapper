"""Contract tests for the schedule repositories and refetch capture linking.

The behavioral suite runs against real SQLite always, and against real
Postgres when PG_CONTRACT_DSN is set. Both adapters must agree: shared
HTML bodies, independent capture rows, and append-only run history.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.db.schedule_repositories import (
    PostgresScheduleRepository,
    SqliteScheduleRepository,
    ensure_schedule_schema,
)
from src.db.sqlite_db import SQLiteDB
from src.domain.schedule import RefetchSchedule, ScheduleRun, ScheduleRunOutcome
from src.services.capture import CaptureObservation, CaptureOutcome

URL = "https://www.estadao.com.br"


def at(spec: str) -> datetime:
    return datetime.fromisoformat(spec).replace(tzinfo=UTC)


def observation(sha: str, content: str = "<html>a</html>") -> CaptureObservation:
    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=URL,
        final_url=URL,
        title="Estadao",
        elapsed_seconds=1.25,
        content_sha256=sha,
        content=content,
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
        schedule = RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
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
        schedule = RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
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

    # -- run history --------------------------------------------------------

    def test_record_run_is_append_only(self, repo) -> None:  # type: ignore[no-untyped-def]
        saved = repo.add(
            RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:15:00"))
        )
        repo.record_run(
            ScheduleRun.captured(
                schedule_id=saved.id,
                capture_id=1,
                content_id=None or 1,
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


class TestSqliteRefetchLinking:
    """Content-addressed reuse: many captures, one HTML body."""

    def test_find_content_by_hash_locates_a_stored_body(
        self, sqlite_database: SQLiteDB
    ) -> None:
        content_id = sqlite_database.store_scrap(URL, "<html>a</html>")
        digest = sqlite_database.generate_content_hash("<html>a</html>")

        assert sqlite_database.find_content_by_hash(URL, digest) == content_id

    def test_find_content_by_hash_is_scoped_to_the_url(
        self, sqlite_database: SQLiteDB
    ) -> None:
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

    def test_attach_rejects_an_unknown_capture(self, sqlite_database: SQLiteDB) -> None:
        content_id = sqlite_database.store_scrap(URL, "<html>a</html>")
        assert content_id is not None
        with pytest.raises(KeyError):
            sqlite_database.attach_capture_content(
                4242, content_id, observation("sha-a")
            )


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
