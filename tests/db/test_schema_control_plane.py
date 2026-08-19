"""One explicit migration control plane owns every PostgreSQL schema change."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg import sql

from src.db.collection_repositories import ensure_collection_schema
from src.db.crawl_repositories import ensure_crawl_schema
from src.db.ingest_repositories import ensure_ingest_schema
from src.db.postgres_db import PostgresDB
from src.db.rag_repositories import ensure_rag_schema
from src.db.schedule_repositories import ensure_schedule_schema
from src.db.schema import COMPONENT_MIGRATIONS, migrate_all
from src.db.sitemap_repositories import ensure_sitemap_schema

EXPECTED_TABLES = {
    "capture_chunks",
    "capture_jobs",
    "capture_provenance",
    "capture_transitions",
    "collection_members",
    "collections",
    "crawl_jobs",
    "crawl_leases",
    "crawl_ledger",
    "crawl_urls",
    "domain_directives",
    "extracted_texts",
    "extraction_results",
    "extractors",
    "interaction_sessions",
    "metric_aggregates",
    "outbox_events",
    "refetch_schedules",
    "schedule_runs",
    "schema_version",
    "scraps",
    "sitemap_crawls",
    "sitemap_documents",
}


@contextmanager
def _connection(postgres_connection_kwargs: dict[str, Any], postgres_schema: str) -> Iterator[Any]:
    connection = psycopg.connect(
        dbname=postgres_connection_kwargs["db_name"],
        user=postgres_connection_kwargs["user"],
        password=postgres_connection_kwargs["password"],
        host=postgres_connection_kwargs["host"],
        port=postgres_connection_kwargs["port"],
        autocommit=True,
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{postgres_schema}"')
        yield connection
    finally:
        connection.close()


def test_fresh_migration_installs_every_component_in_order(
    postgres_connection_kwargs: dict[str, Any], postgres_schema: str
) -> None:
    """A blank schema becomes a complete deployable schema in one command."""
    with _connection(postgres_connection_kwargs, postgres_schema) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA "{postgres_schema}" CASCADE')
            cursor.execute(f'CREATE SCHEMA "{postgres_schema}"')
            cursor.execute(f'SET search_path TO "{postgres_schema}"')
        migrate_all(connection)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            )
            tables = {str(row[0]) for row in cursor.fetchall()}
            cursor.execute(
                "SELECT component, version, name FROM schema_version ORDER BY component, version"
            )
            history = [(str(row[0]), int(row[1]), str(row[2])) for row in cursor.fetchall()]

    assert tables >= EXPECTED_TABLES
    for component, migrations in COMPONENT_MIGRATIONS.items():
        assert [version for name, version, _label in history if name == component] == [
            migration.version for migration in migrations
        ]


def test_migrations_are_idempotent(
    postgres_connection_kwargs: dict[str, Any], postgres_schema: str
) -> None:
    """Re-running the control plane records no duplicate migration history."""
    with _connection(postgres_connection_kwargs, postgres_schema) as connection:
        migrate_all(connection)
        migrate_all(connection)
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM schema_version")
            count = int(cursor.fetchone()[0])

    assert count == sum(len(migrations) for migrations in COMPONENT_MIGRATIONS.values())


def test_rag_migration_handles_vector_installed_outside_search_path(
    postgres_connection_kwargs: dict[str, Any], postgres_schema: str
) -> None:
    """A second isolated schema can reuse the database-wide vector extension."""
    peer_schema = f"peer_{postgres_schema}"[:63]
    with _connection(postgres_connection_kwargs, postgres_schema) as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    sql.SQL("ALTER EXTENSION vector SET SCHEMA {}").format(
                        sql.Identifier(postgres_schema)
                    )
                )
                cursor.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(peer_schema))
                )
                cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(peer_schema)))
                cursor.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(peer_schema)))

            migrate_all(connection)

            with connection.cursor() as cursor:
                cursor.execute("SELECT to_regclass('capture_chunks')")
                assert cursor.fetchone()[0] is not None
                cursor.execute(
                    "SELECT namespace.nspname "
                    "FROM pg_extension AS extension "
                    "JOIN pg_namespace AS namespace ON namespace.oid = extension.extnamespace "
                    "WHERE extension.extname = 'vector'"
                )
                assert cursor.fetchone()[0] == "public"
        finally:
            with connection.cursor() as cursor:
                cursor.execute("RESET search_path")
                cursor.execute("ALTER EXTENSION vector SET SCHEMA public")
                cursor.execute(
                    sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(peer_schema))
                )


def test_runtime_construction_and_schema_guards_are_ddl_free(
    postgres_connection_kwargs: dict[str, Any], postgres_schema: str
) -> None:
    """All request-path schema checks work inside a read-only transaction policy."""
    with _connection(postgres_connection_kwargs, postgres_schema) as connection:
        migrate_all(connection)
        with connection.cursor() as cursor:
            cursor.execute("SET default_transaction_read_only = on")

        database = PostgresDB(connection=connection)
        database.ping()
        ensure_schedule_schema(database)
        ensure_crawl_schema(database)
        ensure_sitemap_schema(database)
        ensure_collection_schema(database)
        ensure_ingest_schema(database)
        ensure_rag_schema(database)
