import sqlite3
from datetime import datetime, timezone
from .database import IDatabase
from .base_db import BaseDB

class SQLiteDB(IDatabase, BaseDB):
    """
    Class to interact with a SQLite database for storing and retrieving scraped data.

    Attributes:
        db_name (str): Name of the SQLite database file.
        connection (sqlite3.Connection): SQLite database connection.
    """

    def __init__(self, db_name="scraped_data.db"):
        """
        Initialize the SQLiteDB with the database file name.

        Args:
            db_name (str): Name of the SQLite database file.
        """
        self.db_name = db_name
        self.connection = sqlite3.connect(self.db_name)
        self.create_table()

    def create_table(self):
        """
        Create the table for storing scraped data if it does not exist.
        """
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
        """
        Store the scraped content in the database.

        Args:
            url (str): The URL of the scraped page.
            content (str): The content of the scraped page.
        """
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
        """
        Check if the MD5 hash is unique in the database.

        Args:
            md5_hash (str): The MD5 hash to check.

        Returns:
            bool: True if the MD5 hash is unique, False otherwise.
        """
        with self.connection:
            cursor = self.connection.execute("SELECT 1 FROM scraps WHERE md5_hash = ?", (md5_hash,))
            return cursor.fetchone() is None

    def get_all_scraps(self, page: int, per_page: int):
        """
        Retrieve all scraps from the database with pagination.

        Args:
            page (int): Page number.
            per_page (int): Number of items per page.

        Returns:
            list: List of scraps.
        """
        offset = (page - 1) * per_page
        with self.connection:
            cursor = self.connection.execute("SELECT * FROM scraps LIMIT ? OFFSET ?", (per_page, offset))
            return cursor.fetchall()

    def get_scrap_by_url(self, url, page: int, per_page: int):
        """
        Retrieve scraps by URL from the database with pagination.

        Args:
            url (str): The URL to filter by.
            page (int): Page number.
            per_page (int): Number of items per page.

        Returns:
            list: List of scraps matching the URL.
        """
        offset = (page - 1) * per_page
        with self.connection:
            cursor = self.connection.execute("SELECT * FROM scraps WHERE url = ? LIMIT ? OFFSET ?", (url, per_page, offset))
            return cursor.fetchall()

    def search_scrap_by_url(self, url, page: int, per_page: int):
        """
        Search scraps by URL pattern from the database with pagination.

        Args:
            url (str): The URL pattern to search for.
            page (int): Page number.
            per_page (int): Number of items per page.

        Returns:
            list: List of scraps matching the URL pattern.
        """
        offset = (page - 1) * per_page
        like_url = f"%{url}%"
        with self.connection:
            cursor = self.connection.execute("SELECT * FROM scraps WHERE url LIKE ? LIMIT ? OFFSET ?", (like_url, per_page, offset))
            return cursor.fetchall()
