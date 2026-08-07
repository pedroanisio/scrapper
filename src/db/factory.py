import math
import sqlite3
from typing import Any

import psycopg

from src.config import Settings
from src.domain.extraction.ports import ExtractionResultRepository, ExtractorRepository

from .database import IDatabase
from .extractor_repositories import (
    PostgresExtractionResultRepository,
    PostgresExtractorRepository,
    SqliteExtractionResultRepository,
    SqliteExtractorRepository,
)
from .postgres_db import PostgresDB
from .sqlite_db import SQLiteDB


class DatabaseFactory:
    """Create configured database adapters."""

    @staticmethod
    def probe(settings: Settings, *, timeout_seconds: float) -> None:
        """Execute a bounded read-only connectivity check without running migrations."""
        if settings.database_type == "sqlite":
            connection = sqlite3.connect(settings.sqlite_path, timeout=timeout_seconds)
            try:
                connection.execute("SELECT 1").fetchone()
            finally:
                connection.close()
            return

        postgres = psycopg.connect(
            dbname=settings.postgres_db,
            user=settings.postgres_user,
            password=settings.postgres_password.get_secret_value(),
            host=settings.postgres_host,
            port=settings.postgres_port,
            connect_timeout=max(1, math.ceil(timeout_seconds)),
            autocommit=True,
        )
        try:
            with postgres.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        finally:
            postgres.close()

    @staticmethod
    def extractor_repositories(
        database: IDatabase,
    ) -> tuple[ExtractorRepository, ExtractionResultRepository]:
        """Build extraction repositories sharing the adapter's connection and lifecycle."""
        if isinstance(database, SQLiteDB):
            return (
                SqliteExtractorRepository(database.connection),
                SqliteExtractionResultRepository(database.connection),
            )
        if isinstance(database, PostgresDB):
            return (
                PostgresExtractorRepository(database.connection),
                PostgresExtractionResultRepository(database.connection),
            )
        raise ValueError(f"No extractor repositories for adapter {type(database).__name__}")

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
