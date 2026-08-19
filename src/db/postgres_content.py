"""PostgreSQL content storage and retrieval operations."""

from datetime import UTC, datetime

from src.domain.capture_job import CaptureState

from .database import ContentRow, ScrapRow, ScrapSummaryRow
from .postgres_connection import PostgresConnectionMixin

#: Column order for ScrapRow tuples. Explicit projection prevents positional
#: decoders from following physical migration order.
_SCRAP_COLUMNS = "id, url, content, timestamp, size, md5_hash"


class PostgresContentMixin(PostgresConnectionMixin):
    """Persist captured HTML and extracted text."""

    def store_scrap(self, url: str, content: str) -> int | None:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    INSERT INTO scraps (url, content, timestamp, size, md5_hash)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (url, md5_hash) DO NOTHING
                    RETURNING id
                    """,
                (
                    url,
                    content,
                    datetime.now(UTC),
                    len(content),
                    self.generate_content_hash(content),
                ),
            )
            row = cursor.fetchone()
        return int(row[0]) if row else None

    def store_extracted_text(self, content_id: int, text_content: str) -> None:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute(
                """
                    INSERT INTO extracted_texts (scrap_id, text_content)
                    VALUES (%s, %s)
                    ON CONFLICT (scrap_id)
                    DO UPDATE SET text_content = excluded.text_content
                    """,
                (content_id, text_content),
            )

    def get_html_content(self, content_id: int) -> str | None:
        row = self._fetchone("SELECT content FROM scraps WHERE id = %s", (content_id,))
        return str(row[0]) if row else None

    def get_scrap_url(self, content_id: int) -> str | None:
        row = self._fetchone("SELECT url FROM scraps WHERE id = %s", (content_id,))
        return str(row[0]) if row else None

    def get_all_scraps(self, page: int, per_page: int) -> list[ScrapRow]:
        return self._fetchall(
            f"SELECT {_SCRAP_COLUMNS} FROM scraps ORDER BY id LIMIT %s OFFSET %s",
            (per_page, (page - 1) * per_page),
        )

    def get_scrap_by_url(self, url: str, page: int, per_page: int) -> list[ScrapRow]:
        return self._fetchall(
            f"SELECT {_SCRAP_COLUMNS} FROM scraps WHERE url = %s ORDER BY id LIMIT %s OFFSET %s",
            (url, per_page, (page - 1) * per_page),
        )

    def search_scrap_by_url(self, url: str, page: int, per_page: int) -> list[ScrapRow]:
        return self._fetchall(
            f"SELECT {_SCRAP_COLUMNS} FROM scraps WHERE url LIKE %s ORDER BY id LIMIT %s OFFSET %s",
            (f"%{url}%", per_page, (page - 1) * per_page),
        )

    def count_scraps(self, url_contains: str | None = None) -> int:
        if url_contains is None:
            row = self._fetchone("SELECT COUNT(*) FROM scraps", ())
        else:
            row = self._fetchone(
                "SELECT COUNT(*) FROM scraps WHERE url LIKE %s", (f"%{url_contains}%",)
            )
        return int(row[0]) if row else 0

    def count_extracted_texts(self) -> int:
        row = self._fetchone("SELECT COUNT(*) FROM extracted_texts", ())
        return int(row[0]) if row else 0

    def get_scrap_by_id(self, content_id: int) -> ScrapRow | None:
        row = self._fetchone(
            "SELECT id, url, content, timestamp, size, md5_hash FROM scraps WHERE id = %s",
            (content_id,),
        )
        return (row[0], row[1], row[2], row[3], row[4], row[5]) if row else None

    def delete_scrap(self, content_id: int) -> bool:
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute("DELETE FROM scraps WHERE id = %s", (content_id,))
            return cursor.rowcount > 0

    def list_scrap_summaries(
        self, page: int, per_page: int, url_contains: str | None = None
    ) -> list[ScrapSummaryRow]:
        query = """
            SELECT s.id, s.url, s.timestamp, s.size,
                   COALESCE(
                       cj.state,
                       CASE WHEN EXISTS (
                           SELECT 1 FROM extracted_texts AS et WHERE et.scrap_id = s.id
                       ) THEN 'ready' ELSE 'captured' END
                   )
            FROM scraps AS s
            LEFT JOIN capture_jobs AS cj ON cj.scrap_id = s.id
            {where}
            ORDER BY s.id DESC
            LIMIT %s OFFSET %s
            """
        offset = (page - 1) * per_page
        if url_contains is None:
            rows = self._fetchall(query.format(where=""), (per_page, offset))
        else:
            rows = self._fetchall(
                query.format(where="WHERE s.url LIKE %s"),
                (f"%{url_contains}%", per_page, offset),
            )
        return [(row[0], row[1], row[2], row[3], CaptureState(str(row[4]))) for row in rows]

    def get_text_content_by_url(self, url: str) -> str | None:
        row = self._fetchone(
            """
            SELECT et.text_content
            FROM scraps AS s
            JOIN extracted_texts AS et ON s.id = et.scrap_id
            WHERE s.url = %s
            ORDER BY s.id DESC
            LIMIT 1
            """,
            (url,),
        )
        return str(row[0]) if row else None

    def get_extracted_text(self, content_id: int) -> str | None:
        row = self._fetchone(
            "SELECT text_content FROM extracted_texts WHERE scrap_id = %s", (content_id,)
        )
        return str(row[0]) if row else None

    def list_all_content(self) -> list[ContentRow]:
        return self._fetchall("SELECT id, url, content FROM scraps ORDER BY id", ())

    def get_all_extracted_texts(self) -> list[ContentRow]:
        return self._fetchall(
            """
            SELECT et.scrap_id, s.url, et.text_content
            FROM extracted_texts AS et
            JOIN scraps AS s ON et.scrap_id = s.id
            ORDER BY et.scrap_id
            """,
            (),
        )
