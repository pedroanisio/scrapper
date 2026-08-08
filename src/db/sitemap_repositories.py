"""PostgreSQL persistence for bounded, recursively queued sitemap discovery."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from src.db.crawl_repositories import ensure_crawl_schema
from src.domain.sitemap import (
    SITEMAP_QUEUE_TOPIC,
    SitemapAdmissionReason,
    SitemapCrawlConfig,
    SitemapDocument,
    SitemapDocumentKind,
    SitemapDocumentMetrics,
    SitemapDocumentReservation,
    SitemapDocumentState,
    SitemapEvidence,
    sitemap_job_payload,
)

_DOCUMENT_COLUMNS = (
    "id, crawl_id, url, parent_document_id, depth, kind, state, "
    "locations_discovered, documents_enqueued, pages_enqueued, duplicates, "
    "rejected, robots_blocked, truncated, error_code, message, created_at, updated_at"
)


def build_sitemap_repository(database: Any) -> PostgresSitemapRepository:
    """Build the sitemap repository on an existing database connection."""
    return PostgresSitemapRepository(database.connection)


def ensure_sitemap_schema(database: Any) -> None:
    """Create the optional sitemap tables on first use."""
    ensure_crawl_schema(database)
    build_sitemap_repository(database).create_schema()


def sitemap_schema_exists(database: Any) -> bool:
    """Report whether the sitemap subsystem has been initialized."""
    with database.connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('sitemap_documents')")
        row = cursor.fetchone()
    return row is not None and row[0] is not None


class PostgresSitemapRepository:
    """Durable sitemap document frontier sharing Scrapper's PostgreSQL."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def create_schema(self) -> None:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS sitemap_crawls (
                    crawl_id INTEGER PRIMARY KEY
                        REFERENCES crawl_jobs(id) ON DELETE CASCADE,
                    max_documents INTEGER NOT NULL CHECK (max_documents > 0),
                    max_entries_per_document INTEGER NOT NULL
                        CHECK (max_entries_per_document > 0),
                    max_document_bytes INTEGER NOT NULL CHECK (max_document_bytes > 0),
                    created_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS sitemap_documents (
                    id SERIAL PRIMARY KEY,
                    crawl_id INTEGER NOT NULL
                        REFERENCES sitemap_crawls(crawl_id) ON DELETE CASCADE,
                    url TEXT NOT NULL,
                    parent_document_id INTEGER
                        REFERENCES sitemap_documents(id) ON DELETE SET NULL,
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
                """
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_sitemap_documents_state "
                "ON sitemap_documents(crawl_id, state)"
            )

    def configure_crawl(
        self,
        crawl_id: int,
        max_documents: int,
        max_entries_per_document: int,
        max_document_bytes: int,
    ) -> SitemapCrawlConfig:
        values = (max_documents, max_entries_per_document, max_document_bytes)
        if any(value < 1 for value in values):
            raise ValueError("Sitemap budgets must all be >= 1.")
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO sitemap_crawls (
                    crawl_id, max_documents, max_entries_per_document,
                    max_document_bytes, created_at
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (crawl_id) DO NOTHING
                """,
                (crawl_id, *values, datetime.now(UTC)),
            )
        config = self.get_config(crawl_id)
        if config is None:  # pragma: no cover - foreign key/connection failure raises first
            raise RuntimeError("Sitemap crawl configuration was not persisted.")
        return config

    def get_config(self, crawl_id: int) -> SitemapCrawlConfig | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT crawl_id, max_documents, max_entries_per_document, max_document_bytes
                FROM sitemap_crawls WHERE crawl_id = %s
                """,
                (crawl_id,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return SitemapCrawlConfig(
            crawl_id=int(row[0]),
            max_documents=int(row[1]),
            max_entries_per_document=int(row[2]),
            max_document_bytes=int(row[3]),
        )

    def reserve_document(
        self,
        crawl_id: int,
        url: str,
        parent_document_id: int | None,
        depth: int,
    ) -> SitemapDocumentReservation:
        """Uniquely admit a document and its queue event in one transaction."""
        now = datetime.now(UTC)
        document_id: int | None = None
        reason = SitemapAdmissionReason.ADMITTED
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT max_documents FROM sitemap_crawls WHERE crawl_id = %s FOR UPDATE",
                (crawl_id,),
            )
            config = cursor.fetchone()
            if config is None:
                raise ValueError("Sitemap crawl is not configured.")
            cursor.execute(
                f"SELECT {_DOCUMENT_COLUMNS} FROM sitemap_documents "
                "WHERE crawl_id = %s AND url = %s",
                (crawl_id, url),
            )
            existing = cursor.fetchone()
            if existing is not None:
                return SitemapDocumentReservation(
                    SitemapAdmissionReason.DUPLICATE, _document_from_row(existing)
                )
            cursor.execute(
                "SELECT COUNT(*) FROM sitemap_documents WHERE crawl_id = %s", (crawl_id,)
            )
            count = cursor.fetchone()
            assert count is not None
            if int(count[0]) >= int(config[0]):
                return SitemapDocumentReservation(SitemapAdmissionReason.LIMIT_REACHED, None)
            cursor.execute(
                """
                INSERT INTO sitemap_documents (
                    crawl_id, url, parent_document_id, depth, state, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    crawl_id,
                    url,
                    parent_document_id,
                    depth,
                    SitemapDocumentState.QUEUED.value,
                    now,
                    now,
                ),
            )
            document_row = cursor.fetchone()
            assert document_row is not None
            document_id = int(document_row[0])
            cursor.execute(
                """
                INSERT INTO outbox_events (topic, payload, created_at)
                VALUES (%s, '', %s) RETURNING id
                """,
                (SITEMAP_QUEUE_TOPIC, now),
            )
            event_row = cursor.fetchone()
            assert event_row is not None
            event_id = int(event_row[0])
            cursor.execute(
                "UPDATE outbox_events SET payload = %s WHERE id = %s",
                (
                    sitemap_job_payload(
                        event_id=event_id,
                        document_id=document_id,
                        crawl_id=crawl_id,
                        url=url,
                    ),
                    event_id,
                ),
            )
        document = self.get_document(document_id)
        assert document is not None
        return SitemapDocumentReservation(reason, document)

    def get_document(self, document_id: int) -> SitemapDocument | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {_DOCUMENT_COLUMNS} FROM sitemap_documents WHERE id = %s",
                (document_id,),
            )
            row = cursor.fetchone()
        return None if row is None else _document_from_row(row)

    def claim_document(self, document_id: int) -> SitemapDocument | None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE sitemap_documents SET state = %s, updated_at = %s
                WHERE id = %s AND state = %s RETURNING id
                """,
                (
                    SitemapDocumentState.PROCESSING.value,
                    datetime.now(UTC),
                    document_id,
                    SitemapDocumentState.QUEUED.value,
                ),
            )
            row = cursor.fetchone()
        return None if row is None else self.get_document(int(row[0]))

    def complete_document(
        self,
        document_id: int,
        *,
        kind: SitemapDocumentKind,
        metrics: SitemapDocumentMetrics,
    ) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE sitemap_documents SET
                    kind = %s, state = %s, locations_discovered = %s,
                    documents_enqueued = %s, pages_enqueued = %s,
                    duplicates = %s, rejected = %s, robots_blocked = %s,
                    truncated = %s, error_code = NULL, message = NULL, updated_at = %s
                WHERE id = %s AND state = %s
                """,
                (
                    kind.value,
                    SitemapDocumentState.COMPLETED.value,
                    metrics.locations_discovered,
                    metrics.documents_enqueued,
                    metrics.pages_enqueued,
                    metrics.duplicates,
                    metrics.rejected,
                    metrics.robots_blocked,
                    metrics.truncated,
                    datetime.now(UTC),
                    document_id,
                    SitemapDocumentState.PROCESSING.value,
                ),
            )

    def fail_document(self, document_id: int, *, error_code: str, message: str) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE sitemap_documents SET state = %s, error_code = %s,
                    message = %s, updated_at = %s
                WHERE id = %s AND state = %s
                """,
                (
                    SitemapDocumentState.FAILED.value,
                    error_code,
                    message,
                    datetime.now(UTC),
                    document_id,
                    SitemapDocumentState.PROCESSING.value,
                ),
            )

    def has_unfinished_documents(self, crawl_id: int) -> bool:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT 1 FROM sitemap_documents
                WHERE crawl_id = %s AND state IN (%s, %s) LIMIT 1
                """,
                (
                    crawl_id,
                    SitemapDocumentState.QUEUED.value,
                    SitemapDocumentState.PROCESSING.value,
                ),
            )
            return cursor.fetchone() is not None

    def list_documents(self, crawl_id: int, page: int, per_page: int) -> list[SitemapDocument]:
        with self.connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {_DOCUMENT_COLUMNS} FROM sitemap_documents "
                "WHERE crawl_id = %s ORDER BY id LIMIT %s OFFSET %s",
                (crawl_id, per_page, (page - 1) * per_page),
            )
            rows = cursor.fetchall()
        return [_document_from_row(row) for row in rows]

    def get_evidence(self, crawl_id: int) -> SitemapEvidence:
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT state, COUNT(*) FROM sitemap_documents WHERE crawl_id = %s GROUP BY state",
                (crawl_id,),
            )
            state_counts = {str(row[0]): int(row[1]) for row in cursor.fetchall()}
            cursor.execute(
                "SELECT kind, COUNT(*) FROM sitemap_documents "
                "WHERE crawl_id = %s AND kind IS NOT NULL GROUP BY kind",
                (crawl_id,),
            )
            kind_counts = {str(row[0]): int(row[1]) for row in cursor.fetchall()}
            cursor.execute(
                """
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN kind = %s THEN locations_discovered ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN kind = %s THEN locations_discovered ELSE 0 END), 0),
                    COALESCE(SUM(documents_enqueued), 0),
                    COALESCE(SUM(pages_enqueued), 0),
                    COALESCE(SUM(duplicates), 0),
                    COALESCE(SUM(rejected), 0),
                    COALESCE(SUM(robots_blocked), 0),
                    COALESCE(SUM(CASE WHEN truncated THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN state = %s THEN 1 ELSE 0 END), 0)
                FROM sitemap_documents WHERE crawl_id = %s
                """,
                (
                    SitemapDocumentKind.SITEMAP_INDEX.value,
                    SitemapDocumentKind.URL_SET.value,
                    SitemapDocumentState.FAILED.value,
                    crawl_id,
                ),
            )
            totals = cursor.fetchone()
        assert totals is not None
        return SitemapEvidence(
            documents_total=int(totals[0]),
            state_counts=state_counts,
            kind_counts=kind_counts,
            document_urls_discovered=int(totals[1]),
            page_urls_discovered=int(totals[2]),
            documents_enqueued=int(totals[3]),
            pages_enqueued=int(totals[4]),
            duplicates=int(totals[5]),
            rejected=int(totals[6]),
            robots_blocked=int(totals[7]),
            truncated_documents=int(totals[8]),
            errors=int(totals[9]),
        )


def _document_from_row(row: tuple[Any, ...]) -> SitemapDocument:
    return SitemapDocument(
        id=int(row[0]),
        crawl_id=int(row[1]),
        url=str(row[2]),
        parent_document_id=None if row[3] is None else int(row[3]),
        depth=int(row[4]),
        kind=None if row[5] is None else SitemapDocumentKind(str(row[5])),
        state=SitemapDocumentState(str(row[6])),
        locations_discovered=int(row[7]),
        documents_enqueued=int(row[8]),
        pages_enqueued=int(row[9]),
        duplicates=int(row[10]),
        rejected=int(row[11]),
        robots_blocked=int(row[12]),
        truncated=bool(row[13]),
        error_code=None if row[14] is None else str(row[14]),
        message=None if row[15] is None else str(row[15]),
        created_at=row[16],
        updated_at=row[17],
    )
