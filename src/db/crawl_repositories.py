"""PostgreSQL persistence for depth-bounded crawls.

Kept out of the core adapters for the same reason as the scheduler: a crawl is
a self-contained subsystem, so a deployment that never crawls carries none of
its schema or behavior, and the ``IDatabase`` protocol, both adapters, and the
schema/protocol parity suites stay untouched.

This module owns two tables:

* ``crawl_jobs`` — one row per crawl: seed, depth budget, scope, page cap, and
  lifecycle state.
* ``crawl_urls`` — the durable *frontier*. ``UNIQUE(crawl_id, url)`` is the
  deduplication primitive that makes the crawl finite: a URL is admitted to a
  crawl at most once, so expansion cannot loop. It also carries lineage (depth,
  parent capture) and links each admitted URL to the ordinary ``capture_jobs``
  row that renders it.

Children are *not* enqueued here. A discovered URL is first reserved in
``crawl_urls`` (winning the dedup race) and only then handed to the core
``enqueue_capture`` boundary, so every crawl child flows through the same
durable queue, politeness gate, and extraction pipeline as a plain capture.
The reserve-then-enqueue pair is two statements, not one transaction: a crash
between them abandons a single discovered URL (its frontier row keeps
``capture_id = NULL`` and is never retried) rather than risking a double
enqueue. For best-effort discovery that trade is deliberate; the dedup
invariant — never enqueue a URL twice — is the one that must hold, and it does.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from src.domain.capture_job import CaptureState
from src.domain.crawl_job import CrawlJob, CrawlState, validate_crawl_transition
from src.domain.scoping import ScopeKind, UrlScope

# A capture that has settled will never grow the frontier again. READY has
# finished extraction (the only trigger for expansion) and FAILED never
# rendered. Every other state — including AWAITING_HUMAN, which an operator can
# still resolve into CAPTURED — leaves work outstanding.
_SETTLED_CAPTURE_STATES: tuple[str, ...] = (
    CaptureState.READY.value,
    CaptureState.FAILED.value,
)

_CRAWL_COLUMNS = (
    "id, seed_url, max_depth, scope_kind, scope_value, max_pages, "
    "state, created_at, updated_at, respect_robots"
)


@dataclass(frozen=True)
class CrawlFrontier:
    """Where a captured page sits inside its crawl."""

    crawl_id: int
    depth: int


@dataclass(frozen=True)
class CrawlCaptureRow:
    """One admitted crawl URL joined to the capture that renders it."""

    url: str
    depth: int
    parent_capture_id: int | None
    capture_id: int | None
    capture_state: str | None


def _scope_from(kind: str, value: str) -> UrlScope:
    return UrlScope(ScopeKind(kind), value)


def _crawl_from_row(row: tuple[Any, ...]) -> CrawlJob:
    return CrawlJob(
        id=int(row[0]),
        seed_url=str(row[1]),
        max_depth=int(row[2]),
        scope=_scope_from(str(row[3]), str(row[4])),
        max_pages=int(row[5]),
        state=CrawlState(str(row[6])),
        created_at=str(row[7]),
        updated_at=str(row[8]),
        respect_robots=bool(row[9]),
    )


def build_crawl_repository(database: Any) -> PostgresCrawlRepository:
    """Return the crawl repository for the adapter's connection."""
    return PostgresCrawlRepository(database.connection)


def ensure_crawl_schema(database: Any) -> None:
    """Create the crawl tables for the adapter's connection (idempotent)."""
    build_crawl_repository(database).create_schema()


def crawl_schema_exists(database: Any) -> bool:
    """Report whether crawl tables exist, without creating them.

    The extraction worker's expansion hook runs for *every* capture. Gating on
    this keeps that hook a cheap no-op — and creates no empty crawl tables — in
    deployments (or before the first crawl) where nothing is being crawled.
    """
    connection = database.connection
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('crawl_urls')")
        row = cursor.fetchone()
    return row is not None and row[0] is not None


class PostgresCrawlRepository:
    """Crawl persistence over an existing psycopg connection."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def create_schema(self) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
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
                    updated_at TIMESTAMPTZ NOT NULL,
                    respect_robots BOOLEAN NOT NULL DEFAULT TRUE
                )
                """
            )
            cursor.execute(
                "ALTER TABLE crawl_jobs ADD COLUMN IF NOT EXISTS "
                "respect_robots BOOLEAN NOT NULL DEFAULT TRUE"
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS crawl_urls (
                    id SERIAL PRIMARY KEY,
                    crawl_id INTEGER NOT NULL
                        REFERENCES crawl_jobs(id) ON DELETE CASCADE,
                    url TEXT NOT NULL,
                    depth INTEGER NOT NULL,
                    parent_capture_id INTEGER
                        REFERENCES capture_jobs(id) ON DELETE SET NULL,
                    capture_id INTEGER
                        REFERENCES capture_jobs(id) ON DELETE SET NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    UNIQUE(crawl_id, url)
                )
                """
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_crawl_urls_capture ON crawl_urls(capture_id)"
            )

    def add(
        self,
        *,
        seed_url: str,
        max_depth: int,
        scope: UrlScope,
        max_pages: int,
        respect_robots: bool = True,
    ) -> CrawlJob:
        now = datetime.now(UTC)
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO crawl_jobs
                    (seed_url, max_depth, scope_kind, scope_value, max_pages,
                     state, created_at, updated_at, respect_robots)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    seed_url,
                    max_depth,
                    scope.kind.value,
                    scope.value,
                    max_pages,
                    CrawlState.RUNNING.value,
                    now,
                    now,
                    respect_robots,
                ),
            )
            row = cursor.fetchone()
        assert row is not None
        stored = self.get(int(row[0]))
        assert stored is not None
        return stored

    def get(self, crawl_id: int) -> CrawlJob | None:
        with self.connection.cursor() as cursor:
            cursor.execute(f"SELECT {_CRAWL_COLUMNS} FROM crawl_jobs WHERE id = %s", (crawl_id,))
            row = cursor.fetchone()
        return None if row is None else _crawl_from_row(_stringify_timestamps(row))

    def list_all(self) -> list[CrawlJob]:
        with self.connection.cursor() as cursor:
            cursor.execute(f"SELECT {_CRAWL_COLUMNS} FROM crawl_jobs ORDER BY id DESC")
            rows = cursor.fetchall()
        return [_crawl_from_row(_stringify_timestamps(row)) for row in rows]

    def set_state(self, crawl_id: int, state: CrawlState) -> CrawlJob | None:
        current = self.get(crawl_id)
        if current is None:
            return None
        validate_crawl_transition(current.state, state)
        with self.connection.cursor() as cursor:
            cursor.execute(
                "UPDATE crawl_jobs SET state = %s, updated_at = %s WHERE id = %s",
                (state.value, datetime.now(UTC), crawl_id),
            )
        return self.get(crawl_id)

    def reserve_url(
        self, crawl_id: int, url: str, depth: int, parent_capture_id: int | None
    ) -> int | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO crawl_urls (crawl_id, url, depth, parent_capture_id, created_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (crawl_id, url) DO NOTHING
                RETURNING id
                """,
                (crawl_id, url, depth, parent_capture_id, datetime.now(UTC)),
            )
            row = cursor.fetchone()
        return None if row is None else int(row[0])

    def attach_capture(self, frontier_id: int, capture_id: int) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "UPDATE crawl_urls SET capture_id = %s WHERE id = %s", (capture_id, frontier_id)
            )

    def count_urls(self, crawl_id: int) -> int:
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM crawl_urls WHERE crawl_id = %s", (crawl_id,))
            row = cursor.fetchone()
        assert row is not None
        return int(row[0])

    def get_frontier_for_capture(self, capture_id: int) -> CrawlFrontier | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT crawl_id, depth FROM crawl_urls WHERE capture_id = %s", (capture_id,)
            )
            row = cursor.fetchone()
        return None if row is None else CrawlFrontier(crawl_id=int(row[0]), depth=int(row[1]))

    def frontier_is_exhausted(self, crawl_id: int, max_depth: int, max_pages: int) -> bool:
        """Report whether a crawl ran out of *budget* rather than out of links.

        True when the page cap is full, or when the crawl expanded as far as its
        depth budget allows: it admitted a URL at ``max_depth`` and every URL
        below that depth has settled, so each already had its one expansion (a
        page expands once, off text extraction).

        Both halves are load-bearing, because two very different crawls end up
        with only settled URLs:

        * Crawl #4 (java.com) reached depth 2 of 2 with 81 READY URLs. Eight sit
          below the budget, already expanded into 73 children — finished. Asking
          merely whether URLs *sit* below the budget misreports this as stalled.
        * Crawl #2's seed returned an interstitial with no links, so it never got
          past depth 0. Nothing was refused by the budget; discovery simply
          failed, and that is a genuine stall worth a red banner.

        Reaching ``max_depth`` is what separates them. A ``max_depth == 0`` crawl
        captures only the seed, so admitting it is already reaching the budget.
        """
        if self.count_urls(crawl_id) >= max_pages:
            return True
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM crawl_urls WHERE crawl_id = %s AND depth >= %s LIMIT 1",
                (crawl_id, max_depth),
            )
            if cursor.fetchone() is None:
                return False  # never reached the budget: links ran out, not depth
            cursor.execute(
                """
                SELECT 1
                FROM crawl_urls AS u
                LEFT JOIN capture_jobs AS c ON c.id = u.capture_id
                WHERE u.crawl_id = %s
                  AND u.depth < %s
                  AND (c.state IS NULL OR c.state <> ALL(%s))
                LIMIT 1
                """,
                (crawl_id, max_depth, list(_SETTLED_CAPTURE_STATES)),
            )
            return cursor.fetchone() is None

    def list_blocked_captures(self, crawl_id: int, limit: int = 20) -> list[CrawlCaptureRow]:
        """Return this crawl's captures parked on an anti-bot challenge.

        The crawl page tells the operator to resolve the challenge, so it has to
        name the captures: without them the banner states a required action and
        withholds the means to take it.
        """
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT u.url, u.depth, u.parent_capture_id, u.capture_id, c.state
                FROM crawl_urls AS u
                JOIN capture_jobs AS c ON c.id = u.capture_id
                WHERE u.crawl_id = %s AND c.state = %s
                ORDER BY u.depth, u.id
                LIMIT %s
                """,
                (crawl_id, CaptureState.AWAITING_HUMAN.value, limit),
            )
            rows = cursor.fetchall()
        return [_capture_row(row) for row in rows]

    def awaiting_human_counts(self) -> dict[int, int]:
        """Return parked-capture counts for every crawl that has any.

        Crawls whose captures are all progressing are absent rather than
        present with a zero, so the caller can treat the mapping as the set of
        crawls needing an operator. One aggregate serves a whole index page;
        asking per crawl would be an N+1 on the crawl list.
        """
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT u.crawl_id, COUNT(*)
                FROM crawl_urls AS u
                JOIN capture_jobs AS c ON c.id = u.capture_id
                WHERE c.state = %s
                GROUP BY u.crawl_id
                """,
                (CaptureState.AWAITING_HUMAN.value,),
            )
            rows = cursor.fetchall()
        return {int(row[0]): int(row[1]) for row in rows}

    def has_unfinished_work(self, crawl_id: int) -> bool:
        """Report whether any admitted URL in this crawl can still do something.

        A frontier row is outstanding when it has no capture yet (reserved but
        never enqueued), when its capture has not settled, or when its capture
        is parked on a challenge — ``AWAITING_HUMAN`` transitions to
        ``CAPTURED``, so an operator can still resume it and grow the frontier.
        Only ``READY`` and ``FAILED`` are final for the purpose of completion.
        """
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT 1
                FROM crawl_urls AS u
                LEFT JOIN capture_jobs AS c ON c.id = u.capture_id
                WHERE u.crawl_id = %s
                  AND (c.state IS NULL OR c.state <> ALL(%s))
                LIMIT 1
                """,
                (crawl_id, list(_SETTLED_CAPTURE_STATES)),
            )
            return cursor.fetchone() is not None

    def list_captures(self, crawl_id: int, page: int, per_page: int) -> list[CrawlCaptureRow]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT u.url, u.depth, u.parent_capture_id, u.capture_id, c.state
                FROM crawl_urls AS u
                LEFT JOIN capture_jobs AS c ON c.id = u.capture_id
                WHERE u.crawl_id = %s
                ORDER BY u.depth, u.id
                LIMIT %s OFFSET %s
                """,
                (crawl_id, per_page, (page - 1) * per_page),
            )
            rows = cursor.fetchall()
        return [_capture_row(row) for row in rows]

    def state_counts(self, crawl_id: int) -> dict[str, int]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.state, COUNT(*)
                FROM crawl_urls AS u
                LEFT JOIN capture_jobs AS c ON c.id = u.capture_id
                WHERE u.crawl_id = %s
                GROUP BY c.state
                """,
                (crawl_id,),
            )
            rows = cursor.fetchall()
        return {(str(row[0]) if row[0] is not None else "unlinked"): int(row[1]) for row in rows}


def _capture_row(row: tuple[Any, ...]) -> CrawlCaptureRow:
    return CrawlCaptureRow(
        url=str(row[0]),
        depth=int(row[1]),
        parent_capture_id=None if row[2] is None else int(row[2]),
        capture_id=None if row[3] is None else int(row[3]),
        capture_state=None if row[4] is None else str(row[4]),
    )


def _stringify_timestamps(row: tuple[Any, ...]) -> tuple[Any, ...]:
    """Render Postgres ``TIMESTAMPTZ`` values as ISO strings for the row mapper.

    ``CrawlJob`` stores timestamps as ``datetime | str``; the adapter
    already yields ISO strings, so normalizing here keeps both adapters'
    round-tripped values identical.
    """
    values = list(row)
    for index in (7, 8):  # created_at, updated_at
        if isinstance(values[index], datetime):
            values[index] = values[index].astimezone(UTC).isoformat()
    return tuple(values)
