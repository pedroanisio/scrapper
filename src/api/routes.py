import ipaddress
import logging
import socket
from collections.abc import Iterator
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from pydantic import HttpUrl

from src.api.schemas import ScrapeRequest, ScrapeResponse, SearchResponse, TextContentResponse
from src.config import settings
from src.db.database import IDatabase, ScrapRow
from src.db.factory import DatabaseFactory
from src.services.browser import Browser
from src.services.content_extractor import ContentExtractor
from src.services.navigation import Navigator
from src.services.rabbitmq import RabbitMQ

logger = logging.getLogger(__name__)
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


def get_publisher() -> RabbitMQ:
    """Build the publisher used to schedule text extraction."""
    return RabbitMQ(settings.rabbitmq_url)


DatabaseDependency = Annotated[IDatabase, Depends(get_database)]
PublisherDependency = Annotated[RabbitMQ, Depends(get_publisher)]


def validate_public_url(url: str) -> None:
    """Reject unresolved or non-public destinations to limit SSRF exposure."""
    hostname = urlsplit(url).hostname
    if hostname is None:
        raise ScrapeError("URL must include a hostname")
    try:
        addresses = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ScrapeError("URL hostname could not be resolved") from exc
    if not addresses:
        raise ScrapeError("URL hostname could not be resolved")
    for address in addresses:
        host_address = str(address[4][0])
        ip = ipaddress.ip_address(host_address.split("%", maxsplit=1)[0])
        if not ip.is_global:
            raise ScrapeError("URL must resolve only to public network addresses")


def scrape_page(url: str) -> str:
    """Render and capture a page synchronously for execution in a worker thread."""
    validate_public_url(url)
    browser = Browser(
        headless=settings.browser_headless,
        page_load_timeout=settings.browser_page_load_timeout,
    )
    with browser as driver:
        navigator = Navigator(
            driver,
            url,
            max_retries=settings.navigation_retries,
            retry_delay=settings.navigation_retry_delay,
            page_load_timeout=settings.browser_page_load_timeout,
        )
        if not navigator.navigate():
            raise ScrapeError("Page navigation failed")
        content = ContentExtractor(driver).get_content()
        if not content:
            raise ScrapeError("The rendered page was empty")
        return content


@router.post(
    "/scrape",
    response_model=ScrapeResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["captures"],
)
async def scrape(
    request: ScrapeRequest,
    database: DatabaseDependency,
    publisher: PublisherDependency,
) -> ScrapeResponse:
    """Capture a URL, persist its HTML, and enqueue text extraction."""
    try:
        content = await run_in_threadpool(scrape_page, str(request.url))
    except ScrapeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    content_id = database.store_scrap(str(request.url), content)
    if content_id is None:
        raise HTTPException(status_code=409, detail="Content already exists")

    try:
        await publisher.publish_message("scrape_queue", str(content_id))
    except Exception as exc:
        logger.exception("Failed to enqueue extraction for content %s", content_id)
        try:
            database.delete_scrap(content_id)
        except Exception:
            logger.exception("Failed to roll back unqueued content %s", content_id)
        raise HTTPException(status_code=503, detail="Extraction queue unavailable") from exc
    finally:
        await publisher.close()

    return ScrapeResponse(content_id=content_id, url=request.url, content=content)


def _response_from_row(row: ScrapRow) -> ScrapeResponse:
    return ScrapeResponse(content_id=row[0], url=row[1], content=row[2])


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
