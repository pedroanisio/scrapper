"""Ordered, forward-only schema migrations for the PostgreSQL adapter.

Bootstrap DDL remains adapter-owned. Every change after that initial shape is
registered here, applied in version order, and recorded in ``schema_version``.
A binary that encounters unknown or out-of-order history fails closed rather
than guessing whether it can safely use the database.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from src.domain.capture_job import CaptureState
from src.domain.interaction_session import InteractionState


class SqlExecutor(Protocol):
    """Cursor subset used by a PostgreSQL migration callback."""

    def execute(self, query: str, parameters: tuple[object, ...] = ...) -> Any: ...


type PostgresMigrationStep = Callable[[SqlExecutor], None]


@dataclass(frozen=True)
class PostgresMigration:
    version: int
    name: str
    apply: PostgresMigrationStep


def _execute(cursor: SqlExecutor, *statements: str) -> None:
    """Execute a fixed sequence of migration statements."""
    for statement in statements:
        cursor.execute(statement)


def _postgres_bootstrap(cursor: SqlExecutor) -> None:
    """Create the 2.2 core tables and adopt pre-workflow scraps."""
    _execute(
        cursor,
        """
        CREATE TABLE IF NOT EXISTS scraps (
            id SERIAL PRIMARY KEY,
            url TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TIMESTAMPTZ NOT NULL,
            size INTEGER NOT NULL,
            md5_hash TEXT NOT NULL,
            UNIQUE(url, md5_hash)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS extracted_texts (
            id SERIAL PRIMARY KEY,
            scrap_id INTEGER NOT NULL UNIQUE REFERENCES scraps(id) ON DELETE CASCADE,
            text_content TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS extractors (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            scope_kind TEXT NOT NULL,
            scope_value TEXT NOT NULL,
            rule_source TEXT NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS extraction_results (
            id SERIAL PRIMARY KEY,
            scrap_id INTEGER NOT NULL REFERENCES scraps(id) ON DELETE CASCADE,
            extractor_id INTEGER NOT NULL REFERENCES extractors(id) ON DELETE CASCADE,
            rule_hash TEXT NOT NULL,
            records JSONB,
            errors JSONB NOT NULL,
            dropped INTEGER NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            UNIQUE(scrap_id, extractor_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS capture_jobs (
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
            scrap_id INTEGER UNIQUE REFERENCES scraps(id) ON DELETE SET NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS capture_transitions (
            id SERIAL PRIMARY KEY,
            capture_id INTEGER NOT NULL REFERENCES capture_jobs(id) ON DELETE CASCADE,
            from_state TEXT,
            to_state TEXT NOT NULL,
            occurred_at TIMESTAMPTZ NOT NULL,
            error_code TEXT,
            message TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS outbox_events (
            id SERIAL PRIMARY KEY,
            topic TEXT NOT NULL,
            payload TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL,
            published_at TIMESTAMPTZ,
            last_error TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS interaction_sessions (
            id TEXT PRIMARY KEY,
            capture_id INTEGER NOT NULL REFERENCES capture_jobs(id) ON DELETE CASCADE,
            state TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            closed_at TIMESTAMPTZ,
            error_code TEXT,
            message TEXT
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS one_open_interaction_per_capture
        ON interaction_sessions(capture_id) WHERE state IN ('requested', 'active')
        """,
        """
        INSERT INTO capture_jobs (
            requested_url, final_url, state, outcome, content_sha256,
            scrap_id, created_at, updated_at
        )
        SELECT
            scraps.url,
            scraps.url,
            CASE WHEN EXISTS (
                SELECT 1 FROM extracted_texts WHERE extracted_texts.scrap_id = scraps.id
            ) THEN 'ready' ELSE 'captured' END,
            'captured',
            scraps.md5_hash,
            scraps.id,
            scraps.timestamp,
            scraps.timestamp
        FROM scraps
        WHERE NOT EXISTS (
            SELECT 1 FROM capture_jobs WHERE capture_jobs.scrap_id = scraps.id
        )
        """,
        """
        INSERT INTO capture_transitions (capture_id, from_state, to_state, occurred_at)
        SELECT capture_jobs.id, NULL, capture_jobs.state, capture_jobs.created_at
        FROM capture_jobs
        WHERE NOT EXISTS (
            SELECT 1 FROM capture_transitions
            WHERE capture_transitions.capture_id = capture_jobs.id
        )
        """,
    )


def _postgres_add_unresolved_resources(cursor: SqlExecutor) -> None:
    cursor.execute(
        "ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS "
        "unresolved_resources JSONB NOT NULL DEFAULT '[]'::jsonb"
    )


def _postgres_add_http_validators(cursor: SqlExecutor) -> None:
    cursor.execute("ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS http_status INTEGER")
    cursor.execute("ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS etag TEXT")
    cursor.execute("ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS last_modified TEXT")


def _postgres_add_screenshot_key(cursor: SqlExecutor) -> None:
    cursor.execute("ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS screenshot_key TEXT")


def _postgres_add_markdown_content(cursor: SqlExecutor) -> None:
    """Store structured markdown beside the flat extracted text.

    Nullable on purpose: every page captured before this migration has text but
    no markdown, and backfilling 7,600 rows inside a migration would hold the
    database while it ran. ``NULL`` is therefore the honest "not converted yet"
    marker, and the backfill is a separate, resumable operator action.
    """
    # Guarded on the table's existence rather than assuming it. Bootstrap DDL
    # runs before migrations in the adapter, so this is a no-op in production,
    # but a migration that hard-depends on another table cannot be applied to a
    # partially built database — and that is exactly what upgrade tests do.
    cursor.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = current_schema() AND table_name = 'extracted_texts'
            ) THEN
                ALTER TABLE extracted_texts ADD COLUMN IF NOT EXISTS markdown_content TEXT;
            END IF;
        END $$
        """
    )


def _state_check_sql(table: str, column: str, values: list[str], *, nullable: bool = False) -> str:
    """Return idempotent DDL constraining one state column to its domain enum."""
    allowed = ", ".join(f"'{value}'" for value in values)
    null_branch = f"{column} IS NULL OR " if nullable else ""
    name = f"{table}_{column}_is_a_known_state"
    return (
        f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}; "
        f"ALTER TABLE {table} ADD CONSTRAINT {name} "
        f"CHECK ({null_branch}{column} IN ({allowed}))"
    )


def _postgres_constrain_states(cursor: SqlExecutor) -> None:
    """Pin workflow states to the enum set shipped by this release."""
    constraints = (
        ("capture_jobs", "state", CaptureState, False),
        ("capture_transitions", "from_state", CaptureState, True),
        ("capture_transitions", "to_state", CaptureState, False),
        ("interaction_sessions", "state", InteractionState, False),
    )
    for table, column, enum_type, nullable in constraints:
        cursor.execute(
            _state_check_sql(
                table,
                column,
                [member.value for member in enum_type],
                nullable=nullable,
            )
        )


CORE_POSTGRES_MIGRATIONS: tuple[PostgresMigration, ...] = (
    PostgresMigration(1, "bootstrap", _postgres_bootstrap),
    PostgresMigration(2, "capture unresolved resources", _postgres_add_unresolved_resources),
    PostgresMigration(3, "capture HTTP validators", _postgres_add_http_validators),
    PostgresMigration(4, "capture screenshot evidence key", _postgres_add_screenshot_key),
    PostgresMigration(5, "extracted markdown content", _postgres_add_markdown_content),
    PostgresMigration(6, "workflow state constraints", _postgres_constrain_states),
)


def _validate_history(
    component: str,
    applied: Sequence[tuple[int, str]],
    expected: Sequence[PostgresMigration],
) -> None:
    expected_by_version = {migration.version: migration.name for migration in expected}
    latest = max(expected_by_version, default=0)
    versions = [version for version, _name in applied]
    if versions and max(versions) > latest:
        raise RuntimeError(
            f"Database component {component!r} has a newer schema version "
            f"({max(versions)}) than this binary supports ({latest})."
        )
    if versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(f"Database component {component!r} has out-of-order migration history.")
    for version, name in applied:
        if expected_by_version.get(version) != name:
            raise RuntimeError(
                f"Database component {component!r} migration {version} has an unknown identity."
            )


def apply_postgres_migrations(
    connection: Any,
    component: str,
    migrations: Sequence[PostgresMigration],
) -> None:
    """Apply missing PostgreSQL migrations in order, one transaction per step."""
    lock_key = f"scrapper:migrations:{component}"
    with connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(hashtext(%s))", (lock_key,))
    try:
        with connection.transaction(), connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_version (
                    component TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (component, version)
                )
                """
            )
            cursor.execute(
                "SELECT version, name FROM schema_version WHERE component = %s ORDER BY version",
                (component,),
            )
            applied = [(int(row[0]), str(row[1])) for row in cursor.fetchall()]
        _validate_history(component, applied, migrations)
        applied_versions = {version for version, _name in applied}
        for migration in migrations:
            if migration.version in applied_versions:
                continue
            with connection.transaction(), connection.cursor() as cursor:
                migration.apply(cursor)
                cursor.execute(
                    "INSERT INTO schema_version (component, version, name, applied_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (component, migration.version, migration.name, datetime.now(UTC)),
                )
    finally:
        with connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(hashtext(%s))", (lock_key,))
