from typing import Literal

from pydantic import BaseModel, Field, HttpUrl

from src.domain.capture_job import CaptureRecord, CaptureState
from src.services.capture import CaptureOutcome


class ScrapeRequest(BaseModel):
    """Request to capture the rendered HTML for a URL."""

    url: HttpUrl


class StoredScrapeResponse(BaseModel):
    """A persisted web capture."""

    content_id: int = Field(gt=0)
    url: HttpUrl
    content: str


class ScrapeResponse(StoredScrapeResponse):
    """A newly persisted capture with its browser observation."""

    capture_id: int = Field(gt=0)
    state: CaptureState
    capture: "CaptureMetadataResponse"
    unresolved_resources: list[str] = Field(
        default_factory=list,
        description=(
            "Third-party hosts whose DNS lookup failed during rendering. The page "
            "captured successfully; these sub-resources never loaded."
        ),
    )


class CaptureMetadataResponse(BaseModel):
    """Sanitized evidence describing one terminal capture attempt."""

    capture_id: int = Field(gt=0)
    state: CaptureState
    content_id: int | None = Field(default=None, gt=0)
    outcome: CaptureOutcome | None = None
    requested_url: HttpUrl
    final_url: HttpUrl | None = None
    title: str = Field(default="", max_length=200)
    elapsed_seconds: float = Field(ge=0)
    content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    error_code: str | None = None
    message: str | None = None

    @classmethod
    def from_record(cls, capture: CaptureRecord) -> "CaptureMetadataResponse":
        return cls(
            capture_id=capture.id,
            state=capture.state,
            content_id=capture.scrap_id,
            outcome=capture.outcome,
            requested_url=capture.requested_url,
            final_url=capture.final_url,
            title=capture.title,
            elapsed_seconds=capture.elapsed_seconds,
            content_sha256=capture.content_sha256,
            error_code=capture.error_code,
            message=capture.message,
        )


class CaptureErrorResponse(BaseModel):
    """FastAPI error envelope for a rejected capture outcome."""

    detail: CaptureMetadataResponse


class MessageErrorResponse(BaseModel):
    """FastAPI error envelope for a non-capture service error."""

    detail: str


class SearchResponse(BaseModel):
    """A page of captures and the total matching result count."""

    scraps: list[StoredScrapeResponse]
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
