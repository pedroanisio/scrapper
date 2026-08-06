import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from .base_db import BaseDB
from .database import ContentRow, IDatabase, ScrapRow, ScrapSummaryRow


class SQLiteDB(IDatabase, BaseDB):
    """SQLite persistence adapter for local and single-process deployments."""

    def __init__(self, db_name: str | Path = "scraped_data.db") -> None:
        self.db_name = Path(db_name)
        # API handlers run sync DB calls in a threadpool, so the connection must
        # be usable off its creation thread. Safe only when the sqlite3 module is
        # built serialized (threadsafety == 3, the CPython default).
        self.connection = sqlite3.connect(
            self.db_name, check_same_thread=sqlite3.threadsafety != 3
        )
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.create_table()

    def create_table(self) -> None:
        with self.connection:
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS scraps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT NOT NULL,
                    content TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    md5_hash TEXT NOT NULL,
                    UNIQUE(url, md5_hash)
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS extracted_texts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scrap_id INTEGER NOT NULL UNIQUE
                        REFERENCES scraps(id) ON DELETE CASCADE,
                    text_content TEXT NOT NULL
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS extractors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    scope_kind TEXT NOT NULL,
                    scope_value TEXT NOT NULL,
                    rule_source TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS extraction_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scrap_id INTEGER NOT NULL
                        REFERENCES scraps(id) ON DELETE CASCADE,
                    extractor_id INTEGER NOT NULL
                        REFERENCES extractors(id) ON DELETE CASCADE,
                    rule_hash TEXT NOT NULL,
                    records TEXT,
                    errors TEXT NOT NULL,
                    dropped INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(scrap_id, extractor_id)
                )
                """
            )

    def store_scrap(self, url: str, content: str) -> int | None:
        try:
            with self.connection:
                cursor = self.connection.execute(
                    """
                    INSERT INTO scraps (url, content, timestamp, size, md5_hash)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        url,
                        content,
                        datetime.now(UTC).isoformat(),
                        len(content),
                        self.generate_content_hash(content),
                    ),
                )
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            return None

    def store_extracted_text(self, content_id: int, text_content: str) -> None:
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO extracted_texts (scrap_id, text_content)
                VALUES (?, ?)
                ON CONFLICT(scrap_id) DO UPDATE SET text_content = excluded.text_content
                """,
                (content_id, text_content),
            )

    def _scalar(self, query: str, parameters: tuple[object, ...]) -> object | None:
        row = self.connection.execute(query, parameters).fetchone()
        return row[0] if row else None

    def get_html_content(self, content_id: int) -> str | None:
        result = self._scalar("SELECT content FROM scraps WHERE id = ?", (content_id,))
        return str(result) if result is not None else None

    def get_scrap_url(self, content_id: int) -> str | None:
        result = self._scalar("SELECT url FROM scraps WHERE id = ?", (content_id,))
        return str(result) if result is not None else None

    def get_all_scraps(self, page: int, per_page: int) -> list[ScrapRow]:
        offset = (page - 1) * per_page
        return self.connection.execute(
            "SELECT * FROM scraps ORDER BY id LIMIT ? OFFSET ?", (per_page, offset)
        ).fetchall()

    def get_scrap_by_url(self, url: str, page: int, per_page: int) -> list[ScrapRow]:
        offset = (page - 1) * per_page
        return self.connection.execute(
            "SELECT * FROM scraps WHERE url = ? ORDER BY id LIMIT ? OFFSET ?",
            (url, per_page, offset),
        ).fetchall()

    def search_scrap_by_url(self, url: str, page: int, per_page: int) -> list[ScrapRow]:
        offset = (page - 1) * per_page
        return self.connection.execute(
            "SELECT * FROM scraps WHERE url LIKE ? ORDER BY id LIMIT ? OFFSET ?",
            (f"%{url}%", per_page, offset),
        ).fetchall()

    def count_scraps(self, url_contains: str | None = None) -> int:
        if url_contains is None:
            result = self._scalar("SELECT COUNT(*) FROM scraps", ())
        else:
            result = self._scalar(
                "SELECT COUNT(*) FROM scraps WHERE url LIKE ?", (f"%{url_contains}%",)
            )
        return cast(int, result or 0)

    def count_extracted_texts(self) -> int:
        result = self._scalar("SELECT COUNT(*) FROM extracted_texts", ())
        return cast(int, result or 0)

    def get_scrap_by_id(self, content_id: int) -> ScrapRow | None:
        row = self.connection.execute(
            "SELECT id, url, content, timestamp, size, md5_hash FROM scraps WHERE id = ?",
            (content_id,),
        ).fetchone()
        return cast(ScrapRow, row) if row else None

    def delete_scrap(self, content_id: int) -> bool:
        with self.connection:
            cursor = self.connection.execute("DELETE FROM scraps WHERE id = ?", (content_id,))
        return cursor.rowcount > 0

    def list_scrap_summaries(
        self, page: int, per_page: int, url_contains: str | None = None
    ) -> list[ScrapSummaryRow]:
        query = """
            SELECT s.id, s.url, s.timestamp, s.size,
                   EXISTS (SELECT 1 FROM extracted_texts AS et WHERE et.scrap_id = s.id)
            FROM scraps AS s
            {where}
            ORDER BY s.id DESC
            LIMIT ? OFFSET ?
            """
        offset = (page - 1) * per_page
        if url_contains is None:
            rows = self.connection.execute(query.format(where=""), (per_page, offset)).fetchall()
        else:
            rows = self.connection.execute(
                query.format(where="WHERE s.url LIKE ?"),
                (f"%{url_contains}%", per_page, offset),
            ).fetchall()
        return [(row[0], row[1], row[2], row[3], bool(row[4])) for row in rows]

    def get_text_content_by_url(self, url: str) -> str | None:
        result = self._scalar(
            """
            SELECT et.text_content
            FROM scraps AS s
            JOIN extracted_texts AS et ON s.id = et.scrap_id
            WHERE s.url = ?
            ORDER BY s.id DESC
            LIMIT 1
            """,
            (url,),
        )
        return str(result) if result is not None else None

    def get_extracted_text(self, content_id: int) -> str | None:
        result = self._scalar(
            "SELECT text_content FROM extracted_texts WHERE scrap_id = ?", (content_id,)
        )
        return str(result) if result is not None else None

    def list_all_content(self) -> list[ContentRow]:
        return self.connection.execute("SELECT id, url, content FROM scraps ORDER BY id").fetchall()

    def get_all_extracted_texts(self) -> list[ContentRow]:
        return self.connection.execute(
            """
            SELECT et.scrap_id, s.url, et.text_content
            FROM extracted_texts AS et
            JOIN scraps AS s ON et.scrap_id = s.id
            ORDER BY et.scrap_id
            """
        ).fetchall()

    def close(self) -> None:
        self.connection.close()
