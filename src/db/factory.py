# scraper_db/factory.py
from .sqlite_db import SQLiteDB
from .postgres_db import PostgresDB

class DatabaseFactory:
    @staticmethod
    def create_database(db_type: str, **kwargs):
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
