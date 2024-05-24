import psycopg2
from datetime import datetime, timezone
from .database import IDatabase
from .base_db import BaseDB
import logging
# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class PostgresDB(IDatabase, BaseDB):
    """
    Class to interact with a PostgreSQL database for storing and retrieving scraped data.

    Attributes:
        connection (psycopg2.connection): PostgreSQL database connection.
    """

    def __init__(self, db_name="scraped_data", user="user", password="password", host="localhost", port="5432"):
        """
        Initialize the PostgresDB with database connection details.

        Args:
            db_name (str): Name of the PostgreSQL database.
            user (str): PostgreSQL user.
            password (str): PostgreSQL password.
            host (str): PostgreSQL host.
            port (str): PostgreSQL port.
        """
        self.connection = psycopg2.connect(
            dbname=db_name,
            user=user,
            password=password,
            host=host,
            port=port
        )
        self.create_table()

    def create_table(self):
        """
        Create the table for storing scraped data if it does not exist.
        """
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS scraps (
                        id SERIAL PRIMARY KEY,
                        url TEXT NOT NULL,
                        content TEXT NOT NULL,
                        timestamp TIMESTAMPTZ NOT NULL,
                        size INTEGER NOT NULL,
                        md5_hash TEXT NOT NULL,
                        UNIQUE(url, md5_hash)
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS extracted_texts (
                        id SERIAL PRIMARY KEY,
                        scrap_id INTEGER NOT NULL REFERENCES scraps(id) ON DELETE CASCADE,
                        text_content TEXT NOT NULL
                    )
                """)
                self.connection.commit()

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
                with self.connection.cursor() as cursor:
                    try:
                        cursor.execute("""
                            INSERT INTO scraps (url, content, timestamp, size, md5_hash)
                            VALUES (%s, %s, %s, %s, %s) RETURNING id
                        """, (url, content, timestamp, size, md5_hash))
                        self.connection.commit()
                        return cursor.fetchone()[0]
                    except psycopg2.IntegrityError:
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
            with self.connection.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO extracted_texts (scrap_id, text_content)
                    VALUES (%s, %s)
                """, (content_id, text_content))
                self.connection.commit()

    def get_html_content(self, content_id):
        """
        Retrieve HTML content from the database based on content ID.

        Args:
            content_id (int): The ID of the stored content.

        Returns:
            str: The HTML content.
        """
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT content FROM scraps WHERE id = %s", (content_id,))
                result = cursor.fetchone()
                return result[0] if result else None

    def is_md5_unique(self, md5_hash):
        """
        Check if the MD5 hash is unique in the database.

        Args:
            md5_hash (str): The MD5 hash to check.

        Returns:
            bool: True if the MD5 hash is unique, False otherwise.
        """
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT 1 FROM scraps WHERE md5_hash = %s", (md5_hash,))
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
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT * FROM scraps LIMIT %s OFFSET %s", (per_page, offset))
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
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT * FROM scraps WHERE url = %s LIMIT %s OFFSET %s", (url, per_page, offset))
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
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT * FROM scraps WHERE url LIKE %s LIMIT %s OFFSET %s", (like_url, per_page, offset))
                return cursor.fetchall()

    def get_extracted_text(self, content_id):
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT text_content FROM extracted_texts WHERE scrap_id = %s", (content_id,))
                result = cursor.fetchone()
                return result[0] if result else None

    def list_all_content(self):
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT id, url, content FROM scraps")
                return cursor.fetchall()

    def get_all_extracted_texts(self):
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("""
                    SELECT et.scrap_id, s.url, et.text_content
                    FROM extracted_texts et
                    JOIN scraps s ON et.scrap_id = s.id
                """)
                return cursor.fetchall()

    def get_text_content_by_url(self, url):
        logger.debug(f"Fetching text content by URL: {url}")
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("""
                    SELECT et.text_content
                    FROM scraps s
                    JOIN extracted_texts et ON s.id = et.scrap_id
                    WHERE s.url = %s
                """, (url,))
                result = cursor.fetchone()
                logger.debug(f"Fetched text content result: {result}")
                return result[0] if result else None

    def get_extracted_text(self, content_id):
        logger.debug(f"Fetching extracted text by content ID: {content_id}")
        with self.connection:
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT text_content FROM extracted_texts WHERE scrap_id = %s", (content_id,))
                result = cursor.fetchone()
                logger.debug(f"Fetched extracted text result: {result}")
                return result[0] if result else None
