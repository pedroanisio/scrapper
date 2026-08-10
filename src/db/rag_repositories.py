"""Chunk and vector storage for retrieval, over pgvector.

Vectors live in the same PostgreSQL as the captures they came from, keyed by
``scrap_id`` with ``ON DELETE CASCADE``. That is the whole argument for pgvector
over a dedicated vector store here: a deleted capture drops its passages in the
same transaction, so retrieval can never cite a page that no longer exists. A
separate store would reintroduce exactly the dual-write drift that removing the
second database adapter deleted — and this codebase already carries two orphan
classes (screenshots, capture_jobs) it has not closed.

Schema creation follows the optional-schema idiom used by crawls, schedules and
collections: ``ensure_rag_schema`` creates, ``rag_schema_exists`` probes without
creating, so a worker running against a deployment that never enabled retrieval
does no work and creates no tables.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from src.services.embeddings import EMBEDDING_DIMENSIONS

#: Lists per chunk row: text, heading trail, ordinal, embedding.
type ChunkInput = tuple[str, tuple[str, ...], int, list[float]]


@dataclass(frozen=True)
class StoredChunk:
    """One persisted passage."""

    content_id: int
    ordinal: int
    text: str
    heading_trail: tuple[str, ...]


@dataclass(frozen=True)
class ChunkHit:
    """One retrieved passage with everything needed to cite it."""

    content_id: int
    url: str
    ordinal: int
    text: str
    heading_trail: tuple[str, ...]
    score: float


def _vector_literal(vector: list[float]) -> str:
    """Render a Python list as a pgvector literal."""
    return "[" + ",".join(repr(float(value)) for value in vector) + "]"


class PostgresRagRepository:
    """Store and search capture passages."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def create_schema(self) -> None:
        """Create the extension, table and index (idempotent)."""
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute("CREATE EXTENSION IF NOT EXISTS vector")
            cursor.execute(
                f"""
                CREATE TABLE IF NOT EXISTS capture_chunks (
                    id SERIAL PRIMARY KEY,
                    scrap_id INTEGER NOT NULL
                        REFERENCES scraps(id) ON DELETE CASCADE,
                    ordinal INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    heading_trail JSONB NOT NULL DEFAULT '[]'::jsonb,
                    embedding vector({EMBEDDING_DIMENSIONS}) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    UNIQUE(scrap_id, ordinal)
                )
                """  # noqa: S608 - dimension is a module constant, not caller input
            )
            # HNSW over cosine distance: builds without a training step, unlike
            # ivfflat, which needs representative data present before it is
            # useful. A backfilled corpus arrives all at once, so an index that
            # is correct from the first row matters more than build speed.
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS capture_chunks_embedding_idx
                ON capture_chunks USING hnsw (embedding vector_cosine_ops)
                """
            )

    def replace_chunks(self, content_id: int, chunks: list[ChunkInput]) -> None:
        """Replace every passage for one capture, atomically.

        Delete-then-insert rather than upsert: a re-chunk can produce *fewer*
        passages than before, and leaving the surplus behind would let retrieval
        cite text the current document no longer contains.
        """
        with self.connection.transaction(), self.connection.cursor() as cursor:
            cursor.execute("DELETE FROM capture_chunks WHERE scrap_id = %s", (content_id,))
            for text, trail, ordinal, vector in chunks:
                cursor.execute(
                    """
                    INSERT INTO capture_chunks
                        (scrap_id, ordinal, text, heading_trail, embedding)
                    VALUES (%s, %s, %s, %s::jsonb, %s::vector)
                    """,
                    (content_id, ordinal, text, json.dumps(list(trail)), _vector_literal(vector)),
                )

    def list_chunks(self, content_id: int) -> list[StoredChunk]:
        """Return one capture's passages in document order."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT scrap_id, ordinal, text, heading_trail
                FROM capture_chunks WHERE scrap_id = %s ORDER BY ordinal
                """,
                (content_id,),
            )
            return [
                StoredChunk(
                    content_id=int(row[0]),
                    ordinal=int(row[1]),
                    text=str(row[2]),
                    heading_trail=tuple(row[3] or ()),
                )
                for row in cursor.fetchall()
            ]

    def search(self, query: list[float], *, limit: int = 8) -> list[ChunkHit]:
        """Return the passages nearest to ``query``, closest first.

        ``score`` is a cosine *similarity* in ``[0, 1]``, not the raw distance
        pgvector returns: every caller and threshold reads higher-is-better, and
        exposing a distance here would invert all of them.
        """
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.scrap_id, s.url, c.ordinal, c.text, c.heading_trail,
                       1 - (c.embedding <=> %s::vector) AS score
                FROM capture_chunks AS c
                JOIN scraps AS s ON s.id = c.scrap_id
                ORDER BY c.embedding <=> %s::vector
                LIMIT %s
                """,
                (_vector_literal(query), _vector_literal(query), limit),
            )
            return [
                ChunkHit(
                    content_id=int(row[0]),
                    url=str(row[1]),
                    ordinal=int(row[2]),
                    text=str(row[3]),
                    heading_trail=tuple(row[4] or ()),
                    score=float(row[5]),
                )
                for row in cursor.fetchall()
            ]

    def list_unembedded(self, limit: int) -> list[tuple[int, str]]:
        """Return ``(content_id, markdown)`` for captures with no passages yet.

        Selects on markdown rather than text: embedding the flat extraction
        would discard the structure Phase 1 exists to preserve. Ordered by id so
        an interrupted backfill resumes deterministically.
        """
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT et.scrap_id, et.markdown_content
                FROM extracted_texts AS et
                WHERE et.markdown_content IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM capture_chunks AS c WHERE c.scrap_id = et.scrap_id
                  )
                ORDER BY et.scrap_id
                LIMIT %s
                """,
                (limit,),
            )
            return [(int(row[0]), str(row[1])) for row in cursor.fetchall()]

    def count_unembedded(self) -> int:
        """Count captures with markdown but no passages."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM extracted_texts AS et
                WHERE et.markdown_content IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM capture_chunks AS c WHERE c.scrap_id = et.scrap_id
                  )
                """
            )
            row = cursor.fetchone()
        return int(row[0]) if row else 0

    def count_chunks(self) -> int:
        """Count every stored passage."""
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM capture_chunks")
            row = cursor.fetchone()
        return int(row[0]) if row else 0


def build_rag_repository(database: Any) -> PostgresRagRepository:
    """Build the retrieval repository over an adapter's connection."""
    return PostgresRagRepository(database.connection)


def ensure_rag_schema(database: Any) -> None:
    """Create the retrieval tables for the adapter's connection (idempotent)."""
    build_rag_repository(database).create_schema()


def rag_schema_exists(database: Any) -> bool:
    """Report whether the retrieval tables exist, without creating them.

    The extraction worker consults this for every capture, so it must stay a
    cheap read-only probe on deployments that never enabled retrieval.
    """
    with database.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = current_schema() AND table_name = 'capture_chunks'
            """
        )
        return cursor.fetchone() is not None
