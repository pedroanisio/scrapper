from .sqlite_db import SQLiteDB
from .postgres_db import PostgresDB

class DatabaseFactory:
    """
    Factory class to create database instances based on the specified type.
    """

    @staticmethod
    def create_database(db_type: str, **kwargs):
        """
        Create a database instance based on the specified type.

        Args:
            db_type (str): Type of the database ('sqlite' or 'postgres').
            **kwargs: Additional parameters for database initialization.

        Returns:
            IDatabase: An instance of a database.

        Raises:
            ValueError: If the database type is unknown.
        """
        if db_type == "sqlite":
            return SQLiteDB(kwargs.get("db_name", "scraped_data.db"))
        elif db_type == "postgres":
            return PostgresDB(
                db_name=kwargs.get("db_name", "scraped_data"),
                user=kwargs.get("user", "user"),
                password=kwargs.get("password", "password"),
                host=kwargs.get("host", "localhost"),
                port=kwargs.get("port", "5432")
            )
        else:
            raise ValueError(f"Unknown database type: {db_type}")
