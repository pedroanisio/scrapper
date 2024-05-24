from pydantic import BaseModel, HttpUrl
from typing import List, Optional

class ScrapeRequest(BaseModel):
    """
    Schema for a scrape request.

    Attributes:
        url (HttpUrl): The URL to scrape.
    """
    url: HttpUrl

class ScrapeResponse(BaseModel):
    """
    Schema for a scrape response.

    Attributes:
        url (HttpUrl): The URL that was scraped.
        content (str): The scraped content.
    """
    url: HttpUrl
    content: str

class SearchRequest(BaseModel):
    """
    Schema for a search request.

    Attributes:
        url (Optional[HttpUrl]): The URL to search for (optional).
        page (int): Page number for pagination.
        per_page (int): Number of items per page for pagination.
    """
    url: Optional[HttpUrl] = None
    page: int = 1
    per_page: int = 10

class SearchResponse(BaseModel):
    """
    Schema for a search response.

    Attributes:
        scraps (List[ScrapeResponse]): List of scraps matching the search criteria.
        total (int): Total number of scraps found.
    """
    scraps: List[ScrapeResponse]
    total: int

from pydantic import BaseModel, HttpUrl
from typing import Optional

class TextContentResponse(BaseModel):
    """
    Schema for a text content response.

    Attributes:
        url (HttpUrl): The URL that was scraped.
        text_content (str): The extracted text content.
    """
    url: HttpUrl
    text_content: str
