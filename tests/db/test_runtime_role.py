"""Runtime PostgreSQL privileges exclude schema mutation capabilities."""

from typing import Any

import psycopg
import pytest

from src.db.postgres_db import PostgresDB
from src.db.schema import provision_runtime_role


def test_provisioned_runtime_role_can_capture_but_cannot_run_ddl(
    postgres_connection_kwargs: dict[str, Any], postgres_schema: str
) -> None:
    """The deployed application role has data privileges and no schema ownership."""
    role = f"runtime_{abs(hash(postgres_schema)):x}"[:48]
    password = "runtime-test-password"
    owner = psycopg.connect(
        dbname=postgres_connection_kwargs["db_name"],
        user=postgres_connection_kwargs["user"],
        password=postgres_connection_kwargs["password"],
        host=postgres_connection_kwargs["host"],
        port=postgres_connection_kwargs["port"],
        autocommit=True,
    )
    runtime = None
    try:
        with owner.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{postgres_schema}"')
        provision_runtime_role(
            owner,
            database_name=postgres_connection_kwargs["db_name"],
            role=role,
            password=password,
        )

        runtime = psycopg.connect(
            dbname=postgres_connection_kwargs["db_name"],
            user=role,
            password=password,
            host=postgres_connection_kwargs["host"],
            port=postgres_connection_kwargs["port"],
            autocommit=True,
        )
        with runtime.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{postgres_schema}"')
        database = PostgresDB(connection=runtime)
        capture = database.create_capture("https://example.com/runtime-role")
        assert database.get_capture(capture.id) is not None

        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            runtime.execute("CREATE TABLE forbidden_runtime_ddl (id INTEGER)")
    finally:
        if runtime is not None:
            runtime.close()
        with owner.cursor() as cursor:
            cursor.execute("RESET search_path")
            cursor.execute(f'DROP OWNED BY "{role}"')
            cursor.execute(f'DROP ROLE IF EXISTS "{role}"')
        owner.close()
