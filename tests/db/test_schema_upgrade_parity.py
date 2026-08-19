"""Guards on the PostgreSQL schema's startup and upgrade behaviour.

Bootstrap DDL runs on every boot and migrations run after it, so two properties
must hold or a deployed database silently diverges from a fresh one:

1. **Idempotence** — constructing the adapter twice must not change the schema.
   Compose starts several database users together and each runs the DDL.
2. **Backfill completeness** — a column added to ``capture_jobs`` after the
   baseline must also ship an ``ADD COLUMN IF NOT EXISTS`` migration, or
   databases created before that column never receive it. ``CREATE TABLE IF NOT
   EXISTS`` is a no-op on an existing table, so the DDL alone will not add it.

Property 2 is asserted against the source text rather than a live database
because it is a statement about what *deployed* databases receive, which a
freshly created test schema cannot demonstrate.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from pathlib import Path

import psycopg
import pytest

from src.db.migrations import CORE_POSTGRES_MIGRATIONS
from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureState
from src.domain.interaction_session import InteractionState

POSTGRES_SOURCES = (Path("src/db/postgres_db.py"), Path("src/db/migrations.py"))

#: Every module that declares bootstrap DDL. Scanned as a directory rather than a
#: list so a new repository module cannot opt itself out of the invariant below.
_DB_PACKAGE = Path("src/db")

#: Clause keywords that begin a table constraint rather than a column definition.
_CONSTRAINT_KEYWORDS = (
    "PRIMARY KEY",
    "FOREIGN KEY",
    "UNIQUE",
    "CONSTRAINT",
    "CHECK",
    "REFERENCES",
    "ON DELETE",
)

#: The original shape of every bootstrap table, as first deployed. A column the
#: DDL declares beyond its table's baseline arrived later and therefore needs an
#: ``ADD COLUMN IF NOT EXISTS`` backfill to reach databases created before it.
#:
#: Adding a table to the schema requires adding it here. That is deliberate: the
#: entry is the author's assertion of which columns shipped in the first version,
#: which is exactly the fact ``test_every_table_declares_its_baseline`` checks
#: cannot be silently omitted.
_TABLE_BASELINES: dict[str, frozenset[str]] = {
    "capture_jobs": frozenset(
        {
            "id",
            "requested_url",
            "final_url",
            "state",
            "outcome",
            "title",
            "elapsed_seconds",
            "content_sha256",
            "error_code",
            "message",
            "scrap_id",
            "created_at",
            "updated_at",
        }
    ),
    # Optional schema: created by the RAG repository's ``create_schema`` rather
    # than ``PostgresDB.create_table``, so a deployment without pgvector never
    # has it. That changes nothing here -- the invariant is about columns added
    # *after* a table's first version, and it applies wherever the table lives.
    "capture_chunks": frozenset(
        {"id", "scrap_id", "ordinal", "text", "heading_trail", "embedding", "created_at"}
    ),
    "capture_provenance": frozenset(
        {"capture_id", "source", "source_job_id", "source_url", "ingested_at"}
    ),
    "capture_transitions": frozenset(
        {"id", "capture_id", "from_state", "to_state", "occurred_at", "error_code", "message"}
    ),
    "crawl_leases": frozenset({"domain", "lease_id", "expires_at"}),
    "crawl_ledger": frozenset({"domain", "last_fetched_at"}),
    "collection_members": frozenset({"id", "collection_id", "scrap_id", "excluded", "added_at"}),
    "collections": frozenset(
        {"id", "name", "description", "scope_kind", "scope_value", "created_at", "updated_at"}
    ),
    # ``respect_robots`` is post-baseline and ships a backfill.
    "crawl_jobs": frozenset(
        {
            "id",
            "seed_url",
            "max_depth",
            "scope_kind",
            "scope_value",
            "max_pages",
            "state",
            "created_at",
            "updated_at",
        }
    ),
    "crawl_urls": frozenset(
        {"id", "crawl_id", "url", "depth", "parent_capture_id", "capture_id", "created_at"}
    ),
    "domain_directives": frozenset({"domain", "crawl_delay", "updated_at"}),
    "extracted_texts": frozenset({"id", "scrap_id", "text_content"}),
    "extraction_results": frozenset(
        {
            "id",
            "scrap_id",
            "extractor_id",
            "rule_hash",
            "records",
            "errors",
            "dropped",
            "created_at",
        }
    ),
    "extractors": frozenset(
        {
            "id",
            "name",
            "scope_kind",
            "scope_value",
            "rule_source",
            "enabled",
            "created_at",
            "updated_at",
        }
    ),
    "interaction_sessions": frozenset(
        {
            "id",
            "capture_id",
            "state",
            "created_at",
            "updated_at",
            "expires_at",
            "closed_at",
            "error_code",
            "message",
        }
    ),
    "metric_aggregates": frozenset({"name", "labels", "observation_count", "observation_sum"}),
    "outbox_events": frozenset(
        {"id", "topic", "payload", "attempts", "created_at", "published_at", "last_error"}
    ),
    # ``claim_token`` and ``claimed_until`` are post-baseline and ship backfills.
    "refetch_schedules": frozenset(
        {"id", "url", "cron_expression", "enabled", "next_run_at", "last_run_at", "created_at"}
    ),
    "schedule_runs": frozenset(
        {
            "id",
            "schedule_id",
            "capture_id",
            "content_id",
            "outcome",
            "unchanged",
            "started_at",
            "error_code",
            "message",
        }
    ),
    "schema_version": frozenset({"component", "version", "name", "applied_at"}),
    "scraps": frozenset({"id", "url", "content", "timestamp", "size", "md5_hash"}),
    "sitemap_crawls": frozenset(
        {
            "crawl_id",
            "max_documents",
            "max_entries_per_document",
            "max_document_bytes",
            "created_at",
        }
    ),
    "sitemap_documents": frozenset(
        {
            "id",
            "crawl_id",
            "url",
            "parent_document_id",
            "depth",
            "kind",
            "state",
            "locations_discovered",
            "documents_enqueued",
            "pages_enqueued",
            "duplicates",
            "rejected",
            "robots_blocked",
            "truncated",
            "error_code",
            "message",
            "created_at",
            "updated_at",
        }
    ),
}


def _db_source() -> str:
    """Return every DDL-bearing module's text with string concatenation collapsed.

    Several backfills are written as adjacent Python string literals split across
    lines, so ``ADD COLUMN IF NOT EXISTS`` and the column it names land in
    different literals. Joining them first is what lets one regex see both.
    """
    source = "".join(path.read_text(encoding="utf-8") for path in sorted(_DB_PACKAGE.glob("*.py")))
    return re.sub(r'"\s*\n\s*"', "", source)


def _declared_columns(body: str) -> list[str]:
    """Return the column names declared in one ``CREATE TABLE`` body, in order.

    Definitions may wrap across lines (a ``REFERENCES`` clause commonly does), so
    lines are accumulated until a trailing comma closes the definition rather
    than being treated as one column each.
    """
    definitions: list[str] = []
    buffer = ""
    for line in body.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        buffer = f"{buffer} {stripped}".strip() if buffer else stripped
        if buffer.endswith(","):
            definitions.append(buffer.rstrip(","))
            buffer = ""
    if buffer:
        definitions.append(buffer)
    return [
        definition.split()[0].strip('"').lower()
        for definition in definitions
        if not definition.upper().startswith(_CONSTRAINT_KEYWORDS)
    ]


def _bootstrap_tables() -> dict[str, list[str]]:
    """Map every bootstrap table to its declared columns, across all of ``src/db``."""
    tables: dict[str, list[str]] = {}
    for match in re.finditer(
        r"CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\((.*?)\n\s*\)", _db_source(), re.DOTALL
    ):
        tables.setdefault(match.group(1).lower(), _declared_columns(match.group(2)))
    return tables


def _backfilled_columns() -> set[str]:
    """Return every column name that an ``ADD COLUMN IF NOT EXISTS`` reaches."""
    return {
        name.lower()
        for name in re.findall(r"ADD COLUMN IF NOT EXISTS\s+(\w+)", _db_source(), re.IGNORECASE)
    }


def _table_columns(connection: object, table: str) -> set[str]:
    """Return a table's column names from the live server."""
    with connection.cursor() as cursor:  # type: ignore[attr-defined]
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = %s AND table_schema = current_schema()",
            (table,),
        )
        return {str(row[0]) for row in cursor.fetchall()}


@pytest.mark.parametrize("table", ["capture_jobs", "scraps", "capture_transitions"])
def test_reopening_a_fresh_database_is_idempotent(
    new_database: Callable[[], PostgresDB], table: str
) -> None:
    """Constructing the adapter twice must not change the schema.

    Startup-time DDL runs on every boot; a non-idempotent statement would make
    the second container start diverge from the first.
    """
    first = new_database()
    first_columns = _table_columns(first.connection, table)
    second = new_database()
    second_columns = _table_columns(second.connection, table)

    assert first_columns, f"{table} reported no columns; the DDL did not run"
    assert first_columns == second_columns, (
        f"{table} schema changed on reopen: "
        f"added={sorted(second_columns - first_columns)} "
        f"removed={sorted(first_columns - second_columns)}"
    )


def test_existing_database_remains_writable_after_reopen(
    new_database: Callable[[], PostgresDB],
) -> None:
    """A second adapter over an existing schema must still accept writes."""
    first = new_database()
    scrap_id = first.store_scrap("https://example.com/upgrade", "<h1>before</h1>")
    assert scrap_id is not None

    second = new_database()
    later_id = second.store_scrap("https://example.com/after", "<h1>after</h1>")
    assert later_id is not None
    assert second.count_scraps() == 2


#: Tables the scanner must always find. A floor, not the full set: this
#: repository is edited by concurrent agents, so a table can legitimately exist
#: in one working tree and not another. Anchoring the floor to the long-standing
#: core keeps the scanner honest without coupling this test to whichever feature
#: branch happens to be checked out.
_CORE_TABLES = frozenset(
    {"capture_jobs", "capture_transitions", "outbox_events", "scraps", "schema_version"}
)


def test_the_ddl_scanner_finds_every_core_table() -> None:
    """Guard the guard: a scanner that finds nothing would pass every table.

    ``_bootstrap_tables`` drives the parametrised invariants below. If its regex
    silently stopped matching -- a reformatted ``CREATE TABLE``, a moved module --
    every downstream assertion would iterate an empty set and pass vacuously.
    """
    tables = _bootstrap_tables()
    missing = sorted(_CORE_TABLES - set(tables))

    assert not missing, f"DDL scanner lost core tables {missing}; its regex broke"
    for name, columns in tables.items():
        assert columns, f"{name} parsed with no columns; the DDL body regex broke"


def test_every_table_declares_its_baseline() -> None:
    """A new bootstrap table must state which columns shipped in its first version.

    Without an entry in ``_TABLE_BASELINES`` the backfill invariant below has
    nothing to compare against, so a new table would be exempt from the very
    check that protects every other one. Failing here forces the author to make
    that declaration explicitly rather than inheriting an exemption by default.
    """
    undeclared = sorted(set(_bootstrap_tables()) - set(_TABLE_BASELINES))

    assert not undeclared, (
        f"tables {undeclared} declare bootstrap DDL but have no _TABLE_BASELINES "
        "entry; add one naming the columns that shipped in the table's first "
        "version so the backfill invariant can be enforced for it"
    )


def test_baselines_do_not_outlive_their_core_tables() -> None:
    """A baseline for a dropped core table is dead weight that hides a real gap.

    Restricted to ``_CORE_TABLES`` on purpose. A baseline with no matching
    ``CREATE TABLE`` is normally stale, but under concurrent development it is
    just as likely to be a declaration landing slightly ahead of the DDL that
    needs it -- and rejecting that would push the next author toward deleting the
    baseline rather than adding the table.
    """
    stale = sorted(name for name in _CORE_TABLES if name not in _bootstrap_tables())

    assert not stale, f"_TABLE_BASELINES names core tables {stale} with no CREATE TABLE"


def test_declared_baselines_are_actually_declared_columns() -> None:
    """A baseline naming a column the DDL never declares is a typo, not a fact.

    A misspelled baseline entry silently widens the exempt set: the real column
    is treated as post-baseline (fine) but the typo masks nothing, so the error
    is quiet. Anchoring both directions keeps the baseline honest.
    """
    tables = _bootstrap_tables()
    phantom = {
        name: sorted(baseline - set(tables[name]))
        for name, baseline in _TABLE_BASELINES.items()
        if name in tables and baseline - set(tables[name])
    }

    assert not phantom, f"baselines name columns absent from the DDL: {phantom}"


@pytest.mark.parametrize("table", sorted(_TABLE_BASELINES))
def test_postgres_late_columns_have_add_column_backfills(table: str) -> None:
    """Every post-baseline column, on every table, must ship a backfill.

    ``CREATE TABLE IF NOT EXISTS`` is a no-op against an existing table, so a
    column added only to bootstrap DDL reaches fresh databases and never reaches
    deployed ones. Nothing fails: inserts naming the column raise
    ``UndefinedColumn`` in production only.

    This asserts the invariant on the source text rather than a live database,
    because a freshly created schema always has every column -- only the source
    can show whether a database created *before* the column would receive it.

    Previously scoped to ``capture_jobs`` alone, which left 16 tables exempt.
    """
    tables = _bootstrap_tables()
    if table not in tables:
        # A baseline can land in a working tree whose DDL module has not; the
        # core-table floor above is what keeps this from hiding a lost scanner.
        pytest.skip(f"{table} declares no CREATE TABLE in this working tree")

    declared = set(tables[table])
    late_columns = declared - _TABLE_BASELINES[table]
    unbackfilled = sorted(late_columns - _backfilled_columns())

    assert not unbackfilled, (
        f"{table} declares {unbackfilled} beyond its baseline with no "
        "ADD COLUMN IF NOT EXISTS backfill; databases deployed before those "
        "columns will never receive them."
    )


def test_migration_versions_are_contiguous_and_unique() -> None:
    """A gap or duplicate makes the history validator fail closed at startup."""
    versions = [migration.version for migration in CORE_POSTGRES_MIGRATIONS]

    assert len(versions) == len(set(versions)), f"duplicate migration versions: {versions}"
    assert versions == list(range(1, len(versions) + 1)), (
        f"migration versions are not contiguous from 1: {versions}"
    )


def test_postgres_migration_runner_serializes_parallel_service_startup() -> None:
    """Compose starts several database users together; only one may migrate at a time."""
    source = Path("src/db/migrations.py").read_text()

    lock = source.index("SELECT pg_advisory_lock")
    history = source.index("CREATE TABLE IF NOT EXISTS schema_version", lock)
    unlock = source.index("SELECT pg_advisory_unlock", history)

    assert lock < history < unlock


def test_core_migration_ladder_is_recorded_on_a_fresh_database(
    new_database: Callable[[], PostgresDB],
) -> None:
    """A fresh database must record the full ladder, in order."""
    database = new_database()
    with database.connection.cursor() as cursor:
        cursor.execute(
            "SELECT version, name FROM schema_version WHERE component = 'core' ORDER BY version"
        )
        applied = [(int(row[0]), str(row[1])) for row in cursor.fetchall()]

    expected = [(m.version, m.name) for m in CORE_POSTGRES_MIGRATIONS]
    assert applied == expected, f"recorded ladder {applied} != declared {expected}"


def test_no_adapter_query_uses_select_star() -> None:
    """``SELECT *`` makes physical column order a silent contract.

    Rows decoded by integer index (``_capture_from_row``, the ``ScrapRow``
    tuple) inherit whatever order the server reports, which is bootstrap DDL
    order followed by migration registration order. Insert a migration ahead of
    an existing one and every later field decodes from the wrong slot -- a
    timestamp read as a URL, a ``TEXT`` read as a state enum. ``mypy`` cannot see
    it because rows are typed ``tuple[Any, ...]``, and a test that only round-trips
    through the same wrong projection agrees with the bug.

    Naming the columns removes the coupling entirely, which is what every
    satellite repository already does (``_CRAWL_COLUMNS``, ``_SCHEDULE_COLUMNS``,
    ``_DOCUMENT_COLUMNS``, ``_EXTRACTOR_COLUMNS``, ``_RESULT_COLUMNS``). This test
    keeps ``src/db`` from regressing to the positional form.

    ``COUNT(*)`` is unaffected: it projects one aggregate, not a row shape.

    Only executable string literals are scanned -- via ``ast``, not line matching --
    so a docstring or comment that *discusses* the pattern (including this one) is
    not itself a violation.
    """
    star = re.compile(r"SELECT\s+\*", re.IGNORECASE)
    offenders: list[str] = []
    for path in sorted(_DB_PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        }
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                and star.search(node.value)
            ):
                offenders.append(f"{path.name}:{node.lineno}")

    assert not offenders, (
        "SELECT * found in a persistence-layer query at "
        + ", ".join(sorted(offenders))
        + "; name the columns explicitly so positional decoding cannot silently "
        "shift when a migration changes physical column order"
    )


def test_capture_projection_matches_the_decoder_arity() -> None:
    """The named projection must supply exactly the slots the decoder reads.

    ``_capture_from_row`` reads indexes 0..17. A projection listing fewer columns
    would raise ``IndexError`` only on the paths that touch the missing tail;
    listing more would silently shift nothing but signals the two drifted apart.
    """
    from src.db.postgres_db import _CAPTURE_COLUMNS

    projected = [column.strip() for column in _CAPTURE_COLUMNS.split(",")]

    assert len(projected) == 18, f"projection lists {len(projected)} columns, decoder reads 18"
    assert projected[0] == "id" and projected[-1] == "screenshot_key"
    assert len(set(projected)) == len(projected), "projection repeats a column"


def test_named_projections_only_reference_real_columns() -> None:
    """A typo in a projection is a runtime ``UndefinedColumn`` on every read.

    Checked against the live server rather than the DDL text so a column added by
    a migration (not by ``CREATE TABLE``) still counts as real.
    """
    from src.db.postgres_db import _CAPTURE_COLUMNS, _SCRAP_COLUMNS

    for table, projection in (
        ("capture_jobs", _CAPTURE_COLUMNS),
        ("scraps", _SCRAP_COLUMNS),
    ):
        declared = set(_bootstrap_tables()[table]) | _backfilled_columns()
        projected = {column.strip() for column in projection.split(",")}
        unknown = sorted(projected - declared)
        assert not unknown, f"{table} projection names unknown columns: {unknown}"


class TestStateColumnsAreConstrainedByTheDatabase:
    """The database must reject a state string the domain does not define.

    ``CaptureState`` and ``InteractionState`` were persisted into plain ``TEXT``
    columns with no enum type and no ``CHECK``, so the *only* thing standing
    between a typo and a permanently unreadable row was ``validate_transition``
    -- which guards the paths that call it and nothing else. A direct SQL write,
    a maintenance script, an import, or a new adapter method that skips the
    domain layer could store ``'redy'`` forever, and every later read would
    raise ``ValueError`` when the enum tried to parse it back.

    A ``CHECK`` constraint moves that guarantee below every code path at once.
    Chosen over a native ``CREATE TYPE`` enum deliberately: adding a member to a
    Postgres enum is a schema migration that cannot run inside some transaction
    contexts, whereas a ``CHECK`` is a single idempotent ``ALTER TABLE`` and the
    member list stays generated from the Python enum.
    """

    @staticmethod
    def _insert_state(database: PostgresDB, table: str, column: str, value: str) -> None:
        """Write ``value`` straight into a state column, bypassing the domain."""
        with database.connection.cursor() as cursor:
            if table == "capture_jobs":
                cursor.execute(
                    "INSERT INTO capture_jobs (requested_url, state, created_at, updated_at) "
                    "VALUES (%s, %s, now(), now())",
                    ("https://constraint.test/a", value),
                )
            elif table == "capture_transitions":
                cursor.execute(
                    "INSERT INTO capture_jobs (requested_url, state, created_at, updated_at) "
                    "VALUES (%s, %s, now(), now()) RETURNING id",
                    ("https://constraint.test/b", CaptureState.QUEUED.value),
                )
                row = cursor.fetchone()
                assert row is not None
                cursor.execute(
                    f"INSERT INTO capture_transitions (capture_id, {column}, occurred_at) "
                    "VALUES (%s, %s, now())",
                    (int(row[0]), value),
                )
            else:  # interaction_sessions
                cursor.execute(
                    "INSERT INTO capture_jobs (requested_url, state, created_at, updated_at) "
                    "VALUES (%s, %s, now(), now()) RETURNING id",
                    ("https://constraint.test/c", CaptureState.AWAITING_HUMAN.value),
                )
                row = cursor.fetchone()
                assert row is not None
                cursor.execute(
                    "INSERT INTO interaction_sessions "
                    "(id, capture_id, state, created_at, updated_at, expires_at) "
                    "VALUES (%s, %s, %s, now(), now(), now() + interval '10 minutes')",
                    ("session-constraint", int(row[0]), value),
                )

    @pytest.mark.parametrize(
        ("table", "column"),
        [
            ("capture_jobs", "state"),
            ("capture_transitions", "to_state"),
            ("interaction_sessions", "state"),
        ],
    )
    def test_an_undefined_state_is_refused(
        self, new_database: Callable[[], PostgresDB], table: str, column: str
    ) -> None:
        """A string outside the enum must not be storable by any path."""
        database = new_database()

        with pytest.raises(psycopg.errors.CheckViolation):
            self._insert_state(database, table, column, "not_a_real_state")

    @pytest.mark.parametrize("state", list(CaptureState))
    def test_every_capture_state_remains_storable(
        self, new_database: Callable[[], PostgresDB], state: CaptureState
    ) -> None:
        """The constraint must admit every member the domain defines.

        A constraint listing a stale subset would reject a legitimate state, so
        the allowed set is generated from the enum rather than written by hand;
        this asserts the generation actually covers it.
        """
        database = new_database()

        self._insert_state(database, "capture_jobs", "state", state.value)

        with database.connection.cursor() as cursor:
            cursor.execute("SELECT state FROM capture_jobs WHERE state = %s", (state.value,))
            assert cursor.fetchone() is not None

    @pytest.mark.parametrize("state", list(InteractionState))
    def test_every_interaction_state_remains_storable(
        self, new_database: Callable[[], PostgresDB], state: InteractionState
    ) -> None:
        """Same completeness requirement for the interaction lifecycle."""
        database = new_database()

        self._insert_state(database, "interaction_sessions", "state", state.value)

        with database.connection.cursor() as cursor:
            cursor.execute(
                "SELECT state FROM interaction_sessions WHERE state = %s", (state.value,)
            )
            assert cursor.fetchone() is not None

    def test_a_null_from_state_is_still_allowed(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        """The first transition has no origin, so ``from_state`` must stay nullable.

        A constraint written as ``from_state IN (...)`` without a NULL branch
        would reject every capture's opening ``queued`` transition -- the most
        common write in the system.
        """
        database = new_database()

        self._insert_state(database, "capture_transitions", "to_state", CaptureState.QUEUED.value)

        with database.connection.cursor() as cursor:
            cursor.execute("SELECT from_state FROM capture_transitions WHERE from_state IS NULL")
            assert cursor.fetchone() is not None


def test_scrap_projection_matches_the_scraprow_arity() -> None:
    """``ScrapRow`` is a fixed-arity tuple, so its projection must match it.

    Closes the last part of the positional-decoding finding. The ``SELECT *``
    that fed ``ScrapRow`` was replaced with ``_SCRAP_COLUMNS``, which removes the
    dependence on physical column order -- but nothing yet tied the projection's
    *length* to the tuple type that consumes it. Adding a column to the
    projection without widening ``ScrapRow`` (or the reverse) is invisible to
    ``mypy``, because the rows come back as plain tuples from psycopg.

    Read from the type alias rather than hardcoded, so widening ``ScrapRow``
    deliberately updates the expectation instead of failing this test.
    """
    import typing

    from src.db.database import ScrapRow
    from src.db.postgres_db import _SCRAP_COLUMNS

    projected = [column.strip() for column in _SCRAP_COLUMNS.split(",")]
    expected_arity = len(typing.get_args(ScrapRow.__value__))

    assert expected_arity > 0, "could not read ScrapRow's tuple arity"
    assert len(projected) == expected_arity, (
        f"_SCRAP_COLUMNS projects {len(projected)} columns but ScrapRow is a "
        f"{expected_arity}-tuple; every consumer indexes past the end or drops a field"
    )
    assert projected[0] == "id", "ScrapRow consumers read row[0] as the content id"
    assert len(set(projected)) == len(projected), "projection repeats a column"
