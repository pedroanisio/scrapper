import hashlib

class BaseDB:
    """
    Base class for database operations that provides common functionality.

    Methods:
        generate_md5_hash(content): Generate the MD5 hash of the content.
        is_md5_unique(md5_hash): Check if the MD5 hash is unique in the database.
    """

    def generate_md5_hash(self, content):
        """
        Generate the MD5 hash of the content.

        Args:
            content (str): The content to hash.

        Returns:
            str: The MD5 hash of the content.
        """
        return hashlib.md5(content.encode('utf-8')).hexdigest()

    def is_md5_unique(self, md5_hash):
        """
        Check if the MD5 hash is unique in the database.

        Args:
            md5_hash (str): The MD5 hash to check.

        Returns:
            bool: True if the MD5 hash is unique, False otherwise.

        Raises:
            NotImplementedError: This method should be overridden by subclasses.
        """
        raise NotImplementedError("This method should be overridden by subclasses")
