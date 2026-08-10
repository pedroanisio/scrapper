import logging
from collections.abc import Iterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from fastapi.concurrency import run_in_threadpool
from pydantic import HttpUrl

from src.api.schemas import (
    CaptureMetadataResponse,
    ScrapeAcceptedResponse,
    ScrapeRequest,
    SearchResponse,
    SemanticHitResponse,
    SemanticSearchResponse,
    StoredScrapeResponse,
    TextContentResponse,
    TextFormat,
)
from src.application.rag_use_cases import RetrievalUnavailable, semantic_search
from src.config import settings
from src.db.database import IDatabase, ScrapRow
from src.db.factory import DatabaseFactory
from src.db.markdown_repositories import build_markdown_repository
from src.services.capture_client import CaptureGateway, build_capture_gateway
from src.services.embeddings import OllamaEmbedder
from src.services.evidence_store import EvidenceSink, build_evidence_store
from src.services.network_policy import PublicNetworkPolicy, UnsafeDestination
from src.services.telemetry import capture_context

router = APIRouter()
logger = logging.getLogger(__name__)


class ScrapeError(RuntimeError):
    """The requested page could not be rendered or captured."""


def get_database() -> Iterator[IDatabase]:
    """Yield one database adapter per request and always close it."""
    database = DatabaseFactory.from_settings(settings)
    try:
        yield database
    finally:
        database.close()


def get_embedder() -> OllamaEmbedder:
    """Build the configured embedding client for query embedding."""
    return OllamaEmbedder(
        base_url=str(settings.ollama_base_url),
        model=settings.embedding_model,
        timeout=settings.embedding_request_timeout,
    )


def get_capture_gateway() -> CaptureGateway:
    """Build the configured local or isolated capture boundary."""
    return build_capture_gateway(settings)


def get_evidence_store() -> EvidenceSink:
    """Build the configured evidence store for reading retained screenshots."""
    return build_evidence_store(
        endpoint=settings.minio_endpoint,
        access_key=settings.minio_root_user,
        secret_key=settings.minio_root_password.get_secret_value(),
        bucket=settings.minio_bucket,
        secure=settings.minio_secure,
        url_ttl_seconds=settings.evidence_url_ttl_seconds,
    )


DatabaseDependency = Annotated[IDatabase, Depends(get_database)]
CaptureGatewayDependency = Annotated[CaptureGateway, Depends(get_capture_gateway)]
EvidenceStoreDependency = Annotated[EvidenceSink, Depends(get_evidence_store)]
EmbedderDependency = Annotated[OllamaEmbedder, Depends(get_embedder)]


def validate_public_url(url: str) -> None:
    """Reject unresolved or non-public destinations to limit SSRF exposure."""
    try:
        PublicNetworkPolicy().validate(url)
    except UnsafeDestination as exc:
        raise ScrapeError(str(exc)) from exc


@router.post(
    "/scrape",
    response_model=ScrapeAcceptedResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["captures"],
)
async def scrape(
    request: ScrapeRequest,
    database: DatabaseDependency,
) -> ScrapeAcceptedResponse:
    """Queue a capture and return immediately.

    Rendering takes seconds to minutes, so it runs in the capture worker rather
    than on this request. The capture row and its dispatch event commit
    together; poll ``GET /captures/{capture_id}`` for the terminal outcome.
    """
    capture, _event_id = await run_in_threadpool(database.enqueue_capture, str(request.url))
    with capture_context(capture.id):
        logger.info("Accepted capture %s for asynchronous rendering", capture.id)
    return ScrapeAcceptedResponse(
        capture_id=capture.id,
        state=capture.state,
        url=request.url,
        capture=CaptureMetadataResponse.from_record(capture),
    )


@router.get(
    "/captures/{capture_id}",
    response_model=CaptureMetadataResponse,
    response_model_exclude_none=True,
    tags=["captures"],
)
async def get_capture_status(
    capture_id: Annotated[int, Path(gt=0)],
    database: DatabaseDependency,
    evidence: EvidenceStoreDependency,
) -> CaptureMetadataResponse:
    """Return the current persisted workflow state and sanitized evidence.

    When the capture failed and a screenshot was retained, ``screenshot_url``
    carries a short-lived link to it.
    """
    capture = await run_in_threadpool(database.get_capture, capture_id)
    if capture is None:
        raise HTTPException(status_code=404, detail="Capture not found")
    screenshot_url = await run_in_threadpool(evidence.presigned_url, capture.screenshot_key)
    return CaptureMetadataResponse.from_record(capture, screenshot_url=screenshot_url)


def _response_from_row(row: ScrapRow) -> StoredScrapeResponse:
    return StoredScrapeResponse(content_id=row[0], url=row[1], content=row[2])


@router.get("/search", response_model=SearchResponse, tags=["captures"])
async def search(
    database: DatabaseDependency,
    url: Annotated[str | None, Query(min_length=1)] = None,
    page: Annotated[int, Query(gt=0)] = 1,
    per_page: Annotated[int, Query(gt=0, le=100)] = 10,
) -> SearchResponse:
    """Search stored captures with stable pagination and a full match count."""
    if url is None:
        rows = await run_in_threadpool(database.get_all_scraps, page, per_page)
    else:
        rows = await run_in_threadpool(database.search_scrap_by_url, url, page, per_page)
    total = await run_in_threadpool(database.count_scraps, url)
    return SearchResponse(
        scraps=[_response_from_row(row) for row in rows],
        total=total,
        page=page,
        per_page=per_page,
    )


@router.get("/text-content", response_model=TextContentResponse, tags=["captures"])
async def get_text_content(
    database: DatabaseDependency,
    url: HttpUrl | None = None,
    content_id: Annotated[int | None, Query(gt=0)] = None,
    format: Annotated[
        TextFormat,
        Query(description="`text` for flat extracted text, `markdown` for structured markdown"),
    ] = TextFormat.TEXT,
) -> TextContentResponse:
    """Retrieve extracted text by original URL or capture identifier.

    ``format=markdown`` returns the structured rendering — headings, lists,
    links and code fences preserved — which is what a chunker or an LLM should
    be given. It is a distinct representation, not a formatting flag: a capture
    processed before markdown existed answers 404 rather than degrading to the
    flat text.
    """
    if url is None and content_id is None:
        raise HTTPException(status_code=400, detail="Either url or content_id must be provided")

    # Built only when markdown is actually asked for: the repository reaches
    # past the IDatabase protocol to the raw connection, and a text request
    # must not require an adapter to expose one.
    wants_markdown = format is TextFormat.MARKDOWN
    if url is not None:
        by_url = (
            build_markdown_repository(database).get_by_url
            if wants_markdown
            else database.get_text_content_by_url
        )
        text_content = await run_in_threadpool(by_url, str(url))
        response_url: str | HttpUrl = url
    else:
        assert content_id is not None
        by_id = (
            build_markdown_repository(database).get
            if wants_markdown
            else database.get_extracted_text
        )
        text_content = await run_in_threadpool(by_id, content_id)
        response_url = await run_in_threadpool(database.get_scrap_url, content_id) or ""

    if not text_content or not response_url:
        # A 404 rather than falling back to the flat text: silently serving
        # unstructured text as markdown would corrupt a downstream chunker,
        # which cannot tell the difference.
        detail = (
            "Markdown has not been generated for this capture"
            if wants_markdown
            else "Text content not found"
        )
        raise HTTPException(status_code=404, detail=detail)
    return TextContentResponse(url=response_url, text_content=text_content, format=format)


@router.get("/search/semantic", response_model=SemanticSearchResponse, tags=["captures"])
async def search_semantic(
    database: DatabaseDependency,
    embedder: EmbedderDependency,
    q: Annotated[str, Query(min_length=1, description="Natural-language query")],
    limit: Annotated[int, Query(gt=0, le=50)] = 8,
    min_score: Annotated[float, Query(ge=0.0, le=1.0)] = 0.0,
) -> SemanticSearchResponse:
    """Search captured pages by meaning and return citable passages.

    Each hit names the capture, its URL and the heading trail the passage came
    from, so a caller can quote it with attribution.

    Answers ``503`` rather than an empty list when the index does not exist or
    the embedding backend is unreachable: ``200 []`` would read as "nothing
    matched" and send an operator looking for missing content instead of a
    stopped service.
    """
    try:
        hits = await run_in_threadpool(
            semantic_search,
            q,
            database=database,
            embedder=embedder,
            limit=limit,
            min_score=min_score,
        )
    except RetrievalUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return SemanticSearchResponse(
        query=q,
        results=[
            SemanticHitResponse(
                content_id=hit.content_id,
                url=hit.url,
                ordinal=hit.ordinal,
                text=hit.text,
                heading_trail=list(hit.heading_trail),
                score=hit.score,
            )
            for hit in hits
        ],
    )
