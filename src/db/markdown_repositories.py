"""PostgreSQL persistence for extracted markdown.

Lives beside :class:`~src.db.postgres_db.PostgresDB` rather than inside it,
sharing the adapter's connection the way the extractor repositories do. The
column itself is created by migration 5, not here: bootstrap DDL stays
adapter-owned, and a repository that also creates its own column would give a
deployed database two sources of truth for one schema.

``markdown_content`` is nullable, and the distinction is load-bearing:

* ``NULL``  — never converted. A page captured before this feature, or one whose
  conversion failed. The backfill selects exactly these.
* ``''``    — converted, and the document genuinely had no prose (an empty shell
  or a pure-navigation page).

Collapsing the two would either re-convert finished rows forever or silently
skip pages that need attention.
"""

from __future__ import annotations

from typing import Any


class PostgresMarkdownRepository:
    """Read and write the markdown rendering of an extracted capture."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def get(self, content_id: int) -> str | None:
        """Return stored markdown, or ``None`` when it was never generated."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT markdown_content FROM extracted_texts WHERE scrap_id = %s",
                (content_id,),
            )
            row = cursor.fetchone()
        if row is None or row[0] is None:
            return None
        return str(row[0])

    def get_by_url(self, url: str) -> str | None:
        """Return markdown for the most recent capture of ``url``."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT et.markdown_content
                FROM extracted_texts AS et
                JOIN scraps AS s ON s.id = et.scrap_id
                WHERE s.url = %s
                ORDER BY s.timestamp DESC
                LIMIT 1
                """,
                (url,),
            )
            row = cursor.fetchone()
        if row is None or row[0] is None:
            return None
        return str(row[0])

    def store(self, content_id: int, markdown: str) -> None:
        """Attach markdown to an already-extracted capture.

        A no-op when the capture has no ``extracted_texts`` row yet: text is the
        contract and markdown the enrichment, so this must never create a row
        that claims an extraction happened.
        """
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                "UPDATE extracted_texts SET markdown_content = %s WHERE scrap_id = %s",
                (markdown, content_id),
            )

    def list_unconverted(self, limit: int) -> list[tuple[int, str]]:
        """Return ``(content_id, html)`` for captures still lacking markdown.

        Ordered by id so a backfill interrupted halfway resumes deterministically
        rather than revisiting rows it already converted.
        """
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT et.scrap_id, s.content
                FROM extracted_texts AS et
                JOIN scraps AS s ON s.id = et.scrap_id
                WHERE et.markdown_content IS NULL
                ORDER BY et.scrap_id
                LIMIT %s
                """,
                (limit,),
            )
            return [(int(row[0]), str(row[1])) for row in cursor.fetchall()]

    def count_unconverted(self) -> int:
        """Count captures whose markdown has never been generated."""
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM extracted_texts WHERE markdown_content IS NULL")
            row = cursor.fetchone()
        return int(row[0]) if row else 0


def build_markdown_repository(database: Any) -> PostgresMarkdownRepository:
    """Build a markdown repository over an adapter's existing connection."""
    return PostgresMarkdownRepository(database.connection)
