"""Provenance persistence for externally sourced captures.

Self-contained like the crawl, sitemap, and collection repositories: the table is
created lazily on first use over the request-scoped connection, so a deployment
gains it by using the ingest endpoint with no separate migration step to forget.

Kept out of the core capture schema deliberately. A capture row means "this
service rendered and validated this page"; a row here is the explicit,
queryable exception to that. Absence of a row is therefore meaningful — it is
what lets every existing surface keep reading ``capture_jobs`` unchanged while
still being able to ask whether a capture was policy-validated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class CaptureProvenance:
    """Where an externally sourced capture came from."""

    capture_id: int
    source: str
    source_job_id: str | None
    source_url: str
    ingested_at: datetime


class IngestProvenanceRepository:
    """External-capture provenance over an existing psycopg connection."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def create_schema(self) -> None:
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS capture_provenance (
                    capture_id INTEGER PRIMARY KEY
                        REFERENCES capture_jobs(id) ON DELETE CASCADE,
                    source TEXT NOT NULL,
                    source_job_id TEXT,
                    source_url TEXT NOT NULL,
                    ingested_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            # Idempotency key for webhook redelivery. Partial, because a manual
            # ingest without an upstream job id has nothing to deduplicate on and
            # must not collide with other such ingests of the same URL.
            cursor.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_capture_provenance_source_job
                ON capture_provenance(source, source_job_id, source_url)
                WHERE source_job_id IS NOT NULL
                """
            )

    def record(
        self,
        *,
        capture_id: int,
        source: str,
        source_job_id: str | None,
        source_url: str,
    ) -> None:
        """Mark ``capture_id`` as externally sourced (idempotent per capture)."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO capture_provenance
                    (capture_id, source, source_job_id, source_url, ingested_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (capture_id) DO NOTHING
                """,
                (capture_id, source, source_job_id, source_url, datetime.now(UTC)),
            )

    def find_capture(self, *, source: str, source_job_id: str, source_url: str) -> int | None:
        """Return the capture a previous delivery of this page created, if any."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT capture_id FROM capture_provenance
                WHERE source = %s AND source_job_id = %s AND source_url = %s
                """,
                (source, source_job_id, source_url),
            )
            row = cursor.fetchone()
        return int(row[0]) if row is not None else None

    def get(self, capture_id: int) -> CaptureProvenance | None:
        """Return provenance for ``capture_id``; ``None`` means a native capture."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT capture_id, source, source_job_id, source_url, ingested_at
                FROM capture_provenance WHERE capture_id = %s
                """,
                (capture_id,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return CaptureProvenance(
            capture_id=int(row[0]),
            source=str(row[1]),
            source_job_id=str(row[2]) if row[2] is not None else None,
            source_url=str(row[3]),
            ingested_at=row[4],
        )


def build_ingest_repository(database: Any) -> IngestProvenanceRepository:
    """Return the provenance repository for the adapter's connection."""
    return IngestProvenanceRepository(database.connection)


def ensure_ingest_schema(database: Any) -> None:
    """Create the provenance table for the adapter's connection (idempotent)."""
    build_ingest_repository(database).create_schema()
