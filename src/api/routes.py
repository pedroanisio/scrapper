# src/api/routes.py
from fastapi import APIRouter, Depends, HTTPException
from services.browser import Browser
from services.navigation import Navigator
from services.content_extractor import ContentExtractor
from db.factory import DatabaseFactory
from api.schemas import ScrapeRequest, ScrapeResponse, SearchRequest, SearchResponse
from config import settings

router = APIRouter()

def get_db():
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
def scrape(request: ScrapeRequest, db=Depends(get_db)):
    browser = Browser()
    driver = browser.get_driver()
    navigator = Navigator(driver, str(request.url))
    content_extractor = ContentExtractor(driver)

    try:
        if navigator.navigate():
            content = content_extractor.get_content()
            if content:
                db.store_scrap(str(request.url), content)  # Convert URL to string
                return ScrapeResponse(url=request.url, content=content)
        raise HTTPException(status_code=400, detail="Failed to scrape content")
    finally:
        browser.close_browser()

@router.get("/search", response_model=SearchResponse)
def search(request: SearchRequest, db=Depends(get_db)):
    if request.url:
        scraps = db.search_scrap_by_url(str(request.url), request.page, request.per_page)
        total = len(scraps)
    else:
        scraps = db.get_all_scraps(request.page, request.per_page)
        total = len(scraps)
        
    return SearchResponse(
        scraps=[ScrapeResponse(url=scrap[1], content=scrap[2]) for scrap in scraps],
        total=total
    )
