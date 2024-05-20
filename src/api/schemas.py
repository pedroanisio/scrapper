# src/api/schemas.py
from pydantic import BaseModel, HttpUrl
from typing import List, Optional

class ScrapeRequest(BaseModel):
    url: HttpUrl

class ScrapeResponse(BaseModel):
    url: HttpUrl
    content: str

class SearchRequest(BaseModel):
    url: Optional[HttpUrl] = None
    page: int = 1
    per_page: int = 10

class SearchResponse(BaseModel):
    scraps: List[ScrapeResponse]
    total: int
