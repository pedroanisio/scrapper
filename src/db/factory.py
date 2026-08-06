from typing import Any

from src.config import Settings

from .database import IDatabase
from .postgres_db import PostgresDB
from .sqlite_db import SQLiteDB


class DatabaseFactory:
    """Create configured database adapters."""

    @staticmethod
    def from_settings(settings: Settings) -> IDatabase:
        if settings.database_type == "sqlite":
            return SQLiteDB(settings.sqlite_path)
        return PostgresDB(
            db_name=settings.postgres_db,
            user=settings.postgres_user,
            password=settings.postgres_password.get_secret_value(),
            host=settings.postgres_host,
            port=settings.postgres_port,
        )

    @staticmethod
    def create_database(db_type: str, **kwargs: Any) -> IDatabase:
        """Compatibility factory for callers not yet migrated to settings."""
        if db_type == "sqlite":
            return SQLiteDB(kwargs.get("db_name", "scraped_data.db"))
        if db_type == "postgres":
            return PostgresDB(
                db_name=kwargs.get("db_name", "scraped_data"),
                user=kwargs.get("user", "user"),
                password=kwargs.get("password", "password"),
                host=kwargs.get("host", "localhost"),
                port=kwargs.get("port", 5432),
            )
        raise ValueError(f"Unsupported database type: {db_type}")
