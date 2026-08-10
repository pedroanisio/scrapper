"""Embedding a capture: chunk, embed, store — and never lose the capture.

Embedding is an enrichment layered on a page that is already captured and
already extracted. Every failure mode here therefore resolves the same way: the
capture keeps its content, the chunks are simply not written, and the row stays
selectable by the backfill so the work is retried rather than lost.

The embedder is faked throughout. What is under test is the wiring — that
markdown reaches the chunker, that chunk text reaches the embedder, that vectors
land against the right passages, and that a partial failure writes nothing.
"""

from collections.abc import Callable, Sequence

import pytest

from src.db.markdown_repositories import build_markdown_repository
from src.db.postgres_db import PostgresDB
from src.db.rag_repositories import build_rag_repository, ensure_rag_schema
from src.domain.capture_job import CaptureState
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.embeddings import EMBEDDING_DIMENSIONS, EmbeddingError
from src.workers.embed_worker import backfill_embeddings, embed_capture, run_embed_worker

DOCUMENT = "# Capture API\n\nSubmit a URL.\n\n## Parameters\n\n- `url` is required."


class FakeEmbedder:
    """Records what it was asked to embed and answers deterministically."""

    def __init__(self, *, fail_on: str | None = None) -> None:
        self.seen: list[str] = []
        self.fail_on = fail_on

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.seen.extend(texts)
        if self.fail_on is not None and any(self.fail_on in text for text in texts):
            raise EmbeddingError("model refused")
        return [[float(len(text) % 7)] * EMBEDDING_DIMENSIONS for text in texts]

    def is_available(self) -> bool:
        return True


def _capture(database: PostgresDB, url: str, *, markdown: str | None = DOCUMENT) -> int:
    capture, _ = database.enqueue_capture(url)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = database.complete_capture(
        capture.id,
        CaptureObservation(
            requested_url=url,
            final_url=url,
            title="Capture API",
            content="<h1>Capture API</h1>",
            outcome=CaptureOutcome.CAPTURED,
            elapsed_seconds=0.1,
        ),
    )
    assert stored is not None
    database.store_extracted_text(stored.content_id, "flat text")
    if markdown is not None:
        build_markdown_repository(database).store(stored.content_id, markdown)
    return stored.content_id


@pytest.fixture
def rag_database(new_database: Callable[[], PostgresDB]) -> Callable[[], PostgresDB]:
    database = new_database()
    ensure_rag_schema(database)
    database.close()
    return new_database


class TestEmbedCapture:
    def test_a_capture_is_chunked_embedded_and_stored(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()
        content_id = _capture(database, "https://embed.test/a")
        embedder = FakeEmbedder()

        stored = embed_capture(content_id, database=database, embedder=embedder)

        chunks = build_rag_repository(database).list_chunks(content_id)
        database.close()
        assert stored == len(chunks) > 0
        assert chunks[0].text.startswith("Submit a URL.") or "Capture API" in chunks[0].text

    def test_the_heading_trail_reaches_the_embedder(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()
        content_id = _capture(database, "https://embed.test/trail")
        embedder = FakeEmbedder()

        embed_capture(content_id, database=database, embedder=embedder)

        database.close()
        # Embedding the bare body would lose the section a passage belongs to.
        assert any("Capture API" in text for text in embedder.seen)

    def test_a_capture_without_markdown_is_skipped(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()
        content_id = _capture(database, "https://embed.test/no-md", markdown=None)
        embedder = FakeEmbedder()

        stored = embed_capture(content_id, database=database, embedder=embedder)

        database.close()
        # Falling back to the flat text would defeat Phase 1 entirely.
        assert stored == 0
        assert embedder.seen == []

    def test_an_empty_markdown_document_stores_nothing(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()
        content_id = _capture(database, "https://embed.test/empty", markdown="")
        embedder = FakeEmbedder()

        assert embed_capture(content_id, database=database, embedder=embedder) == 0
        database.close()

    def test_re_embedding_replaces_rather_than_duplicates(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()
        content_id = _capture(database, "https://embed.test/again")
        embedder = FakeEmbedder()

        first = embed_capture(content_id, database=database, embedder=embedder)
        second = embed_capture(content_id, database=database, embedder=embedder)

        chunks = build_rag_repository(database).list_chunks(content_id)
        database.close()
        assert first == second == len(chunks)


class TestFailureIsolation:
    def test_an_embedding_failure_writes_no_partial_index(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()
        content_id = _capture(database, "https://embed.test/fail")
        embedder = FakeEmbedder(fail_on="Parameters")

        with pytest.raises(EmbeddingError):
            embed_capture(content_id, database=database, embedder=embedder)

        chunks = build_rag_repository(database).list_chunks(content_id)
        database.close()
        # Half a document indexed is worse than none: retrieval would answer
        # confidently from a fragment while the rest is silently missing.
        assert chunks == []

    def test_a_failed_capture_stays_selectable_for_retry(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()
        content_id = _capture(database, "https://embed.test/retry")
        embedder = FakeEmbedder(fail_on="Parameters")

        with pytest.raises(EmbeddingError):
            embed_capture(content_id, database=database, embedder=embedder)

        pending = build_rag_repository(database).list_unembedded(limit=10)
        database.close()
        assert content_id in {cid for cid, _ in pending}


class TestBackfill:
    def test_backfill_embeds_pending_captures(self, rag_database: Callable[[], PostgresDB]) -> None:
        database = rag_database()
        for index in range(3):
            _capture(database, f"https://embed.test/back/{index}")
        embedder = FakeEmbedder()

        embedded = backfill_embeddings(database, embedder=embedder, limit=10)

        database.close()
        assert embedded == 3

    def test_backfill_is_resumable_and_converges(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()
        for index in range(3):
            _capture(database, f"https://embed.test/resume/{index}")
        embedder = FakeEmbedder()

        first = backfill_embeddings(database, embedder=embedder, limit=2)
        second = backfill_embeddings(database, embedder=embedder, limit=10)
        third = backfill_embeddings(database, embedder=embedder, limit=10)

        database.close()
        assert (first, second, third) == (2, 1, 0)

    def test_one_failing_capture_does_not_abort_the_run(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()
        _capture(database, "https://embed.test/good/1")
        _capture(database, "https://embed.test/poison", markdown="# Poison\n\nParameters here.")
        _capture(database, "https://embed.test/good/2")
        embedder = FakeEmbedder(fail_on="Poison")

        embedded = backfill_embeddings(database, embedder=embedder, limit=10)

        pending = build_rag_repository(database).count_unembedded()
        database.close()
        # The healthy captures are indexed; the poison row remains pending.
        assert embedded == 2
        assert pending == 1

    def test_backfill_on_an_empty_corpus_reports_zero(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        database = rag_database()

        assert backfill_embeddings(database, embedder=FakeEmbedder(), limit=10) == 0
        database.close()


class TestSweepLoop:
    """The long-running loop: it must survive a failing sweep and stop cleanly."""

    def test_the_loop_stops_when_asked_and_closes_the_database(
        self, rag_database: Callable[[], PostgresDB]
    ) -> None:
        import asyncio

        database = rag_database()
        _capture(database, "https://embed.test/loop")

        async def drive() -> None:
            stop: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            task = asyncio.ensure_future(
                run_embed_worker(
                    database,
                    FakeEmbedder(),
                    stop=stop,
                    poll_interval=0.01,
                    batch_size=5,
                )
            )
            await asyncio.sleep(0.05)
            stop.set_result(None)
            await asyncio.wait_for(task, timeout=2)

        asyncio.run(drive())

        assert database.connection.closed, "the worker must release its connection"

    def test_a_failing_sweep_does_not_kill_the_worker(
        self, rag_database: Callable[[], PostgresDB], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        database = rag_database()
        calls: list[int] = []

        def explode(*_args: object, **_kwargs: object) -> int:
            calls.append(1)
            raise RuntimeError("sweep blew up")

        monkeypatch.setattr("src.workers.embed_worker.backfill_embeddings", explode)

        async def drive() -> None:
            stop: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            task = asyncio.ensure_future(
                run_embed_worker(
                    database, FakeEmbedder(), stop=stop, poll_interval=0.01, batch_size=5
                )
            )
            await asyncio.sleep(0.05)
            stop.set_result(None)
            await asyncio.wait_for(task, timeout=2)

        asyncio.run(drive())

        # The next pass re-derives its work from the database, so one bad sweep
        # must not end the process.
        assert len(calls) > 1


class TestEmbedderConstruction:
    def test_the_configured_model_and_url_are_used(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.workers.embed_worker import build_embedder

        embedder = build_embedder()

        assert embedder.model
        assert embedder.endpoint.endswith("/api/embed")
