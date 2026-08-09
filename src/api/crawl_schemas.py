"""Request and response models for crawl management.

Kept separate from ``src/api/schemas.py`` by the same convention the scheduler
and extractor surfaces follow.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, HttpUrl

from src.db.crawl_repositories import CrawlCaptureRow
from src.domain.crawl_job import CrawlJob
from src.domain.sitemap import SitemapDocument, SitemapEvidence

ScopeKindLiteral = Literal["exact", "domain", "pattern"]


class CrawlCreateRequest(BaseModel):
    """Start a depth-bounded crawl from a seed URL.

    ``max_depth`` is the number of link-following hops from the seed (0 captures
    only the seed). Scope defaults to the seed's registrable domain — a
    same-site crawl — when ``scope_kind``/``scope_value`` are omitted. Depth and
    page ceilings are enforced against configuration in the route.
    """

    seed_url: HttpUrl
    max_depth: int = Field(ge=0)
    scope_kind: ScopeKindLiteral | None = None
    scope_value: str | None = None
    max_pages: int | None = Field(default=None, gt=0)
    respect_robots: bool | None = Field(
        default=None,
        description="Honor robots.txt Disallow rules and Crawl-delay; defaults to server config",
    )


class CrawlResponse(BaseModel):
    """A crawl's configuration and lifecycle state."""

    crawl_id: int = Field(gt=0)
    seed_url: HttpUrl
    max_depth: int = Field(ge=0)
    scope_kind: ScopeKindLiteral
    scope_value: str
    max_pages: int = Field(gt=0)
    respect_robots: bool
    state: str
    created_at: str
    updated_at: str
    awaiting_human: int = Field(
        default=0,
        ge=0,
        description=(
            "Captures in this crawl parked on an anti-bot challenge or login, "
            "waiting for an operator. A running crawl with a non-zero count is "
            "blocked on a human, not on the workers: resolve the interaction "
            "sessions to let its frontier grow again."
        ),
    )

    @classmethod
    def from_crawl(cls, crawl: CrawlJob, *, awaiting_human: int = 0) -> CrawlResponse:
        return cls(
            crawl_id=crawl.id,
            seed_url=HttpUrl(crawl.seed_url),
            max_depth=crawl.max_depth,
            scope_kind=crawl.scope.kind.value,
            scope_value=crawl.scope.value,
            max_pages=crawl.max_pages,
            respect_robots=crawl.respect_robots,
            state=crawl.state.value,
            created_at=str(crawl.created_at),
            updated_at=str(crawl.updated_at),
            awaiting_human=awaiting_human,
        )


class CrawlAcceptedResponse(BaseModel):
    """A crawl accepted for asynchronous execution.

    The seed is queued as an ordinary capture; poll ``GET /crawls/{crawl_id}``
    and ``GET /crawls/{crawl_id}/captures`` for progress.
    """

    crawl: CrawlResponse
    seed_capture_id: int = Field(gt=0)


class CrawlListResponse(BaseModel):
    """Every crawl, newest first."""

    crawls: list[CrawlResponse]
    total: int = Field(ge=0)


class CrawlDetailResponse(BaseModel):
    """A crawl plus derived progress across its admitted URLs."""

    crawl: CrawlResponse
    urls_total: int = Field(ge=0)
    state_counts: dict[str, int]


class CrawlCaptureResponse(BaseModel):
    """One admitted crawl URL and the capture that renders it."""

    url: HttpUrl
    depth: int = Field(ge=0)
    parent_capture_id: int | None = Field(default=None, gt=0)
    capture_id: int | None = Field(default=None, gt=0)
    capture_state: str | None = None

    @classmethod
    def from_row(cls, row: CrawlCaptureRow) -> CrawlCaptureResponse:
        return cls(
            url=HttpUrl(row.url),
            depth=row.depth,
            parent_capture_id=row.parent_capture_id,
            capture_id=row.capture_id,
            capture_state=row.capture_state,
        )


class CrawlCaptureListResponse(BaseModel):
    """A page of a crawl's admitted URLs."""

    captures: list[CrawlCaptureResponse]
    total: int = Field(ge=0)
    page: int = Field(gt=0)
    per_page: int = Field(gt=0, le=200)


class SitemapCrawlCreateRequest(BaseModel):
    """Start a bounded crawl whose initial page frontier comes from sitemap XML."""

    sitemap_url: HttpUrl
    max_depth: int = Field(default=0, ge=0)
    scope_kind: ScopeKindLiteral | None = None
    scope_value: str | None = None
    max_pages: int | None = Field(default=None, gt=0)
    respect_robots: bool | None = None
    max_documents: int = Field(default=1000, ge=1, le=10_000)
    max_entries_per_document: int = Field(default=50_000, ge=1, le=50_000)
    max_document_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)


class SitemapCrawlAcceptedResponse(BaseModel):
    """A sitemap crawl accepted for asynchronous document discovery."""

    crawl: CrawlResponse
    seed_document_id: int = Field(gt=0)


class SitemapDocumentResponse(BaseModel):
    """One sitemap document with durable parent-child provenance and evidence."""

    id: int = Field(gt=0)
    url: HttpUrl
    parent_document_id: int | None = Field(default=None, gt=0)
    depth: int = Field(ge=0)
    kind: str | None
    state: str
    locations_discovered: int = Field(ge=0)
    documents_enqueued: int = Field(ge=0)
    pages_enqueued: int = Field(ge=0)
    duplicates: int = Field(ge=0)
    rejected: int = Field(ge=0)
    robots_blocked: int = Field(ge=0)
    truncated: bool
    error_code: str | None
    message: str | None

    @classmethod
    def from_document(cls, document: SitemapDocument) -> SitemapDocumentResponse:
        return cls(
            id=document.id,
            url=HttpUrl(document.url),
            parent_document_id=document.parent_document_id,
            depth=document.depth,
            kind=None if document.kind is None else document.kind.value,
            state=document.state.value,
            locations_discovered=document.locations_discovered,
            documents_enqueued=document.documents_enqueued,
            pages_enqueued=document.pages_enqueued,
            duplicates=document.duplicates,
            rejected=document.rejected,
            robots_blocked=document.robots_blocked,
            truncated=document.truncated,
            error_code=document.error_code,
            message=document.message,
        )


class SitemapEvidenceResponse(BaseModel):
    """Aggregate operator evidence across every document in a sitemap crawl."""

    documents_total: int = Field(ge=0)
    state_counts: dict[str, int]
    kind_counts: dict[str, int]
    document_urls_discovered: int = Field(ge=0)
    page_urls_discovered: int = Field(ge=0)
    documents_enqueued: int = Field(ge=0)
    pages_enqueued: int = Field(ge=0)
    duplicates: int = Field(ge=0)
    rejected: int = Field(ge=0)
    robots_blocked: int = Field(ge=0)
    truncated_documents: int = Field(ge=0)
    errors: int = Field(ge=0)

    @classmethod
    def from_evidence(cls, evidence: SitemapEvidence) -> SitemapEvidenceResponse:
        return cls(**evidence.__dict__)


class SitemapDocumentListResponse(BaseModel):
    """A document page plus aggregate sitemap discovery evidence."""

    documents: list[SitemapDocumentResponse]
    evidence: SitemapEvidenceResponse
    total: int = Field(ge=0)
    page: int = Field(gt=0)
    per_page: int = Field(gt=0, le=200)
