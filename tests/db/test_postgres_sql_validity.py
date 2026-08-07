"""Prove the Postgres SQL is valid, not merely that it contains the right words.

Why this file exists
--------------------
``PostgresScheduleRepository.claim_due`` shipped with an ambiguous ``RETURNING``
clause: the statement is ``UPDATE refetch_schedules AS schedule ... FROM due``,
so bare ``RETURNING id`` matches a column in both relations and Postgres refuses
the statement. Every scheduler sweep died in a retry loop.

A unit test for that method existed and passed. It mocked the cursor and
asserted the SQL *string contained* ``FOR UPDATE SKIP LOCKED``. Substring
assertions over a mock can never catch a syntax or ambiguity error, because no
Postgres ever parses the statement. That is the gap these tests close.

Two layers, deliberately:

* ``test_claim_due_returning_clause_is_unambiguous`` runs everywhere. It is a
  targeted structural guard: if a statement joins a CTE onto the table it
  updates, its RETURNING columns must be qualified.
* The live-Postgres class actually executes the statements. It is opt-in via
  ``PG_CONTRACT_DSN``, matching the pattern in
  ``tests/db/test_postgres_extractor_repository.py``, because the compose
  database publishes no host port by default.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import MagicMock

import psycopg
import pytest

from src.db.schedule_repositories import (
    PostgresScheduleRepository,
    ensure_schedule_schema,
)

_NOW = datetime(2026, 8, 7, 10, 0, tzinfo=UTC)


def _captured_sql(method: str, *args: object, **kwargs: object) -> str:
    """Run a repository method against a mocked cursor and return its SQL."""
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = []
    cursor.fetchone.return_value = None
    repo = PostgresScheduleRepository(connection, worker_token="worker-a")
    getattr(repo, method)(*args, **kwargs)
    return str(cursor.execute.call_args.args[0])


# ---------------------------------------------------------------------------
# Structural guard — always runs
# ---------------------------------------------------------------------------


def test_claim_due_returning_clause_is_unambiguous() -> None:
    """A RETURNING clause on an UPDATE ... FROM must qualify every column.

    This is the exact defect that broke the scheduler: `RETURNING id` is
    ambiguous when `id` exists in both the updated table and the joined CTE.
    """
    sql = _captured_sql("claim_due", _NOW, 1)

    assert "UPDATE" in sql and "FROM due" in sql, (
        "test no longer matches the statement shape it guards; re-derive it"
    )
    returning = sql.split("RETURNING", 1)[1]
    columns = [column.strip() for column in returning.split(",") if column.strip()]
    assert columns, "no RETURNING columns found"

    unqualified = [column for column in columns if "." not in column]
    assert not unqualified, (
        f"RETURNING columns must be table-qualified in an UPDATE...FROM: {unqualified}. "
        "Bare column names are ambiguous when the joined CTE shares them."
    )


def test_claim_due_still_leases_with_skip_locked() -> None:
    """Guard the concurrency semantics the qualification fix must not disturb."""
    sql = _captured_sql("claim_due", _NOW, 1)

    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "claimed_until" in sql
    assert "claim_token" in sql


# ---------------------------------------------------------------------------
# Behavioral contract — real Postgres parses and plans every statement
# ---------------------------------------------------------------------------


@pytest.fixture
def connection() -> Iterator[psycopg.Connection]:
    dsn = os.environ.get("PG_CONTRACT_DSN")
    if not dsn:
        pytest.skip("PG_CONTRACT_DSN not set; live Postgres contract run skipped")
    conn = psycopg.connect(dsn, autocommit=True)
    ensure_schedule_schema(conn)
    with conn.cursor() as cursor:
        cursor.execute("TRUNCATE refetch_schedules RESTART IDENTITY CASCADE")
    yield conn
    conn.close()


class TestLivePostgresAcceptsEveryStatement:
    """Every statement the repository emits must parse and plan on real Postgres."""

    def test_claim_due_executes_against_real_postgres(self, connection: psycopg.Connection) -> None:
        """The regression: this raised AmbiguousColumn before the columns were qualified."""
        repo = PostgresScheduleRepository(connection, worker_token="worker-a")

        claimed = repo.claim_due(_NOW, 1)

        assert claimed == []  # empty table, but the statement must have run

    def test_claim_due_leases_a_due_row_and_returns_it(
        self, connection: psycopg.Connection
    ) -> None:
        repo = PostgresScheduleRepository(connection, worker_token="worker-a")
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO refetch_schedules "
                "(url, cron_expression, enabled, next_run_at, created_at) "
                "VALUES (%s, %s, TRUE, %s, %s)",
                ("https://example.com/a", "0 * * * *", _NOW, _NOW),
            )

        claimed = repo.claim_due(_NOW, 1)

        assert [s.url for s in claimed] == ["https://example.com/a"]

    def test_a_second_worker_skips_the_leased_row(self, connection: psycopg.Connection) -> None:
        """SKIP LOCKED plus the lease is what allows more than one scheduler replica."""
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO refetch_schedules "
                "(url, cron_expression, enabled, next_run_at, created_at) "
                "VALUES (%s, %s, TRUE, %s, %s)",
                ("https://example.com/a", "0 * * * *", _NOW, _NOW),
            )
        first = PostgresScheduleRepository(connection, worker_token="worker-a")
        assert len(first.claim_due(_NOW, 1)) == 1

        second = PostgresScheduleRepository(connection, worker_token="worker-b")

        assert second.claim_due(_NOW, 1) == []

    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("list_all", ()),
            ("list_due", (_NOW, 5)),
            ("claim_due", (_NOW, 1)),
            ("get", (1,)),
        ],
    )
    def test_read_and_claim_statements_all_parse(
        self, connection: psycopg.Connection, method: str, args: tuple[object, ...]
    ) -> None:
        """A syntax or ambiguity error in any of these is a production outage."""
        repo = PostgresScheduleRepository(connection, worker_token="worker-a")

        getattr(repo, method)(*args)  # raises psycopg.ProgrammingError if invalid


# ---------------------------------------------------------------------------
# Meta-guard: keep the mock-only anti-pattern from spreading
# ---------------------------------------------------------------------------


def test_every_returning_from_clause_in_the_repository_is_qualified() -> None:
    """Scan the source so a new UPDATE...FROM cannot reintroduce the bug.

    The structural test above only covers claim_due. This covers statements
    nobody has written yet, which is where the next instance will appear.
    """
    from pathlib import Path

    source = Path("src/db/schedule_repositories.py").read_text()
    offenders: list[str] = []
    for statement in re.findall(r"UPDATE\s+\w+\s+AS\s+\w+.*?RETURNING\s+([^\"']+)", source, re.S):
        if "FROM" not in statement.upper() and "{" not in statement:
            continue
        for column in statement.split("\n")[0].split(","):
            name = column.strip()
            if name and "." not in name and not name.startswith("{"):
                offenders.append(name)
    assert not offenders, (
        f"unqualified RETURNING columns in an UPDATE...FROM: {sorted(set(offenders))}"
    )
