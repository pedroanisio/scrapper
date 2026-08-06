"""REST surface for depth-bounded crawl management.

Thin adapter over the crawl repository and the shared crawl use cases: handlers
resolve scope, enforce the configured depth and page ceilings, and translate
domain errors to HTTP statuses. Rendering and link expansion happen off-request
in the capture and extraction workers, so these endpoints never block on a
browser.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from fastapi.concurrency import run_in_threadpool

from src.api.crawl_schemas import (
    CrawlAcceptedResponse,
    CrawlCaptureListResponse,
    CrawlCaptureResponse,
    CrawlCreateRequest,
    CrawlDetailResponse,
    CrawlListResponse,
    CrawlResponse,
)
from src.api.routes import DatabaseDependency
from src.application.crawl import start_crawl
from src.config import settings
from src.db.crawl_repositories import (
    PostgresCrawlRepository,
    SqliteCrawlRepository,
    build_crawl_repository,
    ensure_crawl_schema,
)
from src.domain.crawl_job import CrawlState, InvalidCrawlTransition
from src.domain.scoping import InvalidUrlScope, ScopeKind, UrlScope
from src.services.crawl_policy import registrable_domain

router = APIRouter()

CrawlRepo = SqliteCrawlRepository | PostgresCrawlRepository


def get_crawl_repository(database: DatabaseDependency) -> CrawlRepo:
    """Build a repository sharing the request-scoped adapter connection."""
    ensure_crawl_schema(database)
    return build_crawl_repository(database)


RepositoryDependency = Annotated[CrawlRepo, Depends(get_crawl_repository)]


def _resolve_scope(request: CrawlCreateRequest, seed_url: str) -> UrlScope:
    """Return the crawl's scope, defaulting to the seed's registrable domain."""
    if request.scope_kind is not None or request.scope_value is not None:
        if request.scope_kind is None or request.scope_value is None:
            raise HTTPException(
                status_code=422,
                detail="scope_kind and scope_value must be supplied together",
            )
        try:
            return UrlScope(ScopeKind(request.scope_kind), request.scope_value)
        except InvalidUrlScope as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    domain = registrable_domain(seed_url)
    if not domain:
        raise HTTPException(status_code=422, detail="Cannot derive a scope from the seed URL")
    return UrlScope(ScopeKind.DOMAIN, domain)


@router.post(
    "/crawls",
    response_model=CrawlAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["crawls"],
)
async def create_crawl(
    request: CrawlCreateRequest,
    database: DatabaseDependency,
    repository: RepositoryDependency,
) -> CrawlAcceptedResponse:
    """Start a crawl: enqueue the seed and let the workers expand it in scope."""
    if request.max_depth > settings.crawl_max_depth_limit:
        raise HTTPException(
            status_code=422,
            detail=f"max_depth exceeds the configured limit of {settings.crawl_max_depth_limit}",
        )
    max_pages = request.max_pages or settings.crawl_default_max_pages
    if max_pages > settings.crawl_max_pages_limit:
        raise HTTPException(
            status_code=422,
            detail=f"max_pages exceeds the configured limit of {settings.crawl_max_pages_limit}",
        )

    seed_url = str(request.seed_url)
    scope = _resolve_scope(request, seed_url)

    crawl, capture = await run_in_threadpool(
        start_crawl,
        seed_url=seed_url,
        max_depth=request.max_depth,
        scope=scope,
        max_pages=max_pages,
        database=database,
        crawl_repo=repository,
    )
    return CrawlAcceptedResponse(crawl=CrawlResponse.from_crawl(crawl), seed_capture_id=capture.id)


@router.get("/crawls", response_model=CrawlListResponse, tags=["crawls"])
async def list_crawls(repository: RepositoryDependency) -> CrawlListResponse:
    """List every crawl, newest first."""
    crawls = await run_in_threadpool(repository.list_all)
    return CrawlListResponse(
        crawls=[CrawlResponse.from_crawl(c) for c in crawls], total=len(crawls)
    )


@router.get("/crawls/{crawl_id}", response_model=CrawlDetailResponse, tags=["crawls"])
async def get_crawl(
    crawl_id: Annotated[int, Path(gt=0)], repository: RepositoryDependency
) -> CrawlDetailResponse:
    """Return one crawl's configuration and derived progress counts."""
    crawl = await run_in_threadpool(repository.get, crawl_id)
    if crawl is None:
        raise HTTPException(status_code=404, detail="Crawl not found")
    urls_total = await run_in_threadpool(repository.count_urls, crawl_id)
    state_counts = await run_in_threadpool(repository.state_counts, crawl_id)
    return CrawlDetailResponse(
        crawl=CrawlResponse.from_crawl(crawl),
        urls_total=urls_total,
        state_counts=state_counts,
    )


@router.get(
    "/crawls/{crawl_id}/captures",
    response_model=CrawlCaptureListResponse,
    tags=["crawls"],
)
async def list_crawl_captures(
    crawl_id: Annotated[int, Path(gt=0)],
    repository: RepositoryDependency,
    page: Annotated[int, Query(gt=0)] = 1,
    per_page: Annotated[int, Query(gt=0, le=200)] = 50,
) -> CrawlCaptureListResponse:
    """Return a page of the crawl's admitted URLs, ordered by depth."""
    crawl = await run_in_threadpool(repository.get, crawl_id)
    if crawl is None:
        raise HTTPException(status_code=404, detail="Crawl not found")
    rows = await run_in_threadpool(repository.list_captures, crawl_id, page, per_page)
    return CrawlCaptureListResponse(
        captures=[CrawlCaptureResponse.from_row(row) for row in rows],
        total=len(rows),
        page=page,
        per_page=per_page,
    )


@router.delete("/crawls/{crawl_id}", response_model=CrawlResponse, tags=["crawls"])
async def cancel_crawl(
    crawl_id: Annotated[int, Path(gt=0)], repository: RepositoryDependency
) -> CrawlResponse:
    """Cancel a running crawl; already-queued captures still finish rendering."""
    crawl = await run_in_threadpool(repository.get, crawl_id)
    if crawl is None:
        raise HTTPException(status_code=404, detail="Crawl not found")
    try:
        cancelled = await run_in_threadpool(repository.set_state, crawl_id, CrawlState.CANCELLED)
    except InvalidCrawlTransition as exc:
        raise HTTPException(status_code=409, detail="Crawl is already finished") from exc
    assert cancelled is not None
    return CrawlResponse.from_crawl(cancelled)
