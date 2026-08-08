"""Guards on the PostgreSQL schema's startup and upgrade behaviour.

Bootstrap DDL runs on every boot and migrations run after it, so two properties
must hold or a deployed database silently diverges from a fresh one:

1. **Idempotence** — constructing the adapter twice must not change the schema.
   Compose starts several database users together and each runs the DDL.
2. **Backfill completeness** — a column added to ``capture_jobs`` after the
   baseline must also ship an ``ADD COLUMN IF NOT EXISTS`` migration, or
   databases created before that column never receive it. ``CREATE TABLE IF NOT
   EXISTS`` is a no-op on an existing table, so the DDL alone will not add it.

Property 2 is asserted against the source text rather than a live database
because it is a statement about what *deployed* databases receive, which a
freshly created test schema cannot demonstrate.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest

from src.db.migrations import CORE_POSTGRES_MIGRATIONS
from src.db.postgres_db import PostgresDB

POSTGRES_SOURCES = (Path("src/db/postgres_db.py"), Path("src/db/migrations.py"))

#: Columns present in the original ``capture_jobs`` shape. Anything the adapter
#: declares beyond this set arrived later and therefore needs a backfill.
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


def _table_columns(connection: object, table: str) -> set[str]:
    """Return a table's column names from the live server."""
    with connection.cursor() as cursor:  # type: ignore[attr-defined]
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = %s AND table_schema = current_schema()",
            (table,),
        )
        return {str(row[0]) for row in cursor.fetchall()}


@pytest.mark.parametrize("table", ["capture_jobs", "scraps", "capture_transitions"])
def test_reopening_a_fresh_database_is_idempotent(
    new_database: Callable[[], PostgresDB], table: str
) -> None:
    """Constructing the adapter twice must not change the schema.

    Startup-time DDL runs on every boot; a non-idempotent statement would make
    the second container start diverge from the first.
    """
    first = new_database()
    first_columns = _table_columns(first.connection, table)
    second = new_database()
    second_columns = _table_columns(second.connection, table)

    assert first_columns, f"{table} reported no columns; the DDL did not run"
    assert first_columns == second_columns, (
        f"{table} schema changed on reopen: "
        f"added={sorted(second_columns - first_columns)} "
        f"removed={sorted(first_columns - second_columns)}"
    )


def test_existing_database_remains_writable_after_reopen(
    new_database: Callable[[], PostgresDB],
) -> None:
    """A second adapter over an existing schema must still accept writes."""
    first = new_database()
    scrap_id = first.store_scrap("https://example.com/upgrade", "<h1>before</h1>")
    assert scrap_id is not None

    second = new_database()
    later_id = second.store_scrap("https://example.com/after", "<h1>after</h1>")
    assert later_id is not None
    assert second.count_scraps() == 2


def test_postgres_late_columns_have_add_column_backfills() -> None:
    """Every post-baseline ``capture_jobs`` column must have a Postgres backfill.

    This asserts the invariant on the source text rather than a live database: a
    freshly created schema always has every column, so only the source can show
    whether a database created *before* the column would receive it.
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


def test_migration_versions_are_contiguous_and_unique() -> None:
    """A gap or duplicate makes the history validator fail closed at startup."""
    versions = [migration.version for migration in CORE_POSTGRES_MIGRATIONS]

    assert len(versions) == len(set(versions)), f"duplicate migration versions: {versions}"
    assert versions == list(range(1, len(versions) + 1)), (
        f"migration versions are not contiguous from 1: {versions}"
    )


def test_postgres_migration_runner_serializes_parallel_service_startup() -> None:
    """Compose starts several database users together; only one may migrate at a time."""
    source = Path("src/db/migrations.py").read_text()

    lock = source.index("SELECT pg_advisory_lock")
    history = source.index("CREATE TABLE IF NOT EXISTS schema_version", lock)
    unlock = source.index("SELECT pg_advisory_unlock", history)

    assert lock < history < unlock


def test_core_migration_ladder_is_recorded_on_a_fresh_database(
    new_database: Callable[[], PostgresDB],
) -> None:
    """A fresh database must record the full ladder, in order."""
    database = new_database()
    with database.connection.cursor() as cursor:
        cursor.execute("SELECT version, name FROM schema_version ORDER BY version")
        applied = [(int(row[0]), str(row[1])) for row in cursor.fetchall()]

    expected = [(m.version, m.name) for m in CORE_POSTGRES_MIGRATIONS]
    assert applied == expected, f"recorded ladder {applied} != declared {expected}"
