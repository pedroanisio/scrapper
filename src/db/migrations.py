"""Ordered, forward-only schema migrations shared by both database adapters.

Bootstrap DDL remains adapter-owned because SQLite and PostgreSQL spell the
same schema differently. Every change after that initial shape is registered
here, applied in version order, and recorded in ``schema_version``. A binary
that encounters unknown or out-of-order history fails closed rather than
guessing whether it can safely use the database.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol


class SqlExecutor(Protocol):
    """Cursor subset used by a PostgreSQL migration callback."""

    def execute(self, query: str, parameters: tuple[object, ...] = ...) -> Any: ...


type SqliteMigrationStep = Callable[[sqlite3.Connection], None]
type PostgresMigrationStep = Callable[[SqlExecutor], None]


@dataclass(frozen=True)
class SqliteMigration:
    version: int
    name: str
    apply: SqliteMigrationStep
    foreign_keys_off: bool = False


@dataclass(frozen=True)
class PostgresMigration:
    version: int
    name: str
    apply: PostgresMigrationStep


def _noop_sqlite(_connection: sqlite3.Connection) -> None:
    """Mark a bootstrap or already-adopted historical shape."""


def _noop_postgres(_cursor: SqlExecutor) -> None:
    """Mark a bootstrap or already-adopted historical shape."""


def _sqlite_add_unresolved_resources(connection: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(capture_jobs)")}
    if "unresolved_resources" not in columns:
        connection.execute(
            "ALTER TABLE capture_jobs ADD COLUMN unresolved_resources TEXT NOT NULL DEFAULT '[]'"
        )


def _postgres_add_unresolved_resources(cursor: SqlExecutor) -> None:
    cursor.execute(
        "ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS "
        "unresolved_resources JSONB NOT NULL DEFAULT '[]'::jsonb"
    )


def _sqlite_add_http_validators(connection: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(capture_jobs)")}
    for name, declaration in (
        ("http_status", "INTEGER"),
        ("etag", "TEXT"),
        ("last_modified", "TEXT"),
    ):
        if name not in columns:
            connection.execute(f"ALTER TABLE capture_jobs ADD COLUMN {name} {declaration}")


def _postgres_add_http_validators(cursor: SqlExecutor) -> None:
    cursor.execute("ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS http_status INTEGER")
    cursor.execute("ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS etag TEXT")
    cursor.execute("ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS last_modified TEXT")


CORE_SQLITE_MIGRATIONS: tuple[SqliteMigration, ...] = (
    SqliteMigration(1, "bootstrap", _noop_sqlite),
    SqliteMigration(2, "capture unresolved resources", _sqlite_add_unresolved_resources),
    SqliteMigration(3, "capture HTTP validators", _sqlite_add_http_validators),
)

CORE_POSTGRES_MIGRATIONS: tuple[PostgresMigration, ...] = (
    PostgresMigration(1, "bootstrap", _noop_postgres),
    PostgresMigration(2, "capture unresolved resources", _postgres_add_unresolved_resources),
    PostgresMigration(3, "capture HTTP validators", _postgres_add_http_validators),
)


def _validate_history(
    component: str,
    applied: Sequence[tuple[int, str]],
    expected: Sequence[SqliteMigration | PostgresMigration],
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


def apply_sqlite_migrations(
    connection: sqlite3.Connection,
    component: str,
    migrations: Sequence[SqliteMigration],
) -> None:
    """Apply missing SQLite migrations in order, one transaction per step."""
    with connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_version (
                component TEXT NOT NULL,
                version INTEGER NOT NULL,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                PRIMARY KEY (component, version)
            )
            """
        )
    applied = [
        (int(row[0]), str(row[1]))
        for row in connection.execute(
            "SELECT version, name FROM schema_version WHERE component = ? ORDER BY version",
            (component,),
        ).fetchall()
    ]
    _validate_history(component, applied, migrations)
    applied_versions = {version for version, _name in applied}
    for migration in migrations:
        if migration.version in applied_versions:
            continue
        restore_foreign_keys = False
        if migration.foreign_keys_off:
            row = connection.execute("PRAGMA foreign_keys").fetchone()
            restore_foreign_keys = bool(row and row[0])
            if restore_foreign_keys:
                connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE")
        try:
            migration.apply(connection)
            connection.execute(
                "INSERT INTO schema_version (component, version, name, applied_at) "
                "VALUES (?, ?, ?, ?)",
                (component, migration.version, migration.name, datetime.now(UTC).isoformat()),
            )
        except BaseException:
            connection.rollback()
            raise
        else:
            connection.commit()
        finally:
            if restore_foreign_keys:
                connection.execute("PRAGMA foreign_keys = ON")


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
