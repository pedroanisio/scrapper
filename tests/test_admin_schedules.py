"""Tests for the refetch schedule admin UI."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from flask.testing import FlaskClient

from src.admin.app import create_app
from src.db.schedule_repositories import SqliteScheduleRepository, ensure_schedule_schema
from src.db.sqlite_db import SQLiteDB
from src.domain.schedule import RefetchSchedule, ScheduleRun

URL = "https://www.estadao.com.br"


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SQLiteDB]:
    from src.config import settings

    monkeypatch.setattr(settings, "database_type", "sqlite")
    monkeypatch.setattr(settings, "sqlite_path", tmp_path / "admin.db")
    db = SQLiteDB(tmp_path / "admin.db")
    ensure_schedule_schema(db)
    yield db
    db.close()


@pytest.fixture
def client(database: SQLiteDB) -> Iterator[FlaskClient]:
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    with app.test_client() as test_client:
        yield test_client


@pytest.fixture
def repo(database: SQLiteDB) -> SqliteScheduleRepository:
    return SqliteScheduleRepository(database.connection)


def seed(repo: SqliteScheduleRepository, *, url: str = URL, cron: str = "0 */2 * * *"):  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    return repo.add(RefetchSchedule.create(url=url, cron=cron, now=datetime.now(UTC)))


class TestScheduleList:
    def test_lists_schedules(self, client: FlaskClient, repo: SqliteScheduleRepository) -> None:
        seed(repo)
        response = client.get("/schedules")

        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "estadao.com.br" in body
        assert "0 */2 * * *" in body

    def test_shows_an_empty_state(self, client: FlaskClient) -> None:
        response = client.get("/schedules")
        assert response.status_code == 200
        assert "No refetch schedules" in response.get_data(as_text=True)

    def test_nav_exposes_the_schedules_link(self, client: FlaskClient) -> None:
        # Discoverability: the feature must be reachable without typing a URL.
        body = client.get("/").get_data(as_text=True)
        assert 'href="/schedules"' in body


class TestScheduleCreate:
    def test_renders_the_create_form(self, client: FlaskClient) -> None:
        response = client.get("/schedules/new")
        assert response.status_code == 200
        assert "cron" in response.get_data(as_text=True).lower()

    def test_creates_a_two_hourly_schedule(
        self, client: FlaskClient, repo: SqliteScheduleRepository
    ) -> None:
        response = client.post(
            "/schedules/new",
            data={"url": URL, "cron": "0 */2 * * *"},
            follow_redirects=True,
        )

        assert response.status_code == 200
        stored = repo.list_all()
        assert len(stored) == 1
        assert stored[0].url == URL
        assert str(stored[0].cron) == "0 */2 * * *"
        assert stored[0].next_run_at is not None

    def test_rejects_a_malformed_cron_without_persisting(
        self, client: FlaskClient, repo: SqliteScheduleRepository
    ) -> None:
        response = client.post("/schedules/new", data={"url": URL, "cron": "not a cron"})

        assert response.status_code == 200
        assert "cron" in response.get_data(as_text=True).lower()
        assert repo.list_all() == []

    def test_rejects_a_non_http_url_without_persisting(
        self, client: FlaskClient, repo: SqliteScheduleRepository
    ) -> None:
        response = client.post(
            "/schedules/new", data={"url": "ftp://example.com", "cron": "0 */2 * * *"}
        )

        assert response.status_code == 200
        assert repo.list_all() == []

    def test_reports_a_duplicate_cadence(
        self, client: FlaskClient, repo: SqliteScheduleRepository
    ) -> None:
        seed(repo)
        response = client.post(
            "/schedules/new", data={"url": URL, "cron": "0 */2 * * *"}, follow_redirects=True
        )

        assert response.status_code == 200
        assert "already scheduled" in response.get_data(as_text=True).lower()
        assert len(repo.list_all()) == 1


class TestScheduleEdit:
    def test_renders_the_edit_form_with_current_values(
        self, client: FlaskClient, repo: SqliteScheduleRepository
    ) -> None:
        schedule = seed(repo)
        response = client.get(f"/schedules/{schedule.id}/edit")

        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "0 */2 * * *" in body
        assert URL in body

    def test_retargets_the_cadence(
        self, client: FlaskClient, repo: SqliteScheduleRepository
    ) -> None:
        schedule = seed(repo)
        response = client.post(
            f"/schedules/{schedule.id}/edit",
            data={"cron": "*/15 * * * *"},
            follow_redirects=True,
        )

        assert response.status_code == 200
        assert str(repo.get(schedule.id).cron) == "*/15 * * * *"

    def test_rejects_a_malformed_cron_on_edit(
        self, client: FlaskClient, repo: SqliteScheduleRepository
    ) -> None:
        schedule = seed(repo)
        response = client.post(f"/schedules/{schedule.id}/edit", data={"cron": "* * *"})

        assert response.status_code == 200
        assert str(repo.get(schedule.id).cron) == "0 */2 * * *"

    def test_editing_a_missing_schedule_is_404(self, client: FlaskClient) -> None:
        assert client.get("/schedules/4242/edit").status_code == 404


class TestSchedulePauseAndDelete:
    def test_pauses_and_resumes(self, client: FlaskClient, repo: SqliteScheduleRepository) -> None:
        schedule = seed(repo)

        client.post(f"/schedules/{schedule.id}/toggle", follow_redirects=True)
        paused = repo.get(schedule.id)
        assert paused.enabled is False
        assert paused.next_run_at is None

        client.post(f"/schedules/{schedule.id}/toggle", follow_redirects=True)
        resumed = repo.get(schedule.id)
        assert resumed.enabled is True
        assert resumed.next_run_at is not None

    def test_toggling_a_missing_schedule_is_404(self, client: FlaskClient) -> None:
        assert client.post("/schedules/4242/toggle").status_code == 404

    def test_deletes_a_schedule(self, client: FlaskClient, repo: SqliteScheduleRepository) -> None:
        schedule = seed(repo)
        response = client.post(f"/schedules/{schedule.id}/delete", follow_redirects=True)

        assert response.status_code == 200
        assert repo.get(schedule.id) is None

    def test_deleting_a_missing_schedule_is_404(self, client: FlaskClient) -> None:
        assert client.post("/schedules/4242/delete").status_code == 404


class TestScheduleRunHistory:
    def test_shows_run_history_with_the_unchanged_marker(
        self, client: FlaskClient, repo: SqliteScheduleRepository
    ) -> None:
        from datetime import UTC, datetime

        schedule = seed(repo)
        repo.record_run(
            ScheduleRun.captured(
                schedule_id=schedule.id,
                capture_id=11,
                content_id=7,
                started_at=datetime.now(UTC),
                unchanged=True,
            )
        )
        repo.record_run(
            ScheduleRun.failed(
                schedule_id=schedule.id,
                capture_id=12,
                started_at=datetime.now(UTC),
                error_code="navigation_failed",
                message="timeout",
            )
        )

        response = client.get(f"/schedules/{schedule.id}/edit")

        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "unchanged" in body.lower()
        assert "navigation_failed" in body

    def test_run_history_links_to_the_capture(
        self, client: FlaskClient, repo: SqliteScheduleRepository
    ) -> None:
        from datetime import UTC, datetime

        schedule = seed(repo)
        repo.record_run(
            ScheduleRun.captured(
                schedule_id=schedule.id,
                capture_id=11,
                content_id=7,
                started_at=datetime.now(UTC),
            )
        )

        body = client.get(f"/schedules/{schedule.id}/edit").get_data(as_text=True)
        assert "/scraps/7" in body
