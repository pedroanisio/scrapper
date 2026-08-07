"""Request and response models for crawl management.

Kept separate from ``src/api/schemas.py`` by the same convention the scheduler
and extractor surfaces follow.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, HttpUrl

from src.db.crawl_repositories import CrawlCaptureRow
from src.domain.crawl_job import CrawlJob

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

    @classmethod
    def from_crawl(cls, crawl: CrawlJob) -> CrawlResponse:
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
