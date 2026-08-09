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
    SitemapCrawlAcceptedResponse,
    SitemapCrawlCreateRequest,
    SitemapDocumentListResponse,
    SitemapDocumentResponse,
    SitemapEvidenceResponse,
)
from src.api.routes import DatabaseDependency
from src.application.crawl import resolve_crawl_request, start_crawl
from src.application.sitemap import start_sitemap_crawl
from src.config import settings
from src.db.crawl_repositories import (
    PostgresCrawlRepository,
    build_crawl_repository,
    ensure_crawl_schema,
)
from src.db.sitemap_repositories import (
    PostgresSitemapRepository,
    build_sitemap_repository,
    ensure_sitemap_schema,
)
from src.domain.capture_job import CaptureState
from src.domain.crawl_job import CrawlState, InvalidCrawlTransition

router = APIRouter()

CrawlRepo = PostgresCrawlRepository


def get_crawl_repository(database: DatabaseDependency) -> CrawlRepo:
    """Build a repository sharing the request-scoped adapter connection."""
    ensure_crawl_schema(database)
    return build_crawl_repository(database)


RepositoryDependency = Annotated[CrawlRepo, Depends(get_crawl_repository)]


def get_sitemap_repository(database: DatabaseDependency) -> PostgresSitemapRepository:
    """Build the optional sitemap repository on the request-scoped connection."""
    ensure_sitemap_schema(database)
    return build_sitemap_repository(database)


SitemapRepositoryDependency = Annotated[PostgresSitemapRepository, Depends(get_sitemap_repository)]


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
    seed_url = str(request.seed_url)
    try:
        scope, max_pages = resolve_crawl_request(
            seed_url=seed_url,
            max_depth=request.max_depth,
            scope_kind=request.scope_kind,
            scope_value=request.scope_value,
            max_pages=request.max_pages,
            max_depth_limit=settings.crawl_max_depth_limit,
            default_max_pages=settings.crawl_default_max_pages,
            max_pages_limit=settings.crawl_max_pages_limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    respect_robots = (
        settings.crawl_respect_robots if request.respect_robots is None else request.respect_robots
    )
    crawl, capture = await run_in_threadpool(
        start_crawl,
        seed_url=seed_url,
        max_depth=request.max_depth,
        scope=scope,
        max_pages=max_pages,
        database=database,
        crawl_repo=repository,
        respect_robots=respect_robots,
    )
    return CrawlAcceptedResponse(crawl=CrawlResponse.from_crawl(crawl), seed_capture_id=capture.id)


@router.post(
    "/crawls/sitemap",
    response_model=SitemapCrawlAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["crawls"],
)
async def create_sitemap_crawl(
    request: SitemapCrawlCreateRequest,
    repository: RepositoryDependency,
    sitemap_repository: SitemapRepositoryDependency,
) -> SitemapCrawlAcceptedResponse:
    """Queue a sitemap seed; workers recursively discover and enqueue its pages."""
    seed_url = str(request.sitemap_url)
    try:
        scope, max_pages = resolve_crawl_request(
            seed_url=seed_url,
            max_depth=request.max_depth,
            scope_kind=request.scope_kind,
            scope_value=request.scope_value,
            max_pages=request.max_pages,
            max_depth_limit=settings.crawl_max_depth_limit,
            default_max_pages=settings.crawl_default_max_pages,
            max_pages_limit=settings.crawl_max_pages_limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    respect_robots = (
        settings.crawl_respect_robots if request.respect_robots is None else request.respect_robots
    )
    crawl, document = await run_in_threadpool(
        start_sitemap_crawl,
        seed_url=seed_url,
        max_depth=request.max_depth,
        scope=scope,
        max_pages=max_pages,
        respect_robots=respect_robots,
        max_documents=request.max_documents,
        max_entries_per_document=request.max_entries_per_document,
        max_document_bytes=request.max_document_bytes,
        crawl_repo=repository,
        sitemap_repo=sitemap_repository,
    )
    return SitemapCrawlAcceptedResponse(
        crawl=CrawlResponse.from_crawl(crawl), seed_document_id=document.id
    )


@router.get("/crawls", response_model=CrawlListResponse, tags=["crawls"])
async def list_crawls(repository: RepositoryDependency) -> CrawlListResponse:
    """List every crawl, newest first."""
    crawls = await run_in_threadpool(repository.list_all)
    # One aggregate for the whole page rather than a count per crawl.
    parked = await run_in_threadpool(repository.awaiting_human_counts)
    return CrawlListResponse(
        crawls=[CrawlResponse.from_crawl(c, awaiting_human=parked.get(c.id, 0)) for c in crawls],
        total=len(crawls),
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
        crawl=CrawlResponse.from_crawl(
            crawl, awaiting_human=state_counts.get(CaptureState.AWAITING_HUMAN.value, 0)
        ),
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


@router.get(
    "/crawls/{crawl_id}/sitemaps",
    response_model=SitemapDocumentListResponse,
    tags=["crawls"],
)
async def list_crawl_sitemaps(
    crawl_id: Annotated[int, Path(gt=0)],
    repository: RepositoryDependency,
    sitemap_repository: SitemapRepositoryDependency,
    page: Annotated[int, Query(gt=0)] = 1,
    per_page: Annotated[int, Query(gt=0, le=200)] = 50,
) -> SitemapDocumentListResponse:
    """Return sitemap lineage and aggregate discovery decisions for one crawl."""
    crawl = await run_in_threadpool(repository.get, crawl_id)
    config = await run_in_threadpool(sitemap_repository.get_config, crawl_id)
    if crawl is None or config is None:
        raise HTTPException(status_code=404, detail="Sitemap crawl not found")
    documents = await run_in_threadpool(sitemap_repository.list_documents, crawl_id, page, per_page)
    evidence = await run_in_threadpool(sitemap_repository.get_evidence, crawl_id)
    return SitemapDocumentListResponse(
        documents=[SitemapDocumentResponse.from_document(document) for document in documents],
        evidence=SitemapEvidenceResponse.from_evidence(evidence),
        total=evidence.documents_total,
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
