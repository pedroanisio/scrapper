"""Semantic search over the capture index.

One use case behind three surfaces — REST, MCP and the admin — because an agent
that gets different results from a tool than an operator sees on a page cannot
be debugged. Ranking, filtering and failure semantics live here; the surfaces
only translate.

The failure story is the load-bearing part. Retrieval has two dependencies that
can be absent independently: the index may never have been built, and the
embedding backend may be unreachable. Both are reported as
:class:`RetrievalUnavailable` rather than an empty result, because an empty
result is indistinguishable from "nothing matched" — and an operator seeing
"no results" goes looking for missing content instead of a stopped container.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

from src.db.database import IDatabase
from src.db.rag_repositories import build_rag_repository, rag_schema_exists

logger = logging.getLogger(__name__)

#: Passages returned when a caller does not say. Small enough to fit an answer
#: prompt in Phase 4, large enough that a good passage is unlikely to be cut.
DEFAULT_SEARCH_LIMIT = 8

#: Upper bound on one request, so a caller cannot ask for the whole index.
MAX_SEARCH_LIMIT = 50


class RetrievalUnavailable(RuntimeError):
    """Search could not run because a dependency is missing or unreachable."""


class Embedder(Protocol):  # pragma: no cover - structural boundary
    """The embedding surface search needs."""

    def embed(self, texts: list[str]) -> list[list[float]]: ...

    def is_available(self) -> bool: ...


@dataclass(frozen=True)
class SearchHit:
    """One retrieved passage, carrying everything needed to cite it."""

    content_id: int
    url: str
    ordinal: int
    text: str
    heading_trail: tuple[str, ...]
    score: float

    @property
    def section(self) -> str:
        """Render the heading trail as a readable breadcrumb."""
        return " > ".join(self.heading_trail)


@dataclass(frozen=True)
class IndexStatus:
    """Whether retrieval can answer, and how completely.

    ``enabled`` and ``embedder_available`` are separate because they fail
    independently: a fully built index is unsearchable with the model down, and
    a reachable model retrieves nothing from an index that was never built.
    Collapsing them into one boolean would hide which half to fix.
    """

    enabled: bool
    embedded_chunks: int
    pending_captures: int
    embedder_available: bool

    @property
    def is_ready(self) -> bool:
        """Report whether a search issued now could return a real answer."""
        return self.enabled and self.embedder_available and self.embedded_chunks > 0


def semantic_search(
    query: str,
    *,
    database: IDatabase,
    embedder: Embedder,
    limit: int = DEFAULT_SEARCH_LIMIT,
    min_score: float = 0.0,
) -> list[SearchHit]:
    """Return passages semantically nearest to ``query``, best first.

    Raises :class:`RetrievalUnavailable` when the index does not exist or the
    embedding backend cannot answer. Raises :class:`ValueError` for a query or
    limit the caller could have validated.
    """
    text = query.strip()
    if not text:
        raise ValueError("Query must not be empty")
    if limit <= 0:
        raise ValueError("Limit must be positive")
    bounded = min(limit, MAX_SEARCH_LIMIT)

    if not rag_schema_exists(database):
        raise RetrievalUnavailable(
            "Semantic search is not enabled: the retrieval index has not been created."
        )
    try:
        vectors = embedder.embed([text])
    except Exception as exc:
        # The query itself could not be embedded, so there is nothing to search
        # with. Reporting this as "no results" would misdirect every diagnosis.
        raise RetrievalUnavailable(f"Could not embed the query: {exc}") from exc
    if not vectors:
        raise RetrievalUnavailable("The embedding backend returned no query vector.")

    hits = build_rag_repository(database).search(vectors[0], limit=bounded)
    return [
        SearchHit(
            content_id=hit.content_id,
            url=hit.url,
            ordinal=hit.ordinal,
            text=hit.text,
            heading_trail=hit.heading_trail,
            score=hit.score,
        )
        for hit in hits
        if hit.score >= min_score
    ]


def index_status(database: IDatabase, *, embedder: Embedder) -> IndexStatus:
    """Report whether retrieval can answer, without raising.

    Callers use this to decide whether to offer search at all, so it answers a
    question rather than propagating a failure.
    """
    if not rag_schema_exists(database):
        return IndexStatus(
            enabled=False,
            embedded_chunks=0,
            pending_captures=0,
            embedder_available=False,
        )
    repository = build_rag_repository(database)
    return IndexStatus(
        enabled=True,
        embedded_chunks=repository.count_chunks(),
        pending_captures=repository.count_unembedded(),
        embedder_available=embedder.is_available(),
    )
