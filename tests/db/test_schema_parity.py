"""Schema-parity guard for the two hand-written database adapters.

Closes drift-risk-map finding #1 (CRITICAL). The same tables are declared
independently as static ``CREATE TABLE IF NOT EXISTS`` string literals in
:mod:`src.db.sqlite_db` and :mod:`src.db.postgres_db`. DDL inside a string
literal is invisible to ``mypy``, untouched by ``make docs-check``, and the
adapter-agnostic Postgres contract suite skips without ``PG_CONTRACT_DSN`` —
which CI never sets. A column added to one adapter and forgotten in the other
therefore ships green and fails only in production, where Postgres is the
configured backend.

These tests parse both adapters' DDL and compare them directly, so the guard
runs on every pull request with no live database and no network. Drift becomes
a test failure at the moment it is introduced rather than an ``UndefinedColumn``
after deploy.

Parity is asserted on column *names* per table. Type parity is deliberately not
asserted: the two dialects spell equivalent types differently (``INTEGER
PRIMARY KEY AUTOINCREMENT`` vs ``BIGSERIAL PRIMARY KEY``, ``TEXT`` vs
``JSONB``), so a textual type comparison would produce false failures. Name and
membership parity is what catches the realistic mistake — a forgotten column.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SQLITE_SOURCE = Path("src/db/sqlite_db.py")
POSTGRES_SOURCE = Path("src/db/postgres_db.py")

#: Line prefixes inside a CREATE TABLE body that declare a constraint rather
#: than a column. Table-level constraints legitimately differ between dialects.
_CONSTRAINT_PREFIXES = (
    "PRIMARY KEY",
    "FOREIGN KEY",
    "UNIQUE",
    "CONSTRAINT",
    "CHECK",
    "EXCLUDE",
)

_CREATE_TABLE = re.compile(
    r"CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\((.*?)\n\s*\)",
    re.DOTALL | re.IGNORECASE,
)


def _split_top_level(body: str) -> list[str]:
    """Split a CREATE TABLE body on commas that are not inside parentheses.

    ``NUMERIC(10, 2)`` and ``CHECK (a IN ('x', 'y'))`` contain commas that do
    not separate column definitions; splitting naively would treat their
    fragments as columns.
    """
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in body:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return parts


def _columns_by_table(source: Path) -> dict[str, set[str]]:
    """Extract ``{table: {column names}}`` from an adapter's static DDL."""
    text = source.read_text(encoding="utf-8")
    tables: dict[str, set[str]] = {}
    for match in _CREATE_TABLE.finditer(text):
        table = match.group(1).lower()
        columns: set[str] = set()
        for fragment in _split_top_level(match.group(2)):
            line = fragment.strip()
            if not line or line.startswith("--"):
                continue
            if line.upper().startswith(_CONSTRAINT_PREFIXES):
                continue
            columns.add(line.split()[0].strip('"').lower())
        # A table may be declared in more than one place; union the columns.
        tables.setdefault(table, set()).update(columns)
    return tables


SQLITE_TABLES = _columns_by_table(SQLITE_SOURCE)
POSTGRES_TABLES = _columns_by_table(POSTGRES_SOURCE)
SHARED_TABLES = sorted(set(SQLITE_TABLES) & set(POSTGRES_TABLES))


def test_ddl_extraction_finds_tables_in_both_adapters() -> None:
    """Guard the guard: a parser that silently matched nothing would pass everything."""
    assert SQLITE_TABLES, f"no CREATE TABLE statements parsed from {SQLITE_SOURCE}"
    assert POSTGRES_TABLES, f"no CREATE TABLE statements parsed from {POSTGRES_SOURCE}"
    assert SHARED_TABLES, "adapters declare no tables in common; the parser is likely broken"
    for table, columns in {**SQLITE_TABLES, **POSTGRES_TABLES}.items():
        assert columns, f"parsed {table} with zero columns; parser is broken"


def test_both_adapters_declare_the_same_tables() -> None:
    """Neither adapter may declare a table the other lacks."""
    sqlite_only = sorted(set(SQLITE_TABLES) - set(POSTGRES_TABLES))
    postgres_only = sorted(set(POSTGRES_TABLES) - set(SQLITE_TABLES))
    assert not sqlite_only, f"tables declared only in SQLite: {sqlite_only}"
    assert not postgres_only, f"tables declared only in Postgres: {postgres_only}"


@pytest.mark.parametrize("table", SHARED_TABLES)
def test_adapter_ddl_declares_identical_columns(table: str) -> None:
    """Every shared table must expose the same column names in both adapters."""
    sqlite_columns = SQLITE_TABLES[table]
    postgres_columns = POSTGRES_TABLES[table]
    missing_in_postgres = sorted(sqlite_columns - postgres_columns)
    missing_in_sqlite = sorted(postgres_columns - sqlite_columns)
    assert not missing_in_postgres, (
        f"{table}: columns in SQLite but not Postgres: {missing_in_postgres}"
    )
    assert not missing_in_sqlite, (
        f"{table}: columns in Postgres but not SQLite: {missing_in_sqlite}"
    )
