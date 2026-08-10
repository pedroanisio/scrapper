"""Chunk storage and vector search over pgvector.

Vectors live in the same PostgreSQL as the captures they came from, in the same
transaction. That is the whole reason for choosing pgvector over a separate
store: a deleted capture drops its chunks by foreign key, so retrieval can never
cite a page that no longer exists. This repository's tests are largely about
that invariant.
"""

from collections.abc import Callable

import pytest

from src.db.postgres_db import PostgresDB
from src.db.rag_repositories import build_rag_repository, ensure_rag_schema, rag_schema_exists
from src.domain.capture_job import CaptureState
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.embeddings import EMBEDDING_DIMENSIONS


def _vector(seed: float) -> list[float]:
    """A unit-ish vector whose direction is set by ``seed``."""
    vector = [0.0] * EMBEDDING_DIMENSIONS
    vector[0] = seed
    vector[1] = 1.0 - seed
    return vector


def _capture(database: PostgresDB, url: str, markdown: str = "# Doc\n\nBody.") -> int:
    capture, _ = database.enqueue_capture(url)
    database.transition_capture(capture.id, CaptureState.NAVIGATING)
    stored = database.complete_capture(
        capture.id,
        CaptureObservation(
            requested_url=url,
            final_url=url,
            title="Doc",
            content=f"<h1>Doc</h1><p>{markdown}</p>",
            outcome=CaptureOutcome.CAPTURED,
            elapsed_seconds=0.1,
        ),
    )
    assert stored is not None
    database.store_extracted_text(stored.content_id, "body")
    return stored.content_id


@pytest.fixture
def rag(new_database: Callable[[], PostgresDB]) -> Callable[[], PostgresDB]:
    database = new_database()
    ensure_rag_schema(database)
    database.close()
    return new_database


class TestSchema:
    def test_the_schema_is_created_idempotently(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()

        ensure_rag_schema(database)
        ensure_rag_schema(database)

        assert rag_schema_exists(database) is True
        database.close()

    def test_absence_is_reported_without_creating_anything(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()

        # The extraction worker checks this on every capture; a probe that
        # created the schema would make the check meaningless.
        assert rag_schema_exists(database) is False
        database.close()

    def test_the_vector_column_has_the_embedder_width(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()

        with database.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.atttypmod
                FROM pg_attribute AS a
                JOIN pg_class AS c ON c.oid = a.attrelid
                WHERE c.relname = 'capture_chunks' AND a.attname = 'embedding'
                """
            )
            row = cursor.fetchone()

        database.close()
        # A mismatch here means every insert fails at runtime instead of now.
        assert row is not None and int(row[0]) == EMBEDDING_DIMENSIONS


class TestStoringChunks:
    def test_chunks_are_stored_and_read_back_in_order(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/a")
        repository = build_rag_repository(database)

        repository.replace_chunks(
            content_id,
            [
                ("first passage", ("Doc", "One"), 0, _vector(0.1)),
                ("second passage", ("Doc", "Two"), 1, _vector(0.9)),
            ],
        )

        stored = repository.list_chunks(content_id)
        database.close()
        assert [chunk.ordinal for chunk in stored] == [0, 1]
        assert stored[0].text == "first passage"
        assert stored[0].heading_trail == ("Doc", "One")

    def test_replacing_chunks_is_idempotent(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/idem")
        repository = build_rag_repository(database)
        batch = [("only passage", (), 0, _vector(0.5))]

        repository.replace_chunks(content_id, batch)
        repository.replace_chunks(content_id, batch)

        stored = repository.list_chunks(content_id)
        database.close()
        # Re-embedding a page must not fan out duplicate passages.
        assert len(stored) == 1

    def test_replacing_with_fewer_chunks_removes_the_extras(
        self, rag: Callable[[], PostgresDB]
    ) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/shrink")
        repository = build_rag_repository(database)
        repository.replace_chunks(
            content_id,
            [("a", (), 0, _vector(0.1)), ("b", (), 1, _vector(0.2))],
        )

        repository.replace_chunks(content_id, [("a only", (), 0, _vector(0.1))])

        stored = repository.list_chunks(content_id)
        database.close()
        # A shorter re-chunk must not leave orphaned passages that retrieval
        # would still cite.
        assert len(stored) == 1 and stored[0].text == "a only"

    def test_storing_no_chunks_clears_the_capture(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/clear")
        repository = build_rag_repository(database)
        repository.replace_chunks(content_id, [("a", (), 0, _vector(0.1))])

        repository.replace_chunks(content_id, [])

        stored = repository.list_chunks(content_id)
        database.close()
        assert stored == []


class TestCascade:
    """The reason vectors live in PostgreSQL rather than beside it."""

    def test_deleting_a_capture_removes_its_chunks(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/cascade")
        repository = build_rag_repository(database)
        repository.replace_chunks(content_id, [("passage", (), 0, _vector(0.4))])

        database.delete_scrap(content_id)

        remaining = repository.list_chunks(content_id)
        database.close()
        # Retrieval must never be able to cite a page that no longer exists.
        assert remaining == []


class TestVectorSearch:
    def test_search_ranks_the_nearest_passage_first(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/search")
        repository = build_rag_repository(database)
        repository.replace_chunks(
            content_id,
            [
                ("about cats", (), 0, _vector(0.0)),
                ("about dogs", (), 1, _vector(1.0)),
            ],
        )

        hits = repository.search(_vector(0.95), limit=2)

        database.close()
        assert [hit.text for hit in hits] == ["about dogs", "about cats"]

    def test_search_reports_the_source_capture_and_url(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/cited")
        repository = build_rag_repository(database)
        repository.replace_chunks(content_id, [("passage", ("Doc",), 0, _vector(0.5))])

        hit = repository.search(_vector(0.5), limit=1)[0]

        database.close()
        # A retrieved passage that cannot name its source cannot be cited.
        assert hit.content_id == content_id
        assert hit.url == "https://rag.test/cited"
        assert hit.heading_trail == ("Doc",)

    def test_search_scores_are_similarities_not_distances(
        self, rag: Callable[[], PostgresDB]
    ) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/score")
        repository = build_rag_repository(database)
        repository.replace_chunks(content_id, [("passage", (), 0, _vector(0.5))])

        exact = repository.search(_vector(0.5), limit=1)[0]

        database.close()
        # Higher must mean better, or every caller's threshold is inverted.
        assert 0.99 <= exact.score <= 1.0

    def test_search_honours_its_limit(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/limit")
        repository = build_rag_repository(database)
        repository.replace_chunks(
            content_id,
            [(f"passage {index}", (), index, _vector(index / 10)) for index in range(10)],
        )

        hits = repository.search(_vector(0.5), limit=3)

        database.close()
        assert len(hits) == 3

    def test_search_on_an_empty_index_returns_nothing(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()

        hits = build_rag_repository(database).search(_vector(0.5), limit=5)

        database.close()
        assert hits == []


class TestBackfillBookkeeping:
    def test_captures_without_chunks_are_listed_for_embedding(
        self, rag: Callable[[], PostgresDB]
    ) -> None:
        database = rag()
        first = _capture(database, "https://rag.test/pending/1")
        second = _capture(database, "https://rag.test/pending/2")
        repository = build_rag_repository(database)
        # Markdown is the input; a capture without it cannot be chunked well.
        from src.db.markdown_repositories import build_markdown_repository

        markdown = build_markdown_repository(database)
        markdown.store(first, "# One\n\nBody one.")
        markdown.store(second, "# Two\n\nBody two.")

        pending = repository.list_unembedded(limit=10)

        database.close()
        assert {content_id for content_id, _ in pending} == {first, second}

    def test_an_embedded_capture_is_not_listed_again(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()
        content_id = _capture(database, "https://rag.test/done")
        from src.db.markdown_repositories import build_markdown_repository

        build_markdown_repository(database).store(content_id, "# Done\n\nBody.")
        repository = build_rag_repository(database)
        repository.replace_chunks(content_id, [("passage", (), 0, _vector(0.5))])

        pending = repository.list_unembedded(limit=10)

        database.close()
        assert content_id not in {cid for cid, _ in pending}

    def test_a_capture_without_markdown_is_not_offered_for_embedding(
        self, rag: Callable[[], PostgresDB]
    ) -> None:
        database = rag()
        _capture(database, "https://rag.test/no-markdown")

        pending = build_rag_repository(database).list_unembedded(limit=10)

        database.close()
        # Embedding the flat text would defeat the point of Phase 1.
        assert pending == []

    def test_the_pending_count_tracks_progress(self, rag: Callable[[], PostgresDB]) -> None:
        database = rag()
        from src.db.markdown_repositories import build_markdown_repository

        markdown = build_markdown_repository(database)
        for index in range(3):
            content_id = _capture(database, f"https://rag.test/count/{index}")
            markdown.store(content_id, f"# Doc {index}\n\nBody.")
        repository = build_rag_repository(database)

        before = repository.count_unembedded()
        first = repository.list_unembedded(limit=1)[0][0]
        repository.replace_chunks(first, [("passage", (), 0, _vector(0.5))])
        after = repository.count_unembedded()

        database.close()
        assert (before, after) == (3, 2)
