from collections.abc import Iterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from fastapi.concurrency import run_in_threadpool
from pydantic import HttpUrl

from src.api.schemas import (
    CaptureErrorResponse,
    CaptureMetadataResponse,
    MessageErrorResponse,
    ScrapeRequest,
    ScrapeResponse,
    SearchResponse,
    StoredScrapeResponse,
    TextContentResponse,
)
from src.config import settings
from src.db.database import IDatabase, ScrapRow
from src.db.factory import DatabaseFactory
from src.domain.capture_job import CaptureState
from src.services.capture import CaptureOutcome
from src.services.capture_client import CaptureGateway, build_capture_gateway
from src.services.network_policy import PublicNetworkPolicy, UnsafeDestination

router = APIRouter()


class ScrapeError(RuntimeError):
    """The requested page could not be rendered or captured."""


def get_database() -> Iterator[IDatabase]:
    """Yield one database adapter per request and always close it."""
    database = DatabaseFactory.from_settings(settings)
    try:
        yield database
    finally:
        database.close()


def get_capture_gateway() -> CaptureGateway:
    """Build the configured local or isolated capture boundary."""
    return build_capture_gateway(settings)


DatabaseDependency = Annotated[IDatabase, Depends(get_database)]
CaptureGatewayDependency = Annotated[CaptureGateway, Depends(get_capture_gateway)]


def validate_public_url(url: str) -> None:
    """Reject unresolved or non-public destinations to limit SSRF exposure."""
    try:
        PublicNetworkPolicy().validate(url)
    except UnsafeDestination as exc:
        raise ScrapeError(str(exc)) from exc


# 409 is reserved for duplicate content; upstream refusals (including anti-bot
# challenges) map to 502 so clients can dispatch on status code alone.
_CAPTURE_FAILURE_STATUS = {
    CaptureOutcome.BLOCKED_BY_POLICY: status.HTTP_400_BAD_REQUEST,
    CaptureOutcome.CHALLENGE_DETECTED: status.HTTP_502_BAD_GATEWAY,
    CaptureOutcome.DEADLINE_EXCEEDED: status.HTTP_504_GATEWAY_TIMEOUT,
    CaptureOutcome.NAVIGATION_FAILED: status.HTTP_502_BAD_GATEWAY,
    CaptureOutcome.CAPTURE_FAILED: status.HTTP_502_BAD_GATEWAY,
}


@router.post(
    "/scrape",
    response_model=ScrapeResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    tags=["captures"],
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": CaptureErrorResponse},
        status.HTTP_409_CONFLICT: {"model": MessageErrorResponse},
        status.HTTP_502_BAD_GATEWAY: {"model": CaptureErrorResponse},
        status.HTTP_504_GATEWAY_TIMEOUT: {"model": CaptureErrorResponse},
    },
)
async def scrape(
    request: ScrapeRequest,
    database: DatabaseDependency,
    capture_gateway: CaptureGatewayDependency,
) -> ScrapeResponse:
    """Capture a URL and atomically persist its HTML plus extraction event."""
    requested_url = str(request.url)
    capture = await run_in_threadpool(database.create_capture, requested_url)
    await run_in_threadpool(database.transition_capture, capture.id, CaptureState.NAVIGATING)
    observation = await run_in_threadpool(
        capture_gateway.capture,
        requested_url,
    )
    if observation.outcome is not CaptureOutcome.CAPTURED:
        terminal_state = (
            CaptureState.CHALLENGE
            if observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
            else CaptureState.FAILED
        )
        capture = await run_in_threadpool(
            database.transition_capture,
            capture.id,
            terminal_state,
            outcome=observation.outcome,
            final_url=observation.final_url,
            title=observation.title,
            elapsed_seconds=observation.elapsed_seconds,
            content_sha256=observation.content_sha256,
            error_code=observation.error_code,
            message=observation.message,
        )
        detail = CaptureMetadataResponse.from_record(capture).model_dump(
            mode="json", exclude_none=True
        )
        raise HTTPException(
            status_code=_CAPTURE_FAILURE_STATUS[observation.outcome],
            detail=detail,
        )
    assert observation.content is not None
    content = observation.content

    stored = await run_in_threadpool(database.complete_capture, capture.id, observation)
    if stored is None:
        await run_in_threadpool(
            database.transition_capture,
            capture.id,
            CaptureState.FAILED,
            outcome=observation.outcome,
            final_url=observation.final_url,
            title=observation.title,
            elapsed_seconds=observation.elapsed_seconds,
            content_sha256=observation.content_sha256,
            error_code="duplicate_content",
            message="Content already exists.",
        )
        raise HTTPException(status_code=409, detail="Content already exists")
    stored_capture = await run_in_threadpool(database.get_capture, capture.id)
    assert stored_capture is not None

    return ScrapeResponse(
        content_id=stored.content_id,
        capture_id=stored_capture.id,
        state=stored_capture.state,
        url=request.url,
        content=content,
        capture=CaptureMetadataResponse.from_record(stored_capture),
    )


@router.get(
    "/captures/{capture_id}",
    response_model=CaptureMetadataResponse,
    response_model_exclude_none=True,
    tags=["captures"],
)
async def get_capture_status(
    capture_id: Annotated[int, Path(gt=0)], database: DatabaseDependency
) -> CaptureMetadataResponse:
    """Return the current persisted workflow state and sanitized evidence."""
    capture = await run_in_threadpool(database.get_capture, capture_id)
    if capture is None:
        raise HTTPException(status_code=404, detail="Capture not found")
    return CaptureMetadataResponse.from_record(capture)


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
) -> TextContentResponse:
    """Retrieve extracted text by original URL or capture identifier."""
    if url is None and content_id is None:
        raise HTTPException(status_code=400, detail="Either url or content_id must be provided")

    if url is not None:
        text_content = await run_in_threadpool(database.get_text_content_by_url, str(url))
        response_url: str | HttpUrl = url
    else:
        assert content_id is not None
        text_content = await run_in_threadpool(database.get_extracted_text, content_id)
        response_url = await run_in_threadpool(database.get_scrap_url, content_id) or ""

    if not text_content or not response_url:
        raise HTTPException(status_code=404, detail="Text content not found")
    return TextContentResponse(url=response_url, text_content=text_content)
