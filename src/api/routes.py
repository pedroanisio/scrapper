import logging
from fastapi import APIRouter, Depends, HTTPException, Query, status
from src.services.browser import Browser
from src.services.navigation import Navigator
from src.services.content_extractor import ContentExtractor
from src.db.factory import DatabaseFactory
from src.api.schemas import ScrapeRequest, ScrapeResponse, SearchRequest, SearchResponse, TextContentResponse
from src.config import settings
from typing import Optional
import asyncio
from src.services.rabbitmq import RabbitMQ

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Create the FastAPI router
router = APIRouter()

def get_db():
    """
    Dependency function to get the appropriate database instance based on configuration.

    Returns:
        IDatabase: An instance of a database.

    Raises:
        HTTPException: If the database type is unknown.
    """
    db_type = settings.database_type
    if db_type == "sqlite":
        return DatabaseFactory.create_database(db_type, db_name=settings.sqlite_db)
    elif db_type == "postgres":
        return DatabaseFactory.create_database(
            db_type,
            db_name=settings.postgres_db,
            user=settings.postgres_user,
            password=settings.postgres_password,
            host=settings.postgres_host,
            port=settings.postgres_port
        )
    else:
        raise HTTPException(status_code=500, detail="Unknown database type")

@router.post("/scrape", response_model=ScrapeResponse)
async def scrape(request: ScrapeRequest, db=Depends(get_db)):
    """
    Endpoint to scrape content from a given URL and store it in the database.

    Args:
        request (ScrapeRequest): The scrape request containing the URL.
        db (IDatabase): The database instance (injected).

    Returns:
        ScrapeResponse: The scrape response containing the URL and content.

    Raises:
        HTTPException: If scraping the content fails.
    """
    browser = Browser()
    driver = browser.get_driver()
    navigator = Navigator(driver, str(request.url))
    content_extractor = ContentExtractor(driver)

    try:
        if navigator.navigate():
            content = content_extractor.get_content()
            if content:
                content_id = db.store_scrap(str(request.url), content)
                if content_id:
                    try:
                        # Send message to RabbitMQ
                        loop = asyncio.get_event_loop()
                        rabbitmq = RabbitMQ(loop)
                        await rabbitmq.connect()
                        await rabbitmq.publish_message("scrape_queue", str(content_id))
                        await rabbitmq.close()

                        logger.info(f"Scraping successful for URL: {request.url}, content ID: {content_id}")
                        return ScrapeResponse(url=request.url, content=content)
                    except Exception as e:
                        logger.error(f"Failed to send message to RabbitMQ: {e}")
                        raise HTTPException(status_code=500, detail="Failed to send message to RabbitMQ")
                else:
                    logger.info(f"Record with URL {request.url} already exists.")
                    raise HTTPException(status_code=status.HTTP_208_ALREADY_REPORTED, detail="Content already exists")
            else:
                logger.error("Failed to extract content from the webpage")
                raise HTTPException(status_code=400, detail="Failed to extract content from the webpage")
        else:
            logger.error("Failed to navigate to the URL")
            raise HTTPException(status_code=400, detail="Failed to navigate to the URL")
    finally:
        browser.close_browser()

@router.get("/search", response_model=SearchResponse)
def search(
    url: Optional[str] = Query(None),
    page: int = Query(1, gt=0),
    per_page: int = Query(10, gt=0),
    db=Depends(get_db)
):
    """
    Endpoint to search scraps in the database by URL pattern with pagination.

    Args:
        url (Optional[str]): The URL pattern to search for (optional).
        page (int): Page number for pagination.
        per_page (int): Number of items per page for pagination.
        db (IDatabase): The database instance (injected).

    Returns:
        SearchResponse: The search response containing the list of scraps and total count.
    """
    try:
        if url:
            scraps = db.search_scrap_by_url(url, page, per_page)
            total = len(scraps)
        else:
            scraps = db.get_all_scraps(page, per_page)
            total = len(scraps)

        return SearchResponse(
            scraps=[ScrapeResponse(url=scrap[1], content=scrap[2]) for scrap in scraps],
            total=total
        )
    except Exception as e:
        logger.error(f"Error searching scraps: {e}")
        raise HTTPException(status_code=500, detail="Error searching scraps")

@router.get("/text-content", response_model=TextContentResponse)
def get_text_content(
    url: Optional[str] = Query(None),
    content_id: Optional[int] = Query(None),
    db=Depends(get_db)
):
    """
    Endpoint to retrieve processed text content by URL or content ID.

    Args:
        url (Optional[str]): The URL to search for (optional).
        content_id (Optional[int]): The content ID to search for (optional).
        db (IDatabase): The database instance (injected).

    Returns:
        TextContentResponse: The text content response containing the URL and text content.

    Raises:
        HTTPException: If content retrieval fails.
    """
    logger.debug(f"Received request to get text content with URL: {url} and content ID: {content_id}")
    if not url and not content_id:
        raise HTTPException(status_code=400, detail="Either url or content_id must be provided")

    try:
        if url:
            logger.debug(f"Searching text content by URL: {url}")
            text_content = db.get_text_content_by_url(url)
            if text_content:
                return TextContentResponse(url=url, text_content=text_content)
            else:
                raise HTTPException(status_code=404, detail="Text content not found for the provided URL")

        if content_id:
            logger.debug(f"Searching text content by content ID: {content_id}")
            text_content = db.get_extracted_text(content_id)
            if text_content:
                content = db.get_html_content(content_id)
                return TextContentResponse(url=content[1], text_content=text_content)  # Ensure URL is returned
            else:
                raise HTTPException(status_code=404, detail="Text content not found for the provided content ID")

    except Exception as e:
        logger.error(f"Error retrieving text content: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Error retrieving text content")
