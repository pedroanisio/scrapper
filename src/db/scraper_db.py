from .database import IDatabase

class ScraperDB:
    """
    Class to interact with the database for storing and retrieving scraped data.

    Attributes:
        database (IDatabase): Database instance to interact with.
    """

    def __init__(self, database: IDatabase):
        """
        Initialize the ScraperDB with a database instance.

        Args:
            database (IDatabase): Database instance to interact with.
        """
        self.database = database

    def store_scrap(self, url, content):
        """
        Store the scraped content in the database.

        Args:
            url (str): The URL of the scraped page.
            content (str): The content of the scraped page.

        Returns:
            int: The ID of the stored content.
        """
        return self.database.store_scrap(url, content)

    def store_extracted_text(self, content_id, text_content):
        """
        Store the extracted text content in the database.

        Args:
            content_id (int): The ID of the stored content.
            text_content (str): The extracted text content.

        Returns:
            None
        """
        self.database.store_extracted_text(content_id, text_content)

    def get_html_content(self, content_id):
        """
        Retrieve HTML content from the database based on content ID.

        Args:
            content_id (int): The ID of the stored content.

        Returns:
            str: The HTML content.
        """
        return self.database.get_html_content(content_id)

    def get_all_scraps(self, page: int, per_page: int):
        """
        Retrieve all scraps from the database with pagination.

        Args:
            page (int): Page number.
            per_page (int): Number of items per page.

        Returns:
            list: List of scraps.
        """
        return self.database.get_all_scraps(page, per_page)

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
        return self.database.get_scrap_by_url(url, page, per_page)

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
        return self.database.search_scrap_by_url(url, page, per_page)

    def get_extracted_text(self, content_id):
        """
        Retrieve extracted text content from the database based on content ID.

        Args:
            content_id (int): The ID of the stored content.

        Returns:
            str: The extracted text content.
        """
        return self.database.get_extracted_text(content_id)
