"""Semantic search: one use case, three surfaces, one honest failure story.

The retrieval half of Phase 2's index. Every surface — REST, MCP, admin — must
answer the same question the same way, because an agent that gets different
results from the tool than the operator sees in the admin cannot be debugged.

Two properties matter more than ranking quality here:

1. **Every hit is citable.** A passage that cannot name the capture and URL it
   came from is unusable in Phase 4, where an answer must cite its sources.
2. **Unavailability is reported, never faked.** If the embedder is down or the
   index was never built, the surface says so. Returning an empty list would be
   indistinguishable from "nothing matched", and an operator would go looking
   for missing content instead of a stopped container.
"""

from collections.abc import Callable, Iterator, Sequence

import pytest
from fastapi.testclient import TestClient
from flask.testing import FlaskClient

from src.application.rag_use_cases import (
    RetrievalUnavailable,
    SearchHit,
    semantic_search,
)
from src.db.markdown_repositories import build_markdown_repository
from src.db.postgres_db import PostgresDB
from src.db.rag_repositories import ensure_rag_schema
from src.domain.capture_job import CaptureState
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.embeddings import EMBEDDING_DIMENSIONS, EmbeddingError

CORPUS = {
    "https://s.test/auth": "# Authentication\n\n## API keys\n\nSend the key in the header.",
    "https://s.test/crawl": "# Crawling\n\n## Robots\n\nrobots.txt is respected.",
}


def _drop_rag_index(database: PostgresDB) -> None:
    """Simulate an incomplete deployment whose installed RAG table is absent."""
    database.connection.execute("DROP TABLE capture_chunks")


class FakeEmbedder:
    """Maps text to a direction so nearness is predictable in tests."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.seen: list[str] = []

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.seen.extend(texts)
        if self.fail:
            raise EmbeddingError("backend down")
        vectors: list[list[float]] = []
        for text in texts:
            vector = [0.0] * EMBEDDING_DIMENSIONS
            # "auth"-ish text points one way, everything else the other.
            vector[0] = 1.0 if "key" in text.lower() or "auth" in text.lower() else 0.0
            vector[1] = 1.0 - vector[0]
            vectors.append(vector)
        return vectors

    def is_available(self) -> bool:
        return not self.fail


def _seed(database: PostgresDB) -> dict[str, int]:
    """Store and index the small corpus; return url -> content_id."""
    from src.workers.embed_worker import embed_capture

    ids: dict[str, int] = {}
    markdown = build_markdown_repository(database)
    for url, document in CORPUS.items():
        capture, _ = database.enqueue_capture(url)
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        stored = database.complete_capture(
            capture.id,
            CaptureObservation(
                requested_url=url,
                final_url=url,
                title="Doc",
                content="<h1>Doc</h1>",
                outcome=CaptureOutcome.CAPTURED,
                elapsed_seconds=0.1,
            ),
        )
        assert stored is not None
        database.store_extracted_text(stored.content_id, "flat")
        markdown.store(stored.content_id, document)
        embed_capture(stored.content_id, database=database, embedder=FakeEmbedder())
        ids[url] = stored.content_id
    return ids


@pytest.fixture
def indexed(new_database: Callable[[], PostgresDB]) -> Callable[[], PostgresDB]:
    database = new_database()
    ensure_rag_schema(database)
    _seed(database)
    database.close()
    return new_database


@pytest.fixture
def api_client(
    indexed: Callable[[], PostgresDB], monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """Capture router over an indexed schema, with a deterministic embedder."""
    yield from _api_client(indexed, monkeypatch)


@pytest.fixture
def api_client_without_index(
    new_database: Callable[[], PostgresDB], monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """Same router over an incomplete deployment missing its retrieval table."""
    database = new_database()
    _drop_rag_index(database)
    database.close()
    yield from _api_client(new_database, monkeypatch)


def _api_client(
    provider: Callable[[], PostgresDB], monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    from fastapi import FastAPI

    import src.api.routes as routes
    from src.api.routes import get_database, get_embedder, router

    database = provider()
    application = FastAPI()
    application.include_router(router, prefix="/api")

    async def inline(function: object, *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)  # type: ignore[operator]

    async def override_db() -> PostgresDB:
        return database

    async def override_embedder() -> FakeEmbedder:
        return FakeEmbedder()

    monkeypatch.setattr(routes, "run_in_threadpool", inline)
    application.dependency_overrides[get_database] = override_db
    application.dependency_overrides[get_embedder] = override_embedder
    yield TestClient(application)
    database.close()


@pytest.fixture
def admin_client(indexed: Callable[[], PostgresDB]) -> FlaskClient:
    return _admin_client(indexed)


@pytest.fixture
def admin_client_without_index(new_database: Callable[[], PostgresDB]) -> FlaskClient:
    database = new_database()
    _drop_rag_index(database)
    database.close()
    return _admin_client(new_database)


def _admin_client(provider: Callable[[], PostgresDB]) -> FlaskClient:
    import src.admin.app as admin_module

    application = admin_module.create_app()
    application.config.update(
        TESTING=True, DB_PROVIDER=provider, EMBEDDER_PROVIDER=lambda: FakeEmbedder()
    )
    return application.test_client()


class TestSemanticSearch:
    def test_a_query_returns_ranked_passages(self, indexed: Callable[[], PostgresDB]) -> None:
        database = indexed()

        hits = semantic_search(
            "how do I send my API key?", database=database, embedder=FakeEmbedder(), limit=5
        )

        database.close()
        assert hits, "an indexed corpus must answer a matching query"
        assert hits[0].url == "https://s.test/auth"

    def test_every_hit_can_be_cited(self, indexed: Callable[[], PostgresDB]) -> None:
        database = indexed()

        hit = semantic_search("API key", database=database, embedder=FakeEmbedder(), limit=1)[0]

        database.close()
        # Phase 4 composes answers from these; a hit that cannot name its source
        # is unusable there.
        assert isinstance(hit, SearchHit)
        assert hit.content_id > 0
        assert hit.url.startswith("https://")
        assert hit.text
        assert 0.0 <= hit.score <= 1.0

    def test_the_heading_trail_travels_with_the_hit(
        self, indexed: Callable[[], PostgresDB]
    ) -> None:
        database = indexed()

        hit = semantic_search("API key", database=database, embedder=FakeEmbedder(), limit=1)[0]

        database.close()
        assert hit.heading_trail == ("Authentication", "API keys")

    def test_the_limit_is_honoured(self, indexed: Callable[[], PostgresDB]) -> None:
        database = indexed()

        hits = semantic_search("anything", database=database, embedder=FakeEmbedder(), limit=1)

        database.close()
        assert len(hits) == 1

    def test_the_query_is_what_gets_embedded(self, indexed: Callable[[], PostgresDB]) -> None:
        database = indexed()
        embedder = FakeEmbedder()

        semantic_search("a distinctive query", database=database, embedder=embedder, limit=1)

        database.close()
        assert embedder.seen == ["a distinctive query"]

    def test_a_minimum_score_filters_weak_matches(self, indexed: Callable[[], PostgresDB]) -> None:
        database = indexed()

        hits = semantic_search(
            "API key",
            database=database,
            embedder=FakeEmbedder(),
            limit=10,
            min_score=0.99,
        )

        database.close()
        # A caller composing an answer needs to exclude passages that merely
        # ranked, rather than actually matched.
        assert all(hit.score >= 0.99 for hit in hits)


class TestRejectedInput:
    def test_an_empty_query_is_refused(self, indexed: Callable[[], PostgresDB]) -> None:
        database = indexed()

        with pytest.raises(ValueError):
            semantic_search("   ", database=database, embedder=FakeEmbedder(), limit=5)
        database.close()

    def test_a_non_positive_limit_is_refused(self, indexed: Callable[[], PostgresDB]) -> None:
        database = indexed()

        with pytest.raises(ValueError):
            semantic_search("q", database=database, embedder=FakeEmbedder(), limit=0)
        database.close()


class TestHonestUnavailability:
    """An empty list must never stand in for a broken dependency."""

    def test_a_missing_index_is_reported_not_silently_empty(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        _drop_rag_index(database)

        with pytest.raises(RetrievalUnavailable, match="not enabled"):
            semantic_search("q", database=database, embedder=FakeEmbedder(), limit=5)
        database.close()

    def test_an_embedder_failure_is_reported_not_silently_empty(
        self, indexed: Callable[[], PostgresDB]
    ) -> None:
        database = indexed()

        # Returning [] here would send an operator hunting for missing content
        # when the real problem is a stopped container.
        with pytest.raises(RetrievalUnavailable, match="embed"):
            semantic_search("q", database=database, embedder=FakeEmbedder(fail=True), limit=5)
        database.close()

    def test_an_empty_index_returns_no_hits_without_raising(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        database = new_database()
        ensure_rag_schema(database)

        # Enabled but nothing embedded yet is a real "no results", not a fault.
        assert semantic_search("q", database=database, embedder=FakeEmbedder(), limit=5) == []
        database.close()


class TestIndexStatus:
    """Operators and agents need to know whether an answer can be trusted."""

    def test_status_reports_readiness_and_size(self, indexed: Callable[[], PostgresDB]) -> None:
        from src.application.rag_use_cases import index_status

        database = indexed()

        status = index_status(database, embedder=FakeEmbedder())

        database.close()
        assert status.enabled is True
        assert status.embedded_chunks > 0
        assert status.pending_captures == 0
        assert status.embedder_available is True

    def test_status_reports_a_disabled_index_without_raising(
        self, new_database: Callable[[], PostgresDB]
    ) -> None:
        from src.application.rag_use_cases import index_status

        database = new_database()
        _drop_rag_index(database)

        status = index_status(database, embedder=FakeEmbedder())

        database.close()
        assert status.enabled is False
        assert status.embedded_chunks == 0

    def test_status_reports_an_unreachable_embedder(
        self, indexed: Callable[[], PostgresDB]
    ) -> None:
        from src.application.rag_use_cases import index_status

        database = indexed()

        status = index_status(database, embedder=FakeEmbedder(fail=True))

        database.close()
        # The index can be complete while search is impossible; a single
        # boolean would hide which half is broken.
        assert status.enabled is True
        assert status.embedder_available is False


class TestRestSurface:
    """GET /api/search/semantic — the surface an SDK or curl consumes."""

    def test_a_query_returns_cited_hits(
        self, api_client: object, indexed: Callable[[], PostgresDB]
    ) -> None:
        response = api_client.get("/api/search/semantic?q=API+key")  # type: ignore[attr-defined]

        assert response.status_code == 200
        body = response.json()
        assert body["query"] == "API key"
        assert body["results"], "an indexed corpus must answer a matching query"
        first = body["results"][0]
        assert first["url"] == "https://s.test/auth"
        assert first["content_id"] > 0
        assert first["heading_trail"] == ["Authentication", "API keys"]
        assert 0.0 <= first["score"] <= 1.0

    def test_the_limit_is_honoured_and_bounded(
        self, api_client: object, indexed: Callable[[], PostgresDB]
    ) -> None:
        response = api_client.get("/api/search/semantic?q=anything&limit=1")  # type: ignore[attr-defined]

        assert len(response.json()["results"]) == 1

    def test_an_absurd_limit_is_rejected_by_validation(
        self, api_client: object, indexed: Callable[[], PostgresDB]
    ) -> None:
        response = api_client.get("/api/search/semantic?q=x&limit=5000")  # type: ignore[attr-defined]

        assert response.status_code == 422

    def test_an_empty_query_is_rejected(
        self, api_client: object, indexed: Callable[[], PostgresDB]
    ) -> None:
        assert api_client.get("/api/search/semantic?q=").status_code == 422  # type: ignore[attr-defined]

    def test_results_carry_an_untrusted_content_marker(
        self, api_client: object, indexed: Callable[[], PostgresDB]
    ) -> None:
        body = api_client.get("/api/search/semantic?q=API+key").json()  # type: ignore[attr-defined]

        # Retrieved passages are third-party page text; a consumer that treats
        # them as instructions is the prompt-injection path this envelope warns
        # about, exactly as the MCP tools already do.
        assert body["trust"] == "untrusted-web-content"

    def test_a_disabled_index_answers_503_not_an_empty_list(
        self, api_client_without_index: object
    ) -> None:
        response = api_client_without_index.get("/api/search/semantic?q=x")  # type: ignore[attr-defined]

        # 200 with [] would read as "nothing matched" and send an operator
        # looking for missing content instead of a missing index.
        assert response.status_code == 503
        assert "not enabled" in response.json()["detail"]


class TestMcpSurface:
    def test_the_tool_is_registered_and_documented_in_its_schema(self) -> None:
        import asyncio

        from src.mcp_server.server import build_server

        tools = asyncio.run(build_server().list_tools())
        tool = next(t for t in tools if t.name == "search_semantic")

        properties = tool.inputSchema["properties"]
        assert "query" in properties
        assert "limit" in properties

    def test_the_tool_returns_cited_passages_in_a_provenance_envelope(
        self, indexed: Callable[[], PostgresDB]
    ) -> None:
        import asyncio

        from src.mcp_server.server import build_server

        database = indexed()
        server = build_server(
            database_provider=lambda: database,
            embedder_provider=lambda: FakeEmbedder(),
        )
        result = asyncio.run(server.call_tool("search_semantic", {"query": "API key", "limit": 3}))

        database.close()
        payload = result[1] if isinstance(result, tuple) else result
        assert payload["results"], "the tool must answer a matching query"
        assert payload["provenance"]["trust"] == "untrusted-web-content"
        assert payload["results"][0]["url"] == "https://s.test/auth"


class TestAdminSurface:
    def test_the_search_page_renders_with_no_query(self, admin_client: object) -> None:
        response = admin_client.get("/search")  # type: ignore[attr-defined]

        assert response.status_code == 200
        assert b"Semantic search" in response.data

    def test_a_query_lists_cited_passages(
        self, admin_client: object, indexed: Callable[[], PostgresDB]
    ) -> None:
        response = admin_client.get("/search?q=API+key")  # type: ignore[attr-defined]

        assert response.status_code == 200
        assert b"https://s.test/auth" in response.data
        assert b"Authentication" in response.data

    def test_a_disabled_index_explains_itself_rather_than_500ing(
        self, admin_client_without_index: object
    ) -> None:
        response = admin_client_without_index.get("/search?q=x")  # type: ignore[attr-defined]

        assert response.status_code == 200
        assert b"not enabled" in response.data
