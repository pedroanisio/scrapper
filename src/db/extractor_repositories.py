"""SQLite and Postgres adapters for the extraction repository ports.

Implements src.domain.extraction.ports over the adapter-owned connection
(shared with SQLiteDB/PostgresDB, which own the schema in create_table).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg import Connection
from psycopg.types.json import Jsonb

from src.domain.extraction.model import (
    DuplicateExtractorName,
    ExtractionResult,
    ExtractorDefinition,
    HxlRule,
    ScopeKind,
    UrlScope,
)

_EXTRACTOR_COLUMNS = (
    "id, name, scope_kind, scope_value, rule_source, enabled, created_at, updated_at"
)
_RESULT_COLUMNS = "id, scrap_id, extractor_id, rule_hash, records, errors, dropped, created_at"


def _definition_from_row(row: tuple[Any, ...]) -> ExtractorDefinition:
    return ExtractorDefinition(
        id=int(row[0]),
        name=str(row[1]),
        scope=UrlScope(ScopeKind(str(row[2])), str(row[3])),
        rule=HxlRule(str(row[4])),
        enabled=bool(row[5]),
        created_at=datetime.fromisoformat(str(row[6])),
        updated_at=datetime.fromisoformat(str(row[7])),
    )


def _result_from_row(row: tuple[Any, ...]) -> ExtractionResult:
    return ExtractionResult(
        id=int(row[0]),
        scrap_id=int(row[1]),
        extractor_id=int(row[2]),
        rule_hash=str(row[3]),
        records=None if row[4] is None else json.loads(str(row[4])),
        errors=json.loads(str(row[5])),
        dropped=int(row[6]),
        created_at=datetime.fromisoformat(str(row[7])),
    )


class SqliteExtractorRepository:
    """ExtractorRepository over an existing sqlite3 connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def add(self, definition: ExtractorDefinition) -> int:
        try:
            with self.connection:
                cursor = self.connection.execute(
                    """
                    INSERT INTO extractors
                        (name, scope_kind, scope_value, rule_source, enabled,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        definition.name,
                        definition.scope.kind.value,
                        definition.scope.value,
                        definition.rule.source,
                        int(definition.enabled),
                        definition.created_at.isoformat(),
                        definition.updated_at.isoformat(),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateExtractorName(definition.name) from exc
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def get(self, extractor_id: int) -> ExtractorDefinition | None:
        row = self.connection.execute(
            f"SELECT {_EXTRACTOR_COLUMNS} FROM extractors WHERE id = ?", (extractor_id,)
        ).fetchone()
        return _definition_from_row(row) if row else None

    def get_by_name(self, name: str) -> ExtractorDefinition | None:
        row = self.connection.execute(
            f"SELECT {_EXTRACTOR_COLUMNS} FROM extractors WHERE name = ?", (name,)
        ).fetchone()
        return _definition_from_row(row) if row else None

    def list_all(self) -> list[ExtractorDefinition]:
        rows = self.connection.execute(
            f"SELECT {_EXTRACTOR_COLUMNS} FROM extractors ORDER BY id"
        ).fetchall()
        return [_definition_from_row(row) for row in rows]

    def list_enabled(self) -> list[ExtractorDefinition]:
        rows = self.connection.execute(
            f"SELECT {_EXTRACTOR_COLUMNS} FROM extractors WHERE enabled = 1 ORDER BY id"
        ).fetchall()
        return [_definition_from_row(row) for row in rows]

    def update(self, definition: ExtractorDefinition) -> bool:
        try:
            with self.connection:
                cursor = self.connection.execute(
                    """
                    UPDATE extractors
                    SET name = ?, scope_kind = ?, scope_value = ?, rule_source = ?,
                        enabled = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        definition.name,
                        definition.scope.kind.value,
                        definition.scope.value,
                        definition.rule.source,
                        int(definition.enabled),
                        definition.updated_at.isoformat(),
                        definition.id,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateExtractorName(definition.name) from exc
        return cursor.rowcount > 0

    def delete(self, extractor_id: int) -> bool:
        with self.connection:
            cursor = self.connection.execute(
                "DELETE FROM extractors WHERE id = ?", (extractor_id,)
            )
        return cursor.rowcount > 0


class SqliteExtractionResultRepository:
    """ExtractionResultRepository over an existing sqlite3 connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def upsert(self, result: ExtractionResult) -> int:
        with self.connection:
            row = self.connection.execute(
                """
                INSERT INTO extraction_results
                    (scrap_id, extractor_id, rule_hash, records, errors, dropped, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scrap_id, extractor_id) DO UPDATE SET
                    rule_hash = excluded.rule_hash,
                    records = excluded.records,
                    errors = excluded.errors,
                    dropped = excluded.dropped,
                    created_at = excluded.created_at
                RETURNING id
                """,
                (
                    result.scrap_id,
                    result.extractor_id,
                    result.rule_hash,
                    None if result.records is None else json.dumps(result.records),
                    json.dumps(result.errors),
                    result.dropped,
                    (result.created_at or datetime.now(UTC)).isoformat(),
                ),
            ).fetchone()
        return int(row[0])

    def get(self, scrap_id: int, extractor_id: int) -> ExtractionResult | None:
        row = self.connection.execute(
            f"""
            SELECT {_RESULT_COLUMNS} FROM extraction_results
            WHERE scrap_id = ? AND extractor_id = ?
            """,
            (scrap_id, extractor_id),
        ).fetchone()
        return _result_from_row(row) if row else None

    def list_for_scrap(self, scrap_id: int) -> list[ExtractionResult]:
        rows = self.connection.execute(
            f"SELECT {_RESULT_COLUMNS} FROM extraction_results WHERE scrap_id = ? ORDER BY id",
            (scrap_id,),
        ).fetchall()
        return [_result_from_row(row) for row in rows]


def _definition_from_pg_row(row: tuple[Any, ...]) -> ExtractorDefinition:
    # Unlike SQLite, Postgres returns native bool and datetime values.
    return ExtractorDefinition(
        id=int(row[0]),
        name=str(row[1]),
        scope=UrlScope(ScopeKind(str(row[2])), str(row[3])),
        rule=HxlRule(str(row[4])),
        enabled=bool(row[5]),
        created_at=row[6],
        updated_at=row[7],
    )


def _result_from_pg_row(row: tuple[Any, ...]) -> ExtractionResult:
    # JSONB columns arrive already deserialized.
    return ExtractionResult(
        id=int(row[0]),
        scrap_id=int(row[1]),
        extractor_id=int(row[2]),
        rule_hash=str(row[3]),
        records=row[4],
        errors=row[5],
        dropped=int(row[6]),
        created_at=row[7],
    )


class PostgresExtractorRepository:
    """ExtractorRepository over an existing psycopg connection."""

    def __init__(self, connection: Connection[Any]) -> None:
        self.connection = connection

    def add(self, definition: ExtractorDefinition) -> int:
        try:
            with self.connection.transaction(), self.connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO extractors
                        (name, scope_kind, scope_value, rule_source, enabled,
                         created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        definition.name,
                        definition.scope.kind.value,
                        definition.scope.value,
                        definition.rule.source,
                        definition.enabled,
                        definition.created_at,
                        definition.updated_at,
                    ),
                )
                row = cursor.fetchone()
        except psycopg.errors.UniqueViolation as exc:
            raise DuplicateExtractorName(definition.name) from exc
        assert row is not None
        return int(row[0])

    def _fetchone(self, query: str, parameters: tuple[object, ...]) -> tuple[Any, ...] | None:
        with self.connection.cursor() as cursor:
            cursor.execute(query, parameters)
            return cursor.fetchone()

    def _fetchall(self, query: str, parameters: tuple[object, ...] = ()) -> list[Any]:
        with self.connection.cursor() as cursor:
            cursor.execute(query, parameters)
            return list(cursor.fetchall())

    def get(self, extractor_id: int) -> ExtractorDefinition | None:
        row = self._fetchone(
            f"SELECT {_EXTRACTOR_COLUMNS} FROM extractors WHERE id = %s", (extractor_id,)
        )
        return _definition_from_pg_row(row) if row else None

    def get_by_name(self, name: str) -> ExtractorDefinition | None:
        row = self._fetchone(
            f"SELECT {_EXTRACTOR_COLUMNS} FROM extractors WHERE name = %s", (name,)
        )
        return _definition_from_pg_row(row) if row else None

    def list_all(self) -> list[ExtractorDefinition]:
        rows = self._fetchall(f"SELECT {_EXTRACTOR_COLUMNS} FROM extractors ORDER BY id")
        return [_definition_from_pg_row(row) for row in rows]

    def list_enabled(self) -> list[ExtractorDefinition]:
        rows = self._fetchall(
            f"SELECT {_EXTRACTOR_COLUMNS} FROM extractors WHERE enabled ORDER BY id"
        )
        return [_definition_from_pg_row(row) for row in rows]

    def update(self, definition: ExtractorDefinition) -> bool:
        try:
            with self.connection.transaction(), self.connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE extractors
                    SET name = %s, scope_kind = %s, scope_value = %s, rule_source = %s,
                        enabled = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        definition.name,
                        definition.scope.kind.value,
                        definition.scope.value,
                        definition.rule.source,
                        definition.enabled,
                        definition.updated_at,
                        definition.id,
                    ),
                )
                return cursor.rowcount > 0
        except psycopg.errors.UniqueViolation as exc:
            raise DuplicateExtractorName(definition.name) from exc

    def delete(self, extractor_id: int) -> bool:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute("DELETE FROM extractors WHERE id = %s", (extractor_id,))
            return cursor.rowcount > 0


class PostgresExtractionResultRepository:
    """ExtractionResultRepository over an existing psycopg connection."""

    def __init__(self, connection: Connection[Any]) -> None:
        self.connection = connection

    def upsert(self, result: ExtractionResult) -> int:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO extraction_results
                    (scrap_id, extractor_id, rule_hash, records, errors, dropped, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (scrap_id, extractor_id) DO UPDATE SET
                    rule_hash = excluded.rule_hash,
                    records = excluded.records,
                    errors = excluded.errors,
                    dropped = excluded.dropped,
                    created_at = excluded.created_at
                RETURNING id
                """,
                (
                    result.scrap_id,
                    result.extractor_id,
                    result.rule_hash,
                    None if result.records is None else Jsonb(result.records),
                    Jsonb(result.errors),
                    result.dropped,
                    result.created_at or datetime.now(UTC),
                ),
            )
            row = cursor.fetchone()
        assert row is not None
        return int(row[0])

    def get(self, scrap_id: int, extractor_id: int) -> ExtractionResult | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT {_RESULT_COLUMNS} FROM extraction_results
                WHERE scrap_id = %s AND extractor_id = %s
                """,
                (scrap_id, extractor_id),
            )
            row = cursor.fetchone()
        return _result_from_pg_row(row) if row else None

    def list_for_scrap(self, scrap_id: int) -> list[ExtractionResult]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {_RESULT_COLUMNS} FROM extraction_results "
                "WHERE scrap_id = %s ORDER BY id",
                (scrap_id,),
            )
            rows = cursor.fetchall()
        return [_result_from_pg_row(row) for row in rows]
