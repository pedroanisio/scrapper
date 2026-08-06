from typing import Literal

from pydantic import BaseModel, Field, HttpUrl


class ScrapeRequest(BaseModel):
    """Request to capture the rendered HTML for a URL."""

    url: HttpUrl


class ScrapeResponse(BaseModel):
    """A persisted web capture."""

    content_id: int = Field(gt=0)
    url: HttpUrl
    content: str


class SearchResponse(BaseModel):
    """A page of captures and the total matching result count."""

    scraps: list[ScrapeResponse]
    total: int = Field(ge=0)
    page: int = Field(gt=0)
    per_page: int = Field(gt=0, le=100)


class TextContentResponse(BaseModel):
    """Text extracted asynchronously from a stored capture."""

    url: HttpUrl
    text_content: str


class HealthResponse(BaseModel):
    """Service liveness response."""

    status: Literal["ok"] = "ok"
    version: str
