"""Release-owned PostgreSQL schema and component migration orchestration.

Runtime services only verify the recorded component version. This module is the
single write-capable schema control plane and is run before API or worker startup.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from psycopg import sql

from src.services.embeddings import EMBEDDING_DIMENSIONS

from .migrations import (
    CORE_POSTGRES_MIGRATIONS,
    PostgresMigration,
    SqlExecutor,
    apply_postgres_migrations,
)


def _execute(cursor: SqlExecutor, *statements: str) -> None:
    """Execute a fixed sequence of component DDL statements."""
    for statement in statements:
        cursor.execute(statement)


def _scheduler_bootstrap(cursor: SqlExecutor) -> None:
    _execute(
        cursor,
        """
        CREATE TABLE IF NOT EXISTS refetch_schedules (
            id SERIAL PRIMARY KEY,
            url TEXT NOT NULL,
            cron_expression TEXT NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            next_run_at TIMESTAMPTZ,
            last_run_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL,
            UNIQUE(url, cron_expression)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS schedule_runs (
            id SERIAL PRIMARY KEY,
            schedule_id INTEGER NOT NULL REFERENCES refetch_schedules(id) ON DELETE CASCADE,
            capture_id INTEGER,
            content_id INTEGER,
            outcome TEXT NOT NULL,
            unchanged BOOLEAN NOT NULL DEFAULT FALSE,
            started_at TIMESTAMPTZ NOT NULL,
            error_code TEXT,
            message TEXT
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_refetch_schedules_due
        ON refetch_schedules(enabled, next_run_at)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_schedule_runs_schedule
        ON schedule_runs(schedule_id, started_at DESC)
        """,
    )


def _scheduler_share_capture_content(cursor: SqlExecutor) -> None:
    _execute(
        cursor,
        "ALTER TABLE capture_jobs DROP CONSTRAINT IF EXISTS capture_jobs_scrap_id_key",
        "CREATE INDEX IF NOT EXISTS idx_capture_jobs_scrap ON capture_jobs(scrap_id)",
    )


def _scheduler_add_claims(cursor: SqlExecutor) -> None:
    _execute(
        cursor,
        "ALTER TABLE refetch_schedules ADD COLUMN IF NOT EXISTS claim_token TEXT",
        "ALTER TABLE refetch_schedules ADD COLUMN IF NOT EXISTS claimed_until TIMESTAMPTZ",
    )


def _crawl_bootstrap(cursor: SqlExecutor) -> None:
    _execute(
        cursor,
        """
        CREATE TABLE IF NOT EXISTS crawl_jobs (
            id SERIAL PRIMARY KEY,
            seed_url TEXT NOT NULL,
            max_depth INTEGER NOT NULL,
            scope_kind TEXT NOT NULL,
            scope_value TEXT NOT NULL,
            max_pages INTEGER NOT NULL,
            state TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS crawl_urls (
            id SERIAL PRIMARY KEY,
            crawl_id INTEGER NOT NULL REFERENCES crawl_jobs(id) ON DELETE CASCADE,
            url TEXT NOT NULL,
            depth INTEGER NOT NULL,
            parent_capture_id INTEGER REFERENCES capture_jobs(id) ON DELETE SET NULL,
            capture_id INTEGER REFERENCES capture_jobs(id) ON DELETE SET NULL,
            created_at TIMESTAMPTZ NOT NULL,
            UNIQUE(crawl_id, url)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_crawl_urls_capture ON crawl_urls(capture_id)",
    )


def _crawl_add_robots(cursor: SqlExecutor) -> None:
    cursor.execute(
        "ALTER TABLE crawl_jobs ADD COLUMN IF NOT EXISTS "
        "respect_robots BOOLEAN NOT NULL DEFAULT TRUE"
    )


def _sitemap_bootstrap(cursor: SqlExecutor) -> None:
    _execute(
        cursor,
        """
        CREATE TABLE IF NOT EXISTS sitemap_crawls (
            crawl_id INTEGER PRIMARY KEY REFERENCES crawl_jobs(id) ON DELETE CASCADE,
            max_documents INTEGER NOT NULL CHECK (max_documents > 0),
            max_entries_per_document INTEGER NOT NULL CHECK (max_entries_per_document > 0),
            max_document_bytes INTEGER NOT NULL CHECK (max_document_bytes > 0),
            created_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS sitemap_documents (
            id SERIAL PRIMARY KEY,
            crawl_id INTEGER NOT NULL REFERENCES sitemap_crawls(crawl_id) ON DELETE CASCADE,
            url TEXT NOT NULL,
            parent_document_id INTEGER REFERENCES sitemap_documents(id) ON DELETE SET NULL,
            depth INTEGER NOT NULL CHECK (depth >= 0),
            kind TEXT,
            state TEXT NOT NULL,
            locations_discovered INTEGER NOT NULL DEFAULT 0,
            documents_enqueued INTEGER NOT NULL DEFAULT 0,
            pages_enqueued INTEGER NOT NULL DEFAULT 0,
            duplicates INTEGER NOT NULL DEFAULT 0,
            rejected INTEGER NOT NULL DEFAULT 0,
            robots_blocked INTEGER NOT NULL DEFAULT 0,
            truncated BOOLEAN NOT NULL DEFAULT FALSE,
            error_code TEXT,
            message TEXT,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            UNIQUE(crawl_id, url)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_sitemap_documents_state
        ON sitemap_documents(crawl_id, state)
        """,
    )


def _collections_bootstrap(cursor: SqlExecutor) -> None:
    _execute(
        cursor,
        """
        CREATE TABLE IF NOT EXISTS collections (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            description TEXT,
            scope_kind TEXT,
            scope_value TEXT,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS collection_members (
            id SERIAL PRIMARY KEY,
            collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
            scrap_id INTEGER NOT NULL REFERENCES scraps(id) ON DELETE CASCADE,
            excluded BOOLEAN NOT NULL DEFAULT FALSE,
            added_at TIMESTAMPTZ NOT NULL,
            UNIQUE(collection_id, scrap_id)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_collection_members_scrap
        ON collection_members(scrap_id)
        """,
    )


def _ingest_bootstrap(cursor: SqlExecutor) -> None:
    _execute(
        cursor,
        """
        CREATE TABLE IF NOT EXISTS capture_provenance (
            capture_id INTEGER PRIMARY KEY REFERENCES capture_jobs(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            source_job_id TEXT,
            source_url TEXT NOT NULL,
            ingested_at TIMESTAMPTZ NOT NULL
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_capture_provenance_source_job
        ON capture_provenance(source, source_job_id, source_url)
        WHERE source_job_id IS NOT NULL
        """,
    )


def _rag_bootstrap(cursor: SqlExecutor) -> None:
    _execute(
        cursor,
        "CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public",
        """
        DO $migration$
        BEGIN
            IF (
                SELECT namespace.nspname <> 'public'
                FROM pg_extension AS extension
                JOIN pg_namespace AS namespace ON namespace.oid = extension.extnamespace
                WHERE extension.extname = 'vector'
            ) THEN
                EXECUTE 'ALTER EXTENSION vector SET SCHEMA public';
            END IF;
        END
        $migration$
        """,
        f"""
        CREATE TABLE IF NOT EXISTS capture_chunks (
            id SERIAL PRIMARY KEY,
            scrap_id INTEGER NOT NULL REFERENCES scraps(id) ON DELETE CASCADE,
            ordinal INTEGER NOT NULL,
            text TEXT NOT NULL,
            heading_trail JSONB NOT NULL DEFAULT '[]'::jsonb,
            embedding public.vector({EMBEDDING_DIMENSIONS}) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE(scrap_id, ordinal)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS capture_chunks_embedding_idx
        ON capture_chunks USING hnsw (embedding public.vector_cosine_ops)
        """,
    )


def _operations_bootstrap(cursor: SqlExecutor) -> None:
    _execute(
        cursor,
        """
        CREATE TABLE IF NOT EXISTS crawl_ledger (
            domain TEXT PRIMARY KEY,
            last_fetched_at DOUBLE PRECISION NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS crawl_leases (
            domain TEXT NOT NULL,
            lease_id TEXT NOT NULL,
            expires_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (domain, lease_id)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS ix_crawl_leases_expiry
        ON crawl_leases(domain, expires_at)
        """,
        """
        CREATE TABLE IF NOT EXISTS domain_directives (
            domain TEXT PRIMARY KEY,
            crawl_delay DOUBLE PRECISION,
            updated_at DOUBLE PRECISION NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS metric_aggregates (
            name TEXT NOT NULL,
            labels TEXT NOT NULL,
            observation_count BIGINT NOT NULL,
            observation_sum DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (name, labels)
        )
        """,
    )


COMPONENT_MIGRATIONS: Mapping[str, tuple[PostgresMigration, ...]] = {
    "core": CORE_POSTGRES_MIGRATIONS,
    "scheduler": (
        PostgresMigration(1, "bootstrap", _scheduler_bootstrap),
        PostgresMigration(2, "shared capture content", _scheduler_share_capture_content),
        PostgresMigration(3, "expiring schedule claims", _scheduler_add_claims),
    ),
    "crawl": (
        PostgresMigration(1, "bootstrap", _crawl_bootstrap),
        PostgresMigration(2, "robots policy", _crawl_add_robots),
    ),
    "sitemap": (PostgresMigration(1, "bootstrap", _sitemap_bootstrap),),
    "collections": (PostgresMigration(1, "bootstrap", _collections_bootstrap),),
    "ingest": (PostgresMigration(1, "bootstrap", _ingest_bootstrap),),
    "rag": (PostgresMigration(1, "bootstrap", _rag_bootstrap),),
    "operations": (PostgresMigration(1, "bootstrap", _operations_bootstrap),),
}

COMPONENT_TABLES: Mapping[str, tuple[str, ...]] = {
    "core": (
        "scraps",
        "extracted_texts",
        "extractors",
        "extraction_results",
        "capture_jobs",
        "capture_transitions",
        "outbox_events",
        "interaction_sessions",
    ),
    "scheduler": ("refetch_schedules", "schedule_runs"),
    "crawl": ("crawl_jobs", "crawl_urls"),
    "sitemap": ("sitemap_crawls", "sitemap_documents"),
    "collections": ("collections", "collection_members"),
    "ingest": ("capture_provenance",),
    "rag": ("capture_chunks",),
    "operations": ("crawl_ledger", "crawl_leases", "domain_directives", "metric_aggregates"),
}


def migrate_component(connection: Any, component: str) -> None:
    """Apply every pending migration for one named component."""
    try:
        migrations = COMPONENT_MIGRATIONS[component]
    except KeyError as exc:
        raise ValueError(f"Unknown database component: {component}") from exc
    apply_postgres_migrations(connection, component, migrations)


def migrate_all(connection: Any) -> None:
    """Install or upgrade all components in dependency order."""
    for component in COMPONENT_MIGRATIONS:
        migrate_component(connection, component)


def provision_runtime_role(
    connection: Any,
    *,
    database_name: str,
    role: str,
    password: str,
) -> None:
    """Create or rotate a data-only role for API and worker processes.

    The migration connection owns the schema. Runtime processes receive only
    data and sequence privileges, while schema creation remains exclusive to
    this release phase.
    """
    with connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        row = cursor.fetchone()
        if row is None or row[0] is None:
            raise RuntimeError("Cannot provision a runtime role without an active schema.")
        schema_name = str(row[0])
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
        role_identifier = sql.Identifier(role)
        password_literal = sql.Literal(password)
        if cursor.fetchone() is None:
            cursor.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    role_identifier, password_literal
                )
            )
        else:
            cursor.execute(
                sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(role_identifier, password_literal)
            )

        database_identifier = sql.Identifier(database_name)
        schema_identifier = sql.Identifier(schema_name)
        cursor.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                database_identifier, role_identifier
            )
        )
        cursor.execute(
            sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM PUBLIC").format(database_identifier)
        )
        cursor.execute(sql.SQL("REVOKE CREATE ON SCHEMA {} FROM PUBLIC").format(schema_identifier))
        cursor.execute(
            sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(schema_identifier, role_identifier)
        )
        cursor.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema_identifier, role_identifier)
        )
        cursor.execute(
            sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {} TO {}").format(
                schema_identifier, role_identifier
            )
        )
        cursor.execute(
            sql.SQL("GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA {} TO {}").format(
                schema_identifier, role_identifier
            )
        )
        cursor.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA {} "
                "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}"
            ).format(schema_identifier, role_identifier)
        )
        cursor.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA {} "
                "GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {}"
            ).format(schema_identifier, role_identifier)
        )


def require_component_current(connection: Any, component: str) -> None:
    """Fail closed unless ``component`` has the exact migration history expected."""
    try:
        expected: Sequence[PostgresMigration] = COMPONENT_MIGRATIONS[component]
    except KeyError as exc:
        raise ValueError(f"Unknown database component: {component}") from exc
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('schema_version')")
        row = cursor.fetchone()
        if row is None or row[0] is None:
            raise RuntimeError("Database is not migrated; run `python -m src.db.migrate`.")
        cursor.execute(
            "SELECT version, name FROM schema_version WHERE component = %s ORDER BY version",
            (component,),
        )
        actual = [(int(row[0]), str(row[1])) for row in cursor.fetchall()]
        cursor.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = ANY(%s)",
            (list(COMPONENT_TABLES[component]),),
        )
        existing_tables = {str(row[0]) for row in cursor.fetchall()}
    wanted = [(migration.version, migration.name) for migration in expected]
    if actual != wanted or existing_tables != set(COMPONENT_TABLES[component]):
        raise RuntimeError(
            f"Database component {component!r} is not current; run `python -m src.db.migrate`."
        )
