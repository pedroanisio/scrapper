# scraper/api/schemas.py
from pydantic import BaseModel, HttpUrl

class ScrapeRequest(BaseModel):
    url: HttpUrl
    headless: bool = True

class ScrapeResponse(BaseModel):
    url: HttpUrl
    content: str
