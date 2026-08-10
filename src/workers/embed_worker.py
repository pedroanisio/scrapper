"""Chunk and embed captured pages into the retrieval index.

Embedding is a polled sweep rather than a queue consumer, and the reason is the
bookkeeping rather than convenience: ``capture_chunks`` already answers "which
captures have no passages", so the pending set is derivable from the data
itself. A separate outbox topic would add a second source of truth that could
disagree with it — an event lost means a page silently never embedded, an event
duplicated means wasted GPU — while a sweep converges from whatever state the
database is actually in, including after a crash mid-backfill.

Every failure is contained to one capture. Embedding is an enrichment over a
page that is already captured and already extracted, so a model outage must
leave the corpus exactly as it was: the passages are not written, the capture
stays selectable, and the next sweep retries it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import Protocol

from src.config import configure_logging, settings
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory
from src.db.markdown_repositories import build_markdown_repository
from src.db.rag_repositories import build_rag_repository, ensure_rag_schema
from src.services.chunking import chunk_markdown
from src.services.embeddings import OllamaEmbedder

logger = logging.getLogger(__name__)


class Embedder(Protocol):  # pragma: no cover - structural boundary
    """The embedding surface this worker needs."""

    def embed(self, texts: list[str]) -> list[list[float]]: ...

    def is_available(self) -> bool: ...


def embed_capture(content_id: int, *, database: IDatabase, embedder: Embedder) -> int:
    """Chunk, embed and store one capture's passages; return how many.

    Writes all-or-nothing. A half-indexed document is worse than an unindexed
    one: retrieval would answer confidently from the fragment that made it in,
    with no signal that the rest is missing.
    """
    markdown = build_markdown_repository(database).get(content_id)
    if not markdown or not markdown.strip():
        # No markdown means the page predates Phase 1 or failed conversion.
        # Embedding the flat text instead would discard the structure that
        # makes a chunk retrievable, so the capture waits for its markdown.
        return 0
    chunks = chunk_markdown(markdown)
    if not chunks:
        return 0
    vectors = embedder.embed([chunk.embedding_text for chunk in chunks])
    build_rag_repository(database).replace_chunks(
        content_id,
        [
            (chunk.text, chunk.heading_trail, chunk.ordinal, vector)
            for chunk, vector in zip(chunks, vectors, strict=True)
        ],
    )
    return len(chunks)


def backfill_embeddings(database: IDatabase, *, embedder: Embedder, limit: int = 50) -> int:
    """Embed pending captures; return how many were indexed.

    Resumable by construction — the pending set is a query, so an interrupted
    run continues where it stopped. One capture that fails is logged and skipped
    rather than aborting the sweep, and stays pending for the next pass.
    """
    repository = build_rag_repository(database)
    embedded = 0
    for content_id, _markdown in repository.list_unembedded(limit):
        try:
            if embed_capture(content_id, database=database, embedder=embedder):
                embedded += 1
        except Exception:
            logger.exception("Could not embed capture %s", content_id)
            continue
    if embedded:
        logger.info("Embedded %d capture(s) into the retrieval index", embedded)
    return embedded


def build_embedder() -> OllamaEmbedder:
    """Build the configured embedding client."""
    return OllamaEmbedder(
        base_url=str(settings.ollama_base_url),
        model=settings.embedding_model,
        timeout=settings.embedding_request_timeout,
    )


async def run_embed_worker(
    database: IDatabase,
    embedder: Embedder,
    *,
    stop: Awaitable[None] | None = None,
    poll_interval: float,
    batch_size: int,
) -> None:
    """Sweep pending captures until stopped, then close the adapter."""
    stop_task = asyncio.ensure_future(stop) if stop is not None else None
    try:
        while True:
            try:
                backfill_embeddings(database, embedder=embedder, limit=batch_size)
            except Exception:
                # A sweep that raises must not kill the worker: the next pass
                # re-derives its work from the database.
                logger.exception("Embedding sweep failed")
            if stop_task is None:
                await asyncio.sleep(poll_interval)
                continue
            done, _pending = await asyncio.wait({stop_task}, timeout=poll_interval)
            if done:
                break
    finally:
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
        database.close()


def main() -> None:  # pragma: no cover - process entrypoint
    """Run the embedding sweep against the configured services."""
    configure_logging(settings.log_level)
    database = DatabaseFactory.from_settings(settings)
    ensure_rag_schema(database)
    embedder = build_embedder()
    if not embedder.is_available():
        logger.warning(
            "Embedding backend at %s is unreachable; sweeps will retry",
            settings.ollama_base_url,
        )
    asyncio.run(
        run_embed_worker(
            database,
            embedder,
            poll_interval=settings.embedding_poll_interval,
            batch_size=settings.embedding_batch_size,
        )
    )


if __name__ == "__main__":  # pragma: no cover
    main()
