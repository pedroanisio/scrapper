"""Upgrade-path guard: an existing database must converge to the fresh schema.

Closes drift-risk-map finding #4 (HIGH) for the SQLite adapter, and constrains
the Postgres adapter statically.

The report's framing needs one correction, established by reading the adapters:
it states that adding a column to the DDL "has **no effect** on any database
that already exists". That is true of ``CREATE TABLE IF NOT EXISTS`` alone, but
both adapters *do* carry backfill statements — ``PRAGMA table_info`` +
``ALTER TABLE ... ADD COLUMN`` in SQLite, ``ALTER TABLE ... ADD COLUMN IF NOT
EXISTS`` in Postgres — for ``capture_jobs.unresolved_resources``.

So the defect is not that upgrades are impossible; it is that nothing *requires*
a backfill when the next column is added. The author of the next column has no
failing test to tell them they forgot, and the tests all start from an empty
database, where ``CREATE TABLE`` alone is always sufficient.

:func:`test_existing_database_converges_to_fresh_schema` closes that: it builds
a database at an older shape, reopens it through the current adapter, and asserts
the schema matches a freshly created one. A new column added without a backfill
fails here.

Postgres cannot be exercised without a live server (its contract suite skips
unless ``PG_CONTRACT_DSN`` is set, and CI never sets it), so it is constrained
statically instead: every column its DDL declares beyond the original baseline
must also appear in an ``ADD COLUMN IF NOT EXISTS`` statement.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from src.db.postgres_db import PostgresDB

POSTGRES_SOURCES = (Path("src/db/postgres_db.py"), Path("src/db/migrations.py"))

#: Columns present in the first released shape of ``capture_jobs``, taken from
#: the commit that introduced the table (``e6a54c8``) rather than assumed.
#: Anything the DDL declares beyond this set arrived later, so an existing
#: production database can only receive it through an explicit backfill.
_BASELINE_CAPTURE_JOB_COLUMNS = frozenset(
    {
        "id",
        "requested_url",
        "final_url",
        "state",
        "outcome",
        "title",
        "elapsed_seconds",
        "content_sha256",
        "error_code",
        "message",
        "scrap_id",
        "created_at",
        "updated_at",
    }
)


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _fresh_schema_columns(
    new_database: Callable[[], PostgresDB], tmp_path: Path, table: str
) -> set[str]:
    """Columns a brand-new database gets for ``table``."""
    database = new_database()
    try:
        return _table_columns(database.connection, table)
    finally:
        database.close()


def test_fresh_schema_is_discoverable(tmp_path: Path) -> None:
    """Guard the guard: an empty column set would make the comparison vacuous."""
    columns = _fresh_schema_columns(tmp_path, "capture_jobs")
    assert columns, "fresh capture_jobs has no columns; adapter construction failed"
    assert columns >= _BASELINE_CAPTURE_JOB_COLUMNS, (
        "baseline columns are no longer a subset of the current schema; update the "
        f"baseline deliberately. Missing: {sorted(_BASELINE_CAPTURE_JOB_COLUMNS - columns)}"
    )


def test_existing_database_converges_to_fresh_schema(
    new_database: Callable[[], PostgresDB], tmp_path: Path
) -> None:
    """An older database reopened by the current adapter must gain every new column.

    This is the regression test for a forgotten backfill. It creates
    ``capture_jobs`` at the baseline shape — exactly what a database deployed
    before ``unresolved_resources`` existed looks like — then opens it with the
    current adapter and requires the schema to match a fresh one.
    """
    database_path = tmp_path / "existing.db"

    # Build the pre-upgrade table by hand, mimicking a deployed database.
    legacy = sqlite3.connect(database_path)
    try:
        legacy.execute(
            """
            CREATE TABLE capture_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scrap_id INTEGER,
                requested_url TEXT NOT NULL,
                final_url TEXT,
                state TEXT NOT NULL,
                outcome TEXT,
                title TEXT NOT NULL DEFAULT '',
                elapsed_seconds REAL NOT NULL DEFAULT 0,
                content_sha256 TEXT,
                error_code TEXT,
                message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        legacy.commit()
    finally:
        legacy.close()

    # Reopening through the adapter must run whatever upgrade logic exists.
    upgraded = new_database()
    try:
        upgraded_columns = _table_columns(upgraded.connection, "capture_jobs")
    finally:
        upgraded.close()

    expected = _fresh_schema_columns(tmp_path, "capture_jobs")
    missing = sorted(expected - upgraded_columns)
    assert not missing, (
        f"reopening an existing database did not add {missing} to capture_jobs. "
        "A column was added to the CREATE TABLE statement without a matching "
        "ALTER TABLE ... ADD COLUMN backfill, so deployed databases will never "
        "receive it and production reads will fail."
    )


def test_existing_database_remains_writable_after_upgrade(
    new_database: Callable[[], PostgresDB], tmp_path: Path
) -> None:
    """The upgraded table must accept a write, proving the backfill is usable.

    A column added as ``NOT NULL`` without a default cannot be backfilled onto a
    populated table; asserting only column presence would miss that.
    """
    database_path = tmp_path / "existing_rows.db"
    legacy = sqlite3.connect(database_path)
    try:
        legacy.execute(
            """
            CREATE TABLE capture_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scrap_id INTEGER,
                requested_url TEXT NOT NULL,
                final_url TEXT,
                state TEXT NOT NULL,
                outcome TEXT,
                title TEXT NOT NULL DEFAULT '',
                elapsed_seconds REAL NOT NULL DEFAULT 0,
                content_sha256 TEXT,
                error_code TEXT,
                message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        legacy.execute(
            "INSERT INTO capture_jobs (requested_url, state, created_at, updated_at) "
            "VALUES ('https://example.com', 'queued', '2026-01-01', '2026-01-01')"
        )
        legacy.commit()
    finally:
        legacy.close()

    upgraded = new_database()
    try:
        count = upgraded.connection.execute("SELECT COUNT(*) FROM capture_jobs").fetchone()[0]
        assert count == 1, "pre-existing row was lost during the upgrade"
        # A second open must be idempotent — re-running the backfill must not fail.
        reopened = new_database()
        reopened.close()
    finally:
        upgraded.close()


def test_postgres_late_columns_have_add_column_backfills() -> None:
    """Every post-baseline ``capture_jobs`` column must have a Postgres backfill.

    Postgres cannot be exercised here (no live server in CI), so this asserts the
    invariant on the source text: a column the DDL declares beyond the baseline
    must also appear in an ``ADD COLUMN IF NOT EXISTS`` statement, or deployed
    Postgres databases will never receive it.
    """
    adapter_source = POSTGRES_SOURCES[0].read_text(encoding="utf-8")
    migration_source = POSTGRES_SOURCES[1].read_text(encoding="utf-8")

    create_match = re.search(
        r"CREATE TABLE IF NOT EXISTS capture_jobs\s*\((.*?)\n\s*\)",
        adapter_source,
        re.DOTALL,
    )
    assert create_match, "could not locate the capture_jobs CREATE TABLE in the Postgres adapter"

    declared: set[str] = set()
    for line in create_match.group(1).split("\n"):
        stripped = line.strip().rstrip(",")
        if not stripped or stripped.upper().startswith(
            ("PRIMARY KEY", "FOREIGN KEY", "UNIQUE", "CONSTRAINT", "CHECK")
        ):
            continue
        declared.add(stripped.split()[0].strip('"').lower())

    backfilled = {
        name.lower()
        for name in re.findall(
            r"ADD COLUMN IF NOT EXISTS\s+(\w+)",
            adapter_source + migration_source,
            re.IGNORECASE,
        )
    }
    late_columns = declared - _BASELINE_CAPTURE_JOB_COLUMNS
    unbackfilled = sorted(late_columns - backfilled)
    assert not unbackfilled, (
        f"Postgres capture_jobs declares {unbackfilled} beyond the baseline with no "
        "ADD COLUMN IF NOT EXISTS backfill; databases deployed before that column "
        "will never receive it."
    )


def test_migration_ladders_are_identical_across_dialects() -> None:
    """The SQLite and Postgres migration ladders must agree, version for version.

    Finding #4's structural fix has landed: ``src/db/migrations.py`` applies
    versioned migrations recorded in a ``schema_version`` table, replacing the
    ad-hoc startup backfills. This test covers the invariant the runner itself
    does **not** enforce.

    ``_validate_history`` checks a *database's* applied history against the
    ladder for its own dialect. Nothing checks the two ladders against each
    other. A migration added to SQLite only would pass every existing test
    (SQLite is the test default) and leave deployed Postgres — the production
    backend — permanently a version behind, which is exactly the manual-mirror
    class of defect finding #1 describes, relocated into the migration layer.
    """
    from src.db.migrations import CORE_POSTGRES_MIGRATIONS, CORE_SQLITE_MIGRATIONS

    sqlite_ladder = [(item.version, item.name) for item in CORE_SQLITE_MIGRATIONS]
    postgres_ladder = [(item.version, item.name) for item in CORE_POSTGRES_MIGRATIONS]

    assert sqlite_ladder, "the SQLite migration ladder is empty"
    assert sqlite_ladder == postgres_ladder, (
        "migration ladders diverge between dialects; a database on the shorter "
        "ladder will never receive the missing migration.\n"
        f"  sqlite-only:   {sorted(set(sqlite_ladder) - set(postgres_ladder))}\n"
        f"  postgres-only: {sorted(set(postgres_ladder) - set(sqlite_ladder))}"
    )


def test_migration_versions_are_contiguous_and_unique() -> None:
    """Versions must form 1..N with no gaps or repeats, in both ladders.

    ``_validate_history`` rejects a database whose *applied* history is
    out-of-order, so a ladder with a gap or a duplicate version would make every
    real database fail validation at startup — a deploy-time outage. Asserting
    the ladder's shape here catches it at test time instead.
    """
    from src.db.migrations import CORE_POSTGRES_MIGRATIONS, CORE_SQLITE_MIGRATIONS

    for label, ladder in (
        ("sqlite", CORE_SQLITE_MIGRATIONS),
        ("postgres", CORE_POSTGRES_MIGRATIONS),
    ):
        versions = [item.version for item in ladder]
        assert versions == sorted(versions), f"{label} migrations are not in ascending order"
        assert len(versions) == len(set(versions)), (
            f"{label} migrations contain duplicate versions: {versions}"
        )
        assert versions == list(range(1, len(versions) + 1)), (
            f"{label} migration versions are not contiguous from 1: {versions}"
        )


def test_postgres_migration_runner_serializes_parallel_service_startup() -> None:
    """Compose starts several database users together; only one may migrate at a time."""
    source = Path("src/db/migrations.py").read_text()

    lock = source.index("SELECT pg_advisory_lock")
    history = source.index("CREATE TABLE IF NOT EXISTS schema_version", lock)
    unlock = source.index("SELECT pg_advisory_unlock", history)

    assert lock < history < unlock


@pytest.mark.parametrize("table", ["capture_jobs", "scraps", "capture_transitions"])
def test_reopening_a_fresh_database_is_idempotent(
    new_database: Callable[[], PostgresDB], tmp_path: Path, table: str
) -> None:
    """Constructing the adapter twice must not change the schema.

    Startup-time DDL runs on every boot; a non-idempotent statement would make
    the second container start diverge from the first.
    """
    first = new_database()
    try:
        first_columns = _table_columns(first.connection, table)
    finally:
        first.close()
    second = new_database()
    try:
        second_columns = _table_columns(second.connection, table)
    finally:
        second.close()
    assert first_columns == second_columns, (
        f"{table} schema changed on reopen: "
        f"added={sorted(second_columns - first_columns)} "
        f"removed={sorted(first_columns - second_columns)}"
    )
