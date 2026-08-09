"""Full logical export and import of the database, for the maintenance desk.

The dump is every base table in the schema, so it can rebuild an instance
rather than only its captures. Tables and columns are read from
``information_schema`` at run time instead of being listed here: a hardcoded
list silently stops exporting a table the day someone adds one, and a table
missing from a dump is a table that cannot be restored.

That fidelity is what makes import the dangerous half. ``outbox_events`` and
``interaction_sessions`` are live runtime state, not history — a pending outbox
row replayed into another database enqueues a render nobody asked for, against
a capture id that may not exist there, and an open interaction session arrives
holding the partial-unique lock that blocks its capture. Those tables are
exported for fidelity and imported **inert**: see :data:`RUNTIME_TABLES` and
:func:`_neutralize`.

Import never overwrites. Every row is inserted with ``ON CONFLICT DO NOTHING``,
so re-importing a dump is a no-op and a local edit always wins over the file.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from src.db.database import IDatabase

logger = logging.getLogger(__name__)

#: Bumped when the record shape changes in a way an older importer would
#: misread. The importer refuses a version it does not know.
DUMP_VERSION = 1

#: Marks the file as ours. A stray NDJSON file is refused rather than partially
#: applied.
DUMP_FORMAT = "scrapper-logical-dump"

#: Rows fetched per round trip from a server-side cursor. Large enough that a
#: wide table is not chatty, small enough that a batch of stored HTML pages is
#: never a meaningful fraction of the process's memory.
ROW_BATCH = 200

#: Tables holding live runtime state rather than history. Exported for
#: fidelity, imported inert — see :func:`_neutralize`.
RUNTIME_TABLES: tuple[str, ...] = ("outbox_events", "interaction_sessions")


class DumpRejected(ValueError):
    """Raised when a file is not a dump this importer will apply."""


@dataclass
class ImportReport:
    """Counts an operator can act on, plus the first few real errors."""

    imported: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    def record_error(self, message: str) -> None:
        """Count a failure, retaining a bounded sample of the reasons."""
        self.failed += 1
        if len(self.errors) < 10:
            self.errors.append(message)

    def summary(self) -> str:
        """Render the one-line result the desk flashes."""
        return (
            f"Imported {self.imported} row(s), skipped {self.skipped} already present, "
            f"{self.failed} failed."
        )


def _json_safe(value: Any) -> Any:
    """Render one column value as something ``json.dumps`` accepts."""
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, memoryview | bytes | bytearray):
        # Binary columns are not expected in this schema; if one appears, a
        # lossy marker beats a dump that raises halfway through streaming.
        return None
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return value


def list_tables(database: IDatabase) -> tuple[str, ...]:
    """Return every base table in the current schema, parents before children.

    Ordering is a topological sort over the live foreign-key graph, so an
    import can insert rows in list order without tripping a constraint. A
    self-reference (``sitemap_documents.parent_document_id``) is ignored for
    ordering, since it cannot be satisfied by table order anyway.
    """
    connection = database.connection  # type: ignore[attr-defined]
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        )
        tables = [str(row[0]) for row in cursor.fetchall()]
        cursor.execute(
            """
            SELECT tc.table_name, ccu.table_name
            FROM information_schema.table_constraints AS tc
            JOIN information_schema.constraint_column_usage AS ccu
              ON tc.constraint_name = ccu.constraint_name
             AND tc.table_schema = ccu.table_schema
            WHERE tc.constraint_type = 'FOREIGN KEY'
              AND tc.table_schema = current_schema()
            """
        )
        edges = {(str(child), str(parent)) for child, parent in cursor.fetchall()}

    known = set(tables)
    dependencies = {
        table: {
            parent
            for child, parent in edges
            if child == table and parent != table and parent in known
        }
        for table in tables
    }
    ordered: list[str] = []
    remaining = dict(dependencies)
    while remaining:
        ready = sorted(t for t, deps in remaining.items() if deps <= set(ordered))
        if not ready:
            # A cycle cannot be ordered; emit the rest alphabetically so the
            # export still completes rather than hanging.
            ordered.extend(sorted(remaining))
            break
        ordered.extend(ready)
        for table in ready:
            remaining.pop(table)
    return tuple(ordered)


def _columns(database: IDatabase, table: str) -> tuple[str, ...]:
    connection = database.connection  # type: ignore[attr-defined]
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = %s
            ORDER BY ordinal_position
            """,
            (table,),
        )
        return tuple(str(row[0]) for row in cursor.fetchall())


def export_dump(database: IDatabase, *, now: datetime | None = None) -> Iterator[str]:
    """Yield the dump one NDJSON line at a time.

    A generator rather than one string so the caller decides how much to hold:
    the admin view realizes it inside the request (the request-scoped adapter is
    closed at teardown), while a future CLI caller can write straight to a file.
    """
    tables = list_tables(database)
    moment = now or datetime.now(UTC)
    yield (
        json.dumps(
            {
                "kind": "manifest",
                "format": DUMP_FORMAT,
                "version": DUMP_VERSION,
                "exported_at": moment.isoformat(),
                "tables": list(tables),
            }
        )
        + "\n"
    )
    connection = database.connection  # type: ignore[attr-defined]
    # The adapter runs autocommit, but DECLARE CURSOR requires a transaction
    # block. One transaction spanning every table is also what makes the dump a
    # consistent snapshot rather than a series of independent reads that a
    # concurrent worker could interleave writes between.
    with connection.transaction():
        for index, table in enumerate(tables):
            columns = _columns(database, table)
            if not columns:
                continue
            projection = ", ".join(f'"{column}"' for column in columns)
            # A named cursor is a server-side cursor: rows arrive in batches
            # instead of the driver materializing the whole table client-side.
            # Without it a single SELECT over stored HTML pulls gigabytes into
            # this process before the first line is ever yielded.
            with connection.cursor(name=f"dump_{index}") as cursor:
                cursor.itersize = ROW_BATCH
                cursor.execute(f'SELECT {projection} FROM "{table}"')  # noqa: S608 - identifiers are introspected
                for row in cursor:
                    payload = {
                        column: _json_safe(value)
                        for column, value in zip(columns, row, strict=False)
                    }
                    yield json.dumps({"table": table, "row": payload}, ensure_ascii=False) + "\n"


def stream_dump(open_database: Callable[[], IDatabase]) -> Iterator[str]:
    """Yield a dump over a connection this generator owns and closes.

    The request-scoped adapter is closed by Flask's teardown as soon as the view
    returns, which is *before* a streamed body is consumed — reading it then
    failed with "the connection is closed". Buffering the whole dump avoided
    that but cost one full copy of the database in memory (3.7 GB on a real
    instance). Owning a second connection is what allows genuine streaming.

    ``finally`` covers the abandoned download, which is the common case: a
    consumer that stops early triggers ``GeneratorExit`` here, and without this
    every cancelled click would leak a PostgreSQL connection.
    """
    database = open_database()
    try:
        yield from export_dump(database)
    finally:
        with suppress(Exception):
            database.close()


def _neutralize(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Strip the liveness from a runtime row so a restore cannot act on it.

    A dump is a photograph of another instance's queue. Importing it verbatim
    would hand this instance work it never requested.
    """
    if table == "outbox_events":
        # Mark as already published: the row remains as history, but the
        # dispatcher — which selects ``published_at IS NULL`` — will not send it.
        settled = dict(row)
        if settled.get("published_at") is None:
            settled["published_at"] = datetime.now(UTC).isoformat()
            settled["last_error"] = "Imported from a dump; not re-published."
        return settled
    if table == "interaction_sessions":
        # An open session holds the one-open-per-capture lock. Land it closed so
        # the capture stays operable in the target instance.
        settled = dict(row)
        if str(settled.get("state")) in {"requested", "active"}:
            settled["state"] = "failed"
            settled["closed_at"] = settled.get("closed_at") or datetime.now(UTC).isoformat()
            settled["error_code"] = "imported_dump"
            settled["message"] = "Session was open in the source instance; imported closed."
        return settled
    return row


def import_dump(database: IDatabase, lines: Iterator[bytes | str]) -> ImportReport:
    """Apply a dump, skipping every row that is already present.

    Raises :class:`DumpRejected` for a file that is not a dump this importer
    understands, or that names a table this schema does not have — an unchecked
    table name would otherwise reach SQL construction.
    """
    report = ImportReport()
    known = set(list_tables(database))
    connection = database.connection  # type: ignore[attr-defined]
    manifest_seen = False

    for number, raw in enumerate(lines, start=1):
        text = (raw.decode("utf-8") if isinstance(raw, bytes) else raw).strip()
        if not text:
            continue
        try:
            record = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DumpRejected(f"Line {number} is not valid JSON: {exc.msg}") from exc
        if not isinstance(record, dict):
            raise DumpRejected(f"Line {number} is not a JSON object.")

        if not manifest_seen:
            if record.get("kind") != "manifest" or record.get("format") != DUMP_FORMAT:
                raise DumpRejected(
                    "This file is not a Scrapper dump: the first line must be its manifest."
                )
            version = record.get("version")
            if version != DUMP_VERSION:
                raise DumpRejected(
                    f"Dump version {version!r} cannot be read by this build "
                    f"(expected {DUMP_VERSION})."
                )
            manifest_seen = True
            continue

        table = record.get("table")
        row = record.get("row")
        if not isinstance(table, str) or not isinstance(row, dict):
            raise DumpRejected(f"Line {number} is neither a manifest nor a table row.")
        if table not in known:
            raise DumpRejected(f"Line {number} names an unknown table: {table!r}.")
        if not row:
            continue

        values = _neutralize(table, row)
        columns = [column for column in values if column in _columns(database, table)]
        if not columns:
            report.record_error(f"Line {number}: no column of {table!r} matched this schema.")
            continue
        projection = ", ".join(f'"{column}"' for column in columns)
        placeholders = ", ".join(["%s"] * len(columns))
        statement = (
            f'INSERT INTO "{table}" ({projection}) VALUES ({placeholders}) '  # noqa: S608
            "ON CONFLICT DO NOTHING"
        )
        parameters = tuple(values[column] for column in columns)
        try:
            # Each row commits on its own so one bad row cannot roll back the
            # rest of a long restore.
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute(statement, parameters)
                if cursor.rowcount:
                    report.imported += 1
                else:
                    report.skipped += 1
        except Exception as exc:  # noqa: BLE001 - one row must not end the restore
            logger.info("Dump line %d could not be applied to %s: %s", number, table, exc)
            report.record_error(f"Line {number} ({table}): {type(exc).__name__}")

    if not manifest_seen:
        raise DumpRejected("This file is not a Scrapper dump: it has no manifest.")
    _resync_sequences(database, known)
    return report


def _resync_sequences(database: IDatabase, tables: set[str]) -> None:
    """Advance every serial sequence past the ids the dump inserted.

    Without this the next locally created row reuses an imported id and the
    insert fails on the primary key — the classic restore-then-everything-breaks
    failure.
    """
    connection = database.connection  # type: ignore[attr-defined]
    for table in sorted(tables):
        try:
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = current_schema() AND table_name = %s
                      AND column_default LIKE 'nextval%%'
                    """,
                    (table,),
                )
                for (column,) in cursor.fetchall():
                    cursor.execute(
                        f"SELECT setval(pg_get_serial_sequence(%s, %s), "  # noqa: S608
                        f'COALESCE((SELECT MAX("{column}") FROM "{table}"), 0) + 1, false)',
                        (table, column),
                    )
        except Exception:  # noqa: BLE001 - a stale sequence is not worth failing the import
            logger.info("Could not resynchronize sequences for %s", table, exc_info=False)
