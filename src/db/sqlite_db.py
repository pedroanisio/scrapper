# src/db/sqlite_db.py
import sqlite3
from datetime import datetime, timezone
from .database import IDatabase
from .base_db import BaseDB

class SQLiteDB(IDatabase, BaseDB):
    def __init__(self, db_name="scraped_data.db"):
        self.db_name = db_name
        self.connection = sqlite3.connect(self.db_name)
        self.create_table()

    def create_table(self):
        with self.connection:
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS scraps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT NOT NULL,
                    content TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    md5_hash TEXT NOT NULL,
                    UNIQUE(url, md5_hash)
                )
            """)

    def store_scrap(self, url, content):
        timestamp = datetime.now(timezone.utc).isoformat()
        size = len(content)
        md5_hash = self.generate_md5_hash(content)

        if self.is_md5_unique(md5_hash):
            with self.connection:
                try:
                    self.connection.execute("""
                        INSERT INTO scraps (url, content, timestamp, size, md5_hash)
                        VALUES (?, ?, ?, ?, ?)
                    """, (url, content, timestamp, size, md5_hash))
                except sqlite3.IntegrityError:
                    print(f"Record with URL {url} already exists.")
        else:
            print(f"Record with MD5 hash {md5_hash} already exists.")

    def is_md5_unique(self, md5_hash):
        with self.connection:
            cursor = self.connection.execute("SELECT 1 FROM scraps WHERE md5_hash = ?", (md5_hash,))
            return cursor.fetchone() is None

    def get_all_scraps(self, page: int, per_page: int):
        offset = (page - 1) * per_page
        with self.connection:
            cursor = self.connection.execute("SELECT * FROM scraps LIMIT ? OFFSET ?", (per_page, offset))
            return cursor.fetchall()

    def get_scrap_by_url(self, url, page: int, per_page: int):
        offset = (page - 1) * per_page
        with self.connection:
            cursor = self.connection.execute("SELECT * FROM scraps WHERE url = ? LIMIT ? OFFSET ?", (url, per_page, offset))
            return cursor.fetchall()

    def search_scrap_by_url(self, url, page: int, per_page: int):
        offset = (page - 1) * per_page
        like_url = f"%{url}%"
        with self.connection:
            cursor = self.connection.execute("SELECT * FROM scraps WHERE url LIKE ? LIMIT ? OFFSET ?", (like_url, per_page, offset))
            return cursor.fetchall()
