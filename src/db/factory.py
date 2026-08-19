"""Construction helpers for the PostgreSQL persistence adapter."""

import math

import psycopg

from src.config import Settings
from src.domain.extraction.ports import ExtractionResultRepository, ExtractorRepository

from .database import IDatabase
from .extractor_repositories import (
    PostgresExtractionResultRepository,
    PostgresExtractorRepository,
)
from .postgres_db import PostgresDB


class DatabaseFactory:
    """Create configured database adapters."""

    @staticmethod
    def probe(settings: Settings, *, timeout_seconds: float) -> None:
        """Execute a bounded read-only connectivity check without running migrations."""
        postgres = psycopg.connect(
            dbname=settings.postgres_db,
            user=settings.postgres_runtime_user,
            password=settings.postgres_runtime_password.get_secret_value(),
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
        if isinstance(database, PostgresDB):
            return (
                PostgresExtractorRepository(database.connection),
                PostgresExtractionResultRepository(database.connection),
            )
        raise ValueError(f"No extractor repositories for adapter {type(database).__name__}")

    @staticmethod
    def from_settings(settings: Settings) -> IDatabase:
        """Build the adapter described by ``settings``."""
        return PostgresDB(
            db_name=settings.postgres_db,
            user=settings.postgres_runtime_user,
            password=settings.postgres_runtime_password.get_secret_value(),
            host=settings.postgres_host,
            port=settings.postgres_port,
        )
