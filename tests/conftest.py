"""Shared fixtures: every test runs against a real PostgreSQL.

PostgreSQL is the only supported backend (see ``docs/adr``), so the suite must
exercise it rather than a stand-in. Starting one container per test would cost
seconds each across the whole suite, so a single container is started once per
session and isolation comes from giving every test its own schema.

``postgres_db`` is the fixture almost every test wants: a connected
:class:`~src.db.postgres_db.PostgresDB` whose tables live in a private schema
that is dropped at teardown. Schema-per-test keeps tests parallel-safe and makes
cross-test bleed impossible without paying container-startup cost per test.
"""

from collections.abc import Callable, Iterator
from typing import Any

import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer

from src.db.postgres_db import PostgresDB
from src.db.schema import migrate_all

#: Image is pinned to the exact image deployed by ``docker-compose.yml`` so the
#: suite cannot pass against a different server than production runs. It carries
#: pgvector because the retrieval schema declares a ``vector`` column: on plain
#: ``postgres:16`` every RAG test would fail at ``CREATE EXTENSION``, and pinning
#: a different image here would let them pass against a server production is not.
POSTGRES_IMAGE = "pgvector/pgvector:pg16"


@pytest.fixture(scope="session")
def postgres_container() -> Iterator[PostgresContainer]:
    """Start one PostgreSQL container for the whole test session."""
    with PostgresContainer(POSTGRES_IMAGE, driver=None) as container:
        yield container


@pytest.fixture(scope="session")
def postgres_dsn(postgres_container: PostgresContainer) -> str:
    """Return the libpq DSN of the session container."""
    return str(postgres_container.get_connection_url())


@pytest.fixture(scope="session")
def postgres_connection_kwargs(postgres_container: PostgresContainer) -> dict[str, Any]:
    """Connection keyword arguments accepted by :class:`PostgresDB`."""
    return {
        "db_name": postgres_container.dbname,
        "user": postgres_container.username,
        "password": postgres_container.password,
        "host": postgres_container.get_container_host_ip(),
        "port": int(postgres_container.get_exposed_port(5432)),
    }


@pytest.fixture
def postgres_schema(
    postgres_connection_kwargs: dict[str, Any],
    request: pytest.FixtureRequest,
) -> Iterator[str]:
    """Create a throwaway schema for one test and drop it afterwards."""
    # Node ids contain characters that are illegal unquoted in an identifier;
    # the index keeps names unique and short enough for the 63-byte limit.
    schema = f"t_{abs(hash(request.node.nodeid)):x}"[:63]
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
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            cursor.execute(f'CREATE SCHEMA "{schema}"')
            cursor.execute(f'SET search_path TO "{schema}"')
        migrate_all(connection)
        yield schema
        with connection.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        connection.close()


@pytest.fixture
def new_database(
    postgres_connection_kwargs: dict[str, Any], postgres_schema: str
) -> Iterator[Callable[[], PostgresDB]]:
    """Return a factory opening fresh adapters onto this test's own schema.

    Tests that previously reopened a SQLite file by path — to assert a write is
    durable, or to hand a provider callable to an app factory — call this
    instead. Every adapter it builds sees the same tables, and all of them are
    closed at teardown.
    """
    opened: list[PostgresDB] = []
    migration_connection = psycopg.connect(
        dbname=postgres_connection_kwargs["db_name"],
        user=postgres_connection_kwargs["user"],
        password=postgres_connection_kwargs["password"],
        host=postgres_connection_kwargs["host"],
        port=postgres_connection_kwargs["port"],
        autocommit=True,
    )
    try:
        with migration_connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{postgres_schema}"')
        migrate_all(migration_connection)
    finally:
        migration_connection.close()

    def build() -> PostgresDB:
        database = PostgresDB(**postgres_connection_kwargs, schema=postgres_schema)
        opened.append(database)
        return database

    try:
        yield build
    finally:
        for database in opened:
            database.close()


@pytest.fixture
def postgres_db(new_database: Callable[[], PostgresDB]) -> PostgresDB:
    """Return a connected adapter whose tables live in this test's own schema."""
    return new_database()


@pytest.fixture
def other_database(
    postgres_connection_kwargs: dict[str, Any], request: pytest.FixtureRequest
) -> Iterator[Callable[[], PostgresDB]]:
    """Return a factory for an adapter in a *second*, independent schema.

    ``new_database`` always returns adapters sharing one schema, which is what
    most tests want. Import/restore tests need a genuinely empty target to prove
    that a bundle recreates its contents, so this hands out a separate namespace
    that is dropped at teardown.
    """
    schema = f"o_{abs(hash(request.node.nodeid)):x}"[:63]
    admin = psycopg.connect(
        dbname=postgres_connection_kwargs["db_name"],
        user=postgres_connection_kwargs["user"],
        password=postgres_connection_kwargs["password"],
        host=postgres_connection_kwargs["host"],
        port=postgres_connection_kwargs["port"],
        autocommit=True,
    )
    opened: list[PostgresDB] = []
    try:
        with admin.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            cursor.execute(f'CREATE SCHEMA "{schema}"')
            cursor.execute(f'SET search_path TO "{schema}"')
        migrate_all(admin)

        def build() -> PostgresDB:
            database = PostgresDB(**postgres_connection_kwargs, schema=schema)
            opened.append(database)
            return database

        yield build
    finally:
        for database in opened:
            database.close()
        with admin.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        admin.close()


@pytest.fixture
def ledger_connection_factory(
    postgres_connection_kwargs: dict[str, Any], postgres_schema: str
) -> Callable[[], Any]:
    """Return the connection factory :class:`PostgresCrawlLedger` expects.

    The ledger owns its connections rather than borrowing an adapter's, so it
    takes a factory. Each connection is pinned to this test's schema, which is
    what lets two ledger instances in one test share state exactly as two
    worker processes share it in production.
    """

    def connect() -> Any:
        connection = psycopg.connect(
            dbname=postgres_connection_kwargs["db_name"],
            user=postgres_connection_kwargs["user"],
            password=postgres_connection_kwargs["password"],
            host=postgres_connection_kwargs["host"],
            port=postgres_connection_kwargs["port"],
        )
        with connection.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{postgres_schema}"')
        return connection

    return connect
