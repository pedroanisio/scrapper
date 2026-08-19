"""Shared PostgreSQL connection lifecycle and query helpers."""

from typing import Any

import psycopg
from psycopg import Connection

from src.domain.capture_job import CaptureRecord, CaptureState
from src.domain.interaction_session import InteractionSession, InteractionState
from src.services.capture import CaptureOutcome

from .base_db import BaseDB


class PostgresConnectionMixin(BaseDB):
    """Own one PostgreSQL connection without mutating its schema."""

    # These declarations are the typed composition contract between cohesive
    # persistence mixins. Concrete implementations resolve earlier in
    # ``PostgresDB``'s MRO; reaching one of these bodies means the facade was
    # assembled incorrectly.

    def get_capture(self, capture_id: int) -> CaptureRecord | None:
        """Return one capture record."""
        raise NotImplementedError

    def get_capture_for_scrap(self, content_id: int) -> CaptureRecord | None:
        """Return the capture that produced one stored scrap."""
        raise NotImplementedError

    def get_open_interaction_session(self, capture_id: int) -> InteractionSession | None:
        """Return a capture's open human-interaction session."""
        raise NotImplementedError

    def fail_interaction_session(
        self,
        session_id: str,
        state: InteractionState,
        *,
        error_code: str,
        message: str,
    ) -> InteractionSession:
        """Settle an interaction session in a terminal failure state."""
        raise NotImplementedError

    def transition_capture(
        self,
        capture_id: int,
        state: CaptureState,
        *,
        outcome: CaptureOutcome | None = None,
        final_url: str | None = None,
        title: str | None = None,
        elapsed_seconds: float | None = None,
        content_sha256: str | None = None,
        unresolved_resources: tuple[str, ...] | None = None,
        http_status: int | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        screenshot_key: str | None = None,
        error_code: str | None = None,
        message: str | None = None,
    ) -> CaptureRecord:
        """Move a capture through one validated lifecycle transition."""
        raise NotImplementedError

    def store_extracted_text(self, content_id: int, text_content: str) -> None:
        """Persist extracted text for one scrap."""
        raise NotImplementedError

    def __init__(
        self,
        db_name: str = "scraped_data",
        user: str = "user",
        password: str = "password",
        host: str = "localhost",
        port: int = 5432,
        *,
        connection: Connection[Any] | None = None,
        schema: str | None = None,
    ) -> None:
        # autocommit=True: without it, any read opens an implicit transaction,
        # transaction() blocks degrade to savepoints inside it, and close()
        # rolls everything back. Writes stay atomic via transaction().
        self.connection = connection or psycopg.connect(
            dbname=db_name,
            user=user,
            password=password,
            host=host,
            port=port,
            autocommit=True,
        )
        # An explicit schema namespaces every unqualified table this adapter
        # creates and queries. The test suite uses it to give each test its own
        # tables inside one shared container; production leaves it unset and
        # gets the connection's default search_path.
        if schema is not None:
            with self.connection.cursor() as cursor:
                cursor.execute(f'SET search_path TO "{schema}"')

    def ping(self) -> None:
        """Raise when the configured database cannot execute a trivial query."""
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()

    def _fetchone(self, query: str, parameters: tuple[object, ...]) -> tuple[Any, ...] | None:
        with self.connection.cursor() as cursor:
            cursor.execute(query, parameters)
            return cursor.fetchone()

    def _fetchall(self, query: str, parameters: tuple[object, ...]) -> list[Any]:
        with self.connection.cursor() as cursor:
            cursor.execute(query, parameters)
            return list(cursor.fetchall())

    def close(self) -> None:
        self.connection.close()
