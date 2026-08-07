"""SQLite and Postgres persistence for per-URL refetch schedules.

This module owns three things, deliberately kept out of the main adapters so
the scheduler ships as a self-contained subsystem:

1. The ``refetch_schedules`` and ``schedule_runs`` tables.
2. ``find_content_by_hash`` / ``attach_capture_content``, the two durable
   operations a refetch needs that a first-capture flow does not.
3. A migration dropping the ``capture_jobs.scrap_id`` UNIQUE constraint.

Why (3) is required
-------------------
``capture_jobs.scrap_id`` was declared UNIQUE when a capture and a stored body
were one-to-one. Scheduled refetching makes that many-to-one: twelve daily
captures of an unchanged homepage all reference the same ``scraps`` row. The
constraint must go, or every unchanged refetch fails on insert. Both migrations
below are idempotent and preserve existing rows.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import uuid4

from src.domain.capture_job import CaptureRecord, CaptureState, validate_transition
from src.domain.schedule import CronExpression, RefetchSchedule, ScheduleRun, ScheduleRunOutcome
from src.services.capture import CaptureObservation

from .migrations import (
    PostgresMigration,
    SqliteMigration,
    apply_postgres_migrations,
    apply_sqlite_migrations,
)

CaptureLoader = Callable[[int], CaptureRecord | None]

_SCHEDULE_COLUMNS = "id, url, cron_expression, enabled, next_run_at, last_run_at"
_QUALIFIED_SCHEDULE_COLUMNS = ", ".join(
    f"schedule.{column}" for column in _SCHEDULE_COLUMNS.split(", ")
)
_RUN_COLUMNS = (
    "id, schedule_id, capture_id, content_id, outcome, unchanged, started_at, error_code, message"
)


class DuplicateSchedule(ValueError):
    """Raised when the same URL and cadence is scheduled twice."""


class LostScheduleClaim(RuntimeError):
    """Raised when another worker has reclaimed an expired schedule lease."""


def _add_sqlite_claim_columns(connection: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(refetch_schedules)")}
    if "claim_token" not in columns:
        connection.execute("ALTER TABLE refetch_schedules ADD COLUMN claim_token TEXT")
    if "claimed_until" not in columns:
        connection.execute("ALTER TABLE refetch_schedules ADD COLUMN claimed_until TEXT")


def _add_postgres_claim_columns(cursor: Any) -> None:
    cursor.execute("ALTER TABLE refetch_schedules ADD COLUMN IF NOT EXISTS claim_token TEXT")
    cursor.execute(
        "ALTER TABLE refetch_schedules ADD COLUMN IF NOT EXISTS claimed_until TIMESTAMPTZ"
    )


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else _as_utc(moment).isoformat()


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def _parse_moment(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return _as_utc(raw)
    return _as_utc(datetime.fromisoformat(str(raw)))


def _schedule_from_row(row: tuple[Any, ...]) -> RefetchSchedule:
    return RefetchSchedule(
        id=int(row[0]),
        url=str(row[1]),
        cron=CronExpression.parse(str(row[2])),
        enabled=bool(row[3]),
        next_run_at=_parse_moment(row[4]),
        last_run_at=_parse_moment(row[5]),
    )


def _run_from_row(row: tuple[Any, ...]) -> ScheduleRun:
    started = _parse_moment(row[6])
    assert started is not None
    return ScheduleRun(
        id=int(row[0]),
        schedule_id=int(row[1]),
        capture_id=None if row[2] is None else int(row[2]),
        content_id=None if row[3] is None else int(row[3]),
        outcome=ScheduleRunOutcome(str(row[4])),
        unchanged=bool(row[5]),
        started_at=started,
        error_code=None if row[7] is None else str(row[7]),
        message=None if row[8] is None else str(row[8]),
    )


class _SupportsScheduleSchema(Protocol):  # pragma: no cover - typing contract
    def create_schema(self) -> None: ...


def build_schedule_repository(
    database: Any, *, claim_lease_seconds: float = 7200.0
) -> SqliteScheduleRepository | PostgresScheduleRepository:
    """Return the schedule repository matching the adapter's connection."""
    if isinstance(database.connection, sqlite3.Connection):
        return SqliteScheduleRepository(database.connection)
    return PostgresScheduleRepository(database.connection, claim_lease_seconds=claim_lease_seconds)


def ensure_schedule_schema(database: Any) -> None:
    """Create scheduler tables, migrate, and bind the refetch operations.

    ``find_content_by_hash`` and ``attach_capture_content`` are bound onto the
    adapter instance here rather than declared inside ``SQLiteDB`` /
    ``PostgresDB``. That keeps the scheduler a self-contained subsystem: the
    core adapters need no edit to gain refetch support, and a deployment that
    never schedules anything carries none of this behavior.
    """
    connection = database.connection
    if isinstance(connection, sqlite3.Connection):
        SqliteScheduleRepository(connection).create_schema()
        bind_refetch_operations_sqlite(database)
    else:
        PostgresScheduleRepository(connection).create_schema()
        bind_refetch_operations_postgres(database)


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------


class SqliteScheduleRepository:
    """ScheduleRepository over an existing sqlite3 connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def create_schema(self) -> None:
        """Create scheduler tables and relax the legacy capture constraint."""
        with self.connection:
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS refetch_schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT NOT NULL,
                    cron_expression TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    next_run_at TEXT,
                    last_run_at TEXT,
                    claim_token TEXT,
                    claimed_until TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(url, cron_expression)
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schedule_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    schedule_id INTEGER NOT NULL
                        REFERENCES refetch_schedules(id) ON DELETE CASCADE,
                    capture_id INTEGER,
                    content_id INTEGER,
                    outcome TEXT NOT NULL,
                    unchanged INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL,
                    error_code TEXT,
                    message TEXT
                )
                """
            )
            self.connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_refetch_schedules_due
                ON refetch_schedules(enabled, next_run_at)
                """
            )
            self.connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_schedule_runs_schedule
                ON schedule_runs(schedule_id, started_at DESC)
                """
            )
        apply_sqlite_migrations(
            self.connection,
            "scheduler",
            (
                SqliteMigration(1, "bootstrap", lambda _connection: None),
                SqliteMigration(
                    2,
                    "shared capture content",
                    lambda _connection: self._drop_scrap_id_unique(),
                    foreign_keys_off=True,
                ),
                SqliteMigration(3, "expiring schedule claims", _add_sqlite_claim_columns),
            ),
        )

    def _drop_scrap_id_unique(self) -> None:
        """Rebuild capture_jobs without UNIQUE(scrap_id); idempotent."""
        row = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='capture_jobs'"
        ).fetchone()
        if row is None or "scrap_id INTEGER UNIQUE" not in str(row[0]):
            return

        # SQLite cannot drop a column constraint in place; rebuild the table.
        self.connection.execute(
            """
                CREATE TABLE capture_jobs_rebuilt (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    requested_url TEXT NOT NULL,
                    final_url TEXT,
                    state TEXT NOT NULL,
                    outcome TEXT,
                    title TEXT NOT NULL DEFAULT '',
                    elapsed_seconds REAL NOT NULL DEFAULT 0,
                    content_sha256 TEXT,
                    error_code TEXT,
                    message TEXT,
                    scrap_id INTEGER REFERENCES scraps(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    unresolved_resources TEXT NOT NULL DEFAULT '[]',
                    http_status INTEGER,
                    etag TEXT,
                    last_modified TEXT
                )
            """
        )
        self.connection.execute(
            """
                INSERT INTO capture_jobs_rebuilt (
                    id, requested_url, final_url, state, outcome, title,
                    elapsed_seconds, content_sha256, error_code, message,
                    scrap_id, created_at, updated_at, unresolved_resources
                    , http_status, etag, last_modified
                )
                SELECT id, requested_url, final_url, state, outcome, title,
                       elapsed_seconds, content_sha256, error_code, message,
                       scrap_id, created_at, updated_at, unresolved_resources
                       , http_status, etag, last_modified
                FROM capture_jobs
            """
        )
        self.connection.execute("DROP TABLE capture_jobs")
        self.connection.execute("ALTER TABLE capture_jobs_rebuilt RENAME TO capture_jobs")
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_capture_jobs_scrap ON capture_jobs(scrap_id)"
        )

    def add(self, schedule: RefetchSchedule) -> RefetchSchedule:
        try:
            with self.connection:
                cursor = self.connection.execute(
                    """
                    INSERT INTO refetch_schedules
                        (url, cron_expression, enabled, next_run_at, last_run_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        schedule.url,
                        str(schedule.cron),
                        int(schedule.enabled),
                        _iso(schedule.next_run_at),
                        _iso(schedule.last_run_at),
                        datetime.now(UTC).isoformat(),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateSchedule(
                f"{schedule.url} is already scheduled with cadence {schedule.cron}"
            ) from exc
        assert cursor.lastrowid is not None
        stored = self.get(cursor.lastrowid)
        assert stored is not None
        return stored

    def get(self, schedule_id: int) -> RefetchSchedule | None:
        row = self.connection.execute(
            f"SELECT {_SCHEDULE_COLUMNS} FROM refetch_schedules WHERE id = ?",
            (schedule_id,),
        ).fetchone()
        return None if row is None else _schedule_from_row(row)

    def list_all(self) -> list[RefetchSchedule]:
        rows = self.connection.execute(
            f"SELECT {_SCHEDULE_COLUMNS} FROM refetch_schedules ORDER BY id"
        ).fetchall()
        return [_schedule_from_row(row) for row in rows]

    def list_due(self, now: datetime, limit: int) -> list[RefetchSchedule]:
        rows = self.connection.execute(
            f"""
            SELECT {_SCHEDULE_COLUMNS} FROM refetch_schedules
            WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ?
            ORDER BY next_run_at
            LIMIT ?
            """,
            (_iso(now), limit),
        ).fetchall()
        return [_schedule_from_row(row) for row in rows]

    def claim_due(self, now: datetime, limit: int) -> list[RefetchSchedule]:
        """Select due SQLite work; callers must run exactly one worker."""
        return self.list_due(now, limit)

    def complete_claim(self, schedule: RefetchSchedule) -> RefetchSchedule:
        """Advance a schedule after its single-worker SQLite attempt."""
        return self.save(schedule)

    def save(self, schedule: RefetchSchedule) -> RefetchSchedule:
        if schedule.id is None:
            raise ValueError("Cannot save a schedule that has no id")
        with self.connection:
            self.connection.execute(
                """
                UPDATE refetch_schedules
                SET url = ?, cron_expression = ?, enabled = ?,
                    next_run_at = ?, last_run_at = ?
                WHERE id = ?
                """,
                (
                    schedule.url,
                    str(schedule.cron),
                    int(schedule.enabled),
                    _iso(schedule.next_run_at),
                    _iso(schedule.last_run_at),
                    schedule.id,
                ),
            )
        stored = self.get(schedule.id)
        assert stored is not None
        return stored

    def delete(self, schedule_id: int) -> bool:
        with self.connection:
            cursor = self.connection.execute(
                "DELETE FROM refetch_schedules WHERE id = ?", (schedule_id,)
            )
        return cursor.rowcount > 0

    def record_run(self, run: ScheduleRun) -> ScheduleRun:
        with self.connection:
            cursor = self.connection.execute(
                """
                INSERT INTO schedule_runs
                    (schedule_id, capture_id, content_id, outcome, unchanged,
                     started_at, error_code, message)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.schedule_id,
                    run.capture_id,
                    run.content_id,
                    run.outcome.value,
                    int(run.unchanged),
                    _iso(run.started_at),
                    run.error_code,
                    run.message,
                ),
            )
        return ScheduleRun(**{**run.__dict__, "id": cursor.lastrowid})

    def list_runs(self, schedule_id: int, limit: int) -> list[ScheduleRun]:
        rows = self.connection.execute(
            f"""
            SELECT {_RUN_COLUMNS} FROM schedule_runs
            WHERE schedule_id = ?
            ORDER BY started_at DESC, id DESC
            LIMIT ?
            """,
            (schedule_id, limit),
        ).fetchall()
        return [_run_from_row(row) for row in rows]


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------


class PostgresScheduleRepository:
    """ScheduleRepository over an existing psycopg connection."""

    def __init__(
        self,
        connection: Any,
        *,
        worker_token: str | None = None,
        claim_lease_seconds: float = 7200.0,
    ) -> None:
        if claim_lease_seconds < 120:
            raise ValueError("claim_lease_seconds must be at least 120")
        self.connection = connection
        self.worker_token = worker_token or str(uuid4())
        self.claim_lease = timedelta(seconds=claim_lease_seconds)

    def create_schema(self) -> None:
        """Create scheduler tables and relax the legacy capture constraint."""
        import psycopg

        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS refetch_schedules (
                    id SERIAL PRIMARY KEY,
                    url TEXT NOT NULL,
                    cron_expression TEXT NOT NULL,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    next_run_at TIMESTAMPTZ,
                    last_run_at TIMESTAMPTZ,
                    claim_token TEXT,
                    claimed_until TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL,
                    UNIQUE(url, cron_expression)
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS schedule_runs (
                    id SERIAL PRIMARY KEY,
                    schedule_id INTEGER NOT NULL
                        REFERENCES refetch_schedules(id) ON DELETE CASCADE,
                    capture_id INTEGER,
                    content_id INTEGER,
                    outcome TEXT NOT NULL,
                    unchanged BOOLEAN NOT NULL DEFAULT FALSE,
                    started_at TIMESTAMPTZ NOT NULL,
                    error_code TEXT,
                    message TEXT
                )
                """
            )
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_refetch_schedules_due
                ON refetch_schedules(enabled, next_run_at)
                """
            )
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_schedule_runs_schedule
                ON schedule_runs(schedule_id, started_at DESC)
                """
            )

        def relax_capture_constraint(cursor: Any) -> None:
            # The default name is stable for a UNIQUE(scrap_id) declaration.
            try:
                cursor.execute(
                    "ALTER TABLE capture_jobs DROP CONSTRAINT IF EXISTS capture_jobs_scrap_id_key"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_capture_jobs_scrap ON capture_jobs(scrap_id)"
                )
            except psycopg.errors.UndefinedTable:
                # capture_jobs is created by PostgresDB; nothing to relax yet.
                pass

        apply_postgres_migrations(
            self.connection,
            "scheduler",
            (
                PostgresMigration(1, "bootstrap", lambda _cursor: None),
                PostgresMigration(2, "shared capture content", relax_capture_constraint),
                PostgresMigration(3, "expiring schedule claims", _add_postgres_claim_columns),
            ),
        )

    def add(self, schedule: RefetchSchedule) -> RefetchSchedule:
        import psycopg

        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO refetch_schedules
                        (url, cron_expression, enabled, next_run_at, last_run_at, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        schedule.url,
                        str(schedule.cron),
                        schedule.enabled,
                        schedule.next_run_at,
                        schedule.last_run_at,
                        datetime.now(UTC),
                    ),
                )
                row = cursor.fetchone()
        except psycopg.errors.UniqueViolation as exc:
            raise DuplicateSchedule(
                f"{schedule.url} is already scheduled with cadence {schedule.cron}"
            ) from exc
        assert row is not None
        stored = self.get(int(row[0]))
        assert stored is not None
        return stored

    def get(self, schedule_id: int) -> RefetchSchedule | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {_SCHEDULE_COLUMNS} FROM refetch_schedules WHERE id = %s",
                (schedule_id,),
            )
            row = cursor.fetchone()
        return None if row is None else _schedule_from_row(row)

    def list_all(self) -> list[RefetchSchedule]:
        with self.connection.cursor() as cursor:
            cursor.execute(f"SELECT {_SCHEDULE_COLUMNS} FROM refetch_schedules ORDER BY id")
            rows = cursor.fetchall()
        return [_schedule_from_row(row) for row in rows]

    def list_due(self, now: datetime, limit: int) -> list[RefetchSchedule]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT {_SCHEDULE_COLUMNS} FROM refetch_schedules
                WHERE enabled = TRUE AND next_run_at IS NOT NULL AND next_run_at <= %s
                ORDER BY next_run_at
                LIMIT %s
                """,
                (_as_utc(now), limit),
            )
            rows = cursor.fetchall()
        return [_schedule_from_row(row) for row in rows]

    def claim_due(self, now: datetime, limit: int) -> list[RefetchSchedule]:
        """Atomically lease due rows, skipping work held by other workers."""
        moment = _as_utc(now)
        lease_until = moment + self.claim_lease
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                f"""
                WITH due AS (
                    SELECT id FROM refetch_schedules
                    WHERE enabled = TRUE
                      AND next_run_at IS NOT NULL
                      AND next_run_at <= %s
                      AND (claimed_until IS NULL OR claimed_until <= %s)
                    ORDER BY next_run_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                )
                UPDATE refetch_schedules AS schedule
                SET claim_token = %s, claimed_until = %s
                FROM due
                WHERE schedule.id = due.id
                RETURNING {_QUALIFIED_SCHEDULE_COLUMNS}
                """,
                (moment, moment, limit, self.worker_token, lease_until),
            )
            rows = cursor.fetchall()
        return [_schedule_from_row(row) for row in rows]

    def complete_claim(self, schedule: RefetchSchedule) -> RefetchSchedule:
        """Advance a schedule only while this repository still owns its lease."""
        if schedule.id is None:
            raise ValueError("Cannot complete a claim for a schedule that has no id")
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE refetch_schedules
                SET url = %s, cron_expression = %s, enabled = %s,
                    next_run_at = %s, last_run_at = %s,
                    claim_token = NULL, claimed_until = NULL
                WHERE id = %s AND claim_token = %s
                RETURNING id
                """,
                (
                    schedule.url,
                    str(schedule.cron),
                    schedule.enabled,
                    schedule.next_run_at,
                    schedule.last_run_at,
                    schedule.id,
                    self.worker_token,
                ),
            )
            row = cursor.fetchone()
            if row is None:
                raise LostScheduleClaim(
                    f"Schedule {schedule.id} is no longer claimed by this worker"
                )
        stored = self.get(schedule.id)
        assert stored is not None
        return stored

    def save(self, schedule: RefetchSchedule) -> RefetchSchedule:
        if schedule.id is None:
            raise ValueError("Cannot save a schedule that has no id")
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE refetch_schedules
                SET url = %s, cron_expression = %s, enabled = %s,
                    next_run_at = %s, last_run_at = %s
                WHERE id = %s
                """,
                (
                    schedule.url,
                    str(schedule.cron),
                    schedule.enabled,
                    schedule.next_run_at,
                    schedule.last_run_at,
                    schedule.id,
                ),
            )
        stored = self.get(schedule.id)
        assert stored is not None
        return stored

    def delete(self, schedule_id: int) -> bool:
        with self.connection.cursor() as cursor:
            cursor.execute("DELETE FROM refetch_schedules WHERE id = %s", (schedule_id,))
            return bool(cursor.rowcount and cursor.rowcount > 0)

    def record_run(self, run: ScheduleRun) -> ScheduleRun:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO schedule_runs
                    (schedule_id, capture_id, content_id, outcome, unchanged,
                     started_at, error_code, message)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    run.schedule_id,
                    run.capture_id,
                    run.content_id,
                    run.outcome.value,
                    run.unchanged,
                    _as_utc(run.started_at),
                    run.error_code,
                    run.message,
                ),
            )
            row = cursor.fetchone()
        assert row is not None
        return ScheduleRun(**{**run.__dict__, "id": int(row[0])})

    def list_runs(self, schedule_id: int, limit: int) -> list[ScheduleRun]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT {_RUN_COLUMNS} FROM schedule_runs
                WHERE schedule_id = %s
                ORDER BY started_at DESC, id DESC
                LIMIT %s
                """,
                (schedule_id, limit),
            )
            rows = cursor.fetchall()
        return [_run_from_row(row) for row in rows]


# ---------------------------------------------------------------------------
# Refetch content linking (mixed into the adapters at wiring time)
# ---------------------------------------------------------------------------


def find_content_by_hash_sqlite(
    connection: sqlite3.Connection, url: str, content_sha256: str
) -> int | None:
    """Return the id of a stored body with this URL and digest, if any."""
    row = connection.execute(
        "SELECT id FROM scraps WHERE url = ? AND md5_hash = ?", (url, content_sha256)
    ).fetchone()
    return None if row is None else int(row[0])


def find_content_by_hash_postgres(connection: Any, url: str, content_sha256: str) -> int | None:
    """Return the id of a stored body with this URL and digest, if any."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT id FROM scraps WHERE url = %s AND md5_hash = %s", (url, content_sha256)
        )
        row = cursor.fetchone()
    return None if row is None else int(row[0])


def attach_capture_content_postgres(
    connection: Any,
    capture_id: int,
    content_id: int,
    observation: CaptureObservation,
    *,
    load: CaptureLoader,
) -> CaptureRecord:
    """Link a capture to an existing body and land it in CAPTURED."""
    current = load(capture_id)
    if current is None:
        raise KeyError(f"Capture {capture_id} does not exist")
    validate_transition(current.state, CaptureState.CAPTURED)
    now = datetime.now(UTC)
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE capture_jobs
            SET final_url = %s, state = %s, outcome = %s, title = %s, elapsed_seconds = %s,
                content_sha256 = %s, unresolved_resources = %s::jsonb,
                http_status = %s, etag = %s, last_modified = %s,
                error_code = NULL, message = NULL, scrap_id = %s, updated_at = %s
            WHERE id = %s
            """,
            (
                observation.final_url,
                CaptureState.CAPTURED.value,
                observation.outcome.value if observation.outcome else None,
                observation.title,
                observation.elapsed_seconds,
                observation.content_sha256,
                json.dumps(observation.unresolved_resources),
                observation.http_status,
                observation.etag,
                observation.last_modified,
                content_id,
                now,
                capture_id,
            ),
        )
        cursor.execute(
            """
            INSERT INTO capture_transitions
                (capture_id, from_state, to_state, occurred_at, error_code, message)
            VALUES (%s, %s, %s, %s, NULL, NULL)
            """,
            (capture_id, current.state.value, CaptureState.CAPTURED.value, now),
        )
    updated = load(capture_id)
    assert updated is not None
    return updated


def bind_refetch_operations_sqlite(database: Any) -> None:
    """Attach the two refetch operations to a SQLite adapter instance."""
    connection = database.connection

    def find_content_by_hash(url: str, content_sha256: str) -> int | None:
        return find_content_by_hash_sqlite(connection, url, content_sha256)

    def attach_capture_content(
        capture_id: int, content_id: int, observation: CaptureObservation
    ) -> CaptureRecord:
        return attach_capture_content_sqlite(
            connection, capture_id, content_id, observation, load=database.get_capture
        )

    database.find_content_by_hash = find_content_by_hash
    database.attach_capture_content = attach_capture_content


def bind_refetch_operations_postgres(database: Any) -> None:
    """Attach the two refetch operations to a Postgres adapter instance."""
    connection = database.connection

    def find_content_by_hash(url: str, content_sha256: str) -> int | None:
        return find_content_by_hash_postgres(connection, url, content_sha256)

    def attach_capture_content(
        capture_id: int, content_id: int, observation: CaptureObservation
    ) -> CaptureRecord:
        return attach_capture_content_postgres(
            connection, capture_id, content_id, observation, load=database.get_capture
        )

    database.find_content_by_hash = find_content_by_hash
    database.attach_capture_content = attach_capture_content


def attach_capture_content_sqlite(
    connection: sqlite3.Connection,
    capture_id: int,
    content_id: int,
    observation: CaptureObservation,
    *,
    load: CaptureLoader,
) -> CaptureRecord:
    """Link a capture to an existing body and land it in CAPTURED."""
    current = load(capture_id)
    if current is None:
        raise KeyError(f"Capture {capture_id} does not exist")
    validate_transition(current.state, CaptureState.CAPTURED)
    now = datetime.now(UTC).isoformat()
    with connection:
        connection.execute(
            """
            UPDATE capture_jobs
            SET final_url = ?, state = ?, outcome = ?, title = ?, elapsed_seconds = ?,
                content_sha256 = ?, unresolved_resources = ?, error_code = NULL,
                http_status = ?, etag = ?, last_modified = ?,
                message = NULL, scrap_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                observation.final_url,
                CaptureState.CAPTURED.value,
                observation.outcome.value if observation.outcome else None,
                observation.title,
                observation.elapsed_seconds,
                observation.content_sha256,
                json.dumps(observation.unresolved_resources),
                observation.http_status,
                observation.etag,
                observation.last_modified,
                content_id,
                now,
                capture_id,
            ),
        )
        connection.execute(
            """
            INSERT INTO capture_transitions
                (capture_id, from_state, to_state, occurred_at, error_code, message)
            VALUES (?, ?, ?, ?, NULL, NULL)
            """,
            (capture_id, current.state.value, CaptureState.CAPTURED.value, now),
        )
    updated = load(capture_id)
    assert updated is not None
    return updated
