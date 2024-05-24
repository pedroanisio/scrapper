from abc import ABC, abstractmethod

class IDatabase(ABC):
    """
    Interface for database operations related to scraped data.
    """

    @abstractmethod
    def create_table(self):
        """
        Create the table for storing scraped data.
        """
        pass

    @abstractmethod
    def store_scrap(self, url, content):
        """
        Store the scraped content in the database.

        Args:
            url (str): The URL of the scraped page.
            content (str): The content of the scraped page.

        Returns:
            int: The ID of the stored content.
        """
        pass

    @abstractmethod
    def store_extracted_text(self, content_id, text_content):
        """
        Store the extracted text content in the database.

        Args:
            content_id (int): The ID of the stored content.
            text_content (str): The extracted text content.
        """
        pass

    @abstractmethod
    def get_html_content(self, content_id):
        """
        Retrieve HTML content from the database based on content ID.

        Args:
            content_id (int): The ID of the stored content.

        Returns:
            str: The HTML content.
        """
        pass

    @abstractmethod
    def get_all_scraps(self, page: int, per_page: int):
        """
        Retrieve all scraps from the database with pagination.

        Args:
            page (int): Page number.
            per_page (int): Number of items per page.

        Returns:
            list: List of scraps.
        """
        pass

    @abstractmethod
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
        pass

    @abstractmethod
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
        pass

    @abstractmethod
    def get_text_content_by_url(self, url):
        """
        Retrieve text content from the database based on URL.

        Args:
            url (str): The URL to search for.

        Returns:
            str: The extracted text content.
        """
        pass

    @abstractmethod
    def get_extracted_text(self, content_id):
        """
        Retrieve extracted text content from the database based on content ID.

        Args:
            content_id (int): The ID of the stored content.

        Returns:
            str: The extracted text content.
        """
        pass
