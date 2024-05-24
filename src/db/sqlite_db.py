import sqlite3
from datetime import datetime, timezone
from .database import IDatabase
from .base_db import BaseDB
import logging

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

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
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS extracted_texts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scrap_id INTEGER NOT NULL REFERENCES scraps(id) ON DELETE CASCADE,
                    text_content TEXT NOT NULL
                )
            """)

    def store_scrap(self, url, content):
        """
        Store the scraped content in the database.

        Args:
            url (str): The URL of the scraped page.
            content (str): The content of the scraped page.

        Returns:
            int: The ID of the stored content.
        """
        timestamp = datetime.now(timezone.utc).isoformat()
        size = len(content)
        md5_hash = self.generate_md5_hash(content)

        if self.is_md5_unique(md5_hash):
            with self.connection:
                try:
                    cursor = self.connection.execute("""
                        INSERT INTO scraps (url, content, timestamp, size, md5_hash)
                        VALUES (?, ?, ?, ?, ?) RETURNING id
                    """, (url, content, timestamp, size, md5_hash))
                    return cursor.lastrowid
                except sqlite3.IntegrityError:
                    print(f"Record with URL {url} already exists.")
                    return None
        else:
            print(f"Record with MD5 hash {md5_hash} already exists.")
            return None

    def store_extracted_text(self, content_id, text_content):
        """
        Store the extracted text content in the database.

        Args:
            content_id (int): The ID of the stored content.
            text_content (str): The extracted text content.
        """
        with self.connection:
            self.connection.execute("""
                INSERT INTO extracted_texts (scrap_id, text_content)
                VALUES (?, ?)
            """, (content_id, text_content))

    def get_html_content(self, content_id):
        """
        Retrieve HTML content from the database based on content ID.

        Args:
            content_id (int): The ID of the stored content.

        Returns:
            str: The HTML content.
        """
        with self.connection:
            cursor = self.connection.execute("SELECT content FROM scraps WHERE id = ?", (content_id,))
            result = cursor.fetchone()
            return result[0] if result else None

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

    def get_extracted_text(self, content_id):
        with self.connection:
            cursor = self.connection.execute("SELECT text_content FROM extracted_texts WHERE scrap_id = ?", (content_id,))
            result = cursor.fetchone()
            return result[0] if result else None

    def list_all_content(self):
        with self.connection:
            cursor = self.connection.execute("SELECT id, url, content FROM scraps")
            return cursor.fetchall()

    def get_all_extracted_texts(self):
        with self.connection:
            cursor = self.connection.execute("""
                SELECT et.scrap_id, s.url, et.text_content
                FROM extracted_texts et
                JOIN scraps s ON et.scrap_id = s.id
            """)
            return cursor.fetchall()

    def get_text_content_by_url(self, url):
        logger.debug(f"Fetching text content by URL: {url}")
        with self.connection:
            cursor = self.connection.execute("""
                SELECT et.text_content
                FROM scraps s
                JOIN extracted_texts et ON s.id = et.scrap_id
                WHERE s.url = ?
            """, (url,))
            result = cursor.fetchone()
            logger.debug(f"Fetched text content result: {result}")
            return result[0] if result else None

    def get_extracted_text(self, content_id):
        logger.debug(f"Fetching extracted text by content ID: {content_id}")
        with self.connection:
            cursor = self.connection.execute("SELECT text_content FROM extracted_texts WHERE scrap_id = ?", (content_id,))
            result = cursor.fetchone()
            logger.debug(f"Fetched extracted text result: {result}")
            return result[0] if result else None
