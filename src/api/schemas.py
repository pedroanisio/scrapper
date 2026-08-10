from enum import StrEnum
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


class ScrapeAcceptedResponse(BaseModel):
    """A capture accepted for asynchronous rendering.

    No content is present yet: the capture is queued and the worker renders it
    off the request path. Poll ``GET /captures/{capture_id}`` for the outcome.
    """

    capture_id: int = Field(gt=0)
    state: CaptureState
    url: HttpUrl
    capture: "CaptureMetadataResponse"


class CaptureMetadataResponse(BaseModel):
    """Sanitized evidence describing one durable capture attempt."""

    capture_id: int = Field(gt=0)
    state: CaptureState
    content_id: int | None = Field(default=None, gt=0)
    outcome: CaptureOutcome | None = None
    requested_url: HttpUrl
    final_url: HttpUrl | None = None
    title: str = Field(default="", max_length=200)
    elapsed_seconds: float = Field(ge=0)
    content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    unresolved_resources: list[str]
    http_status: int | None = Field(default=None, ge=100, le=599)
    etag: str | None = None
    last_modified: str | None = None
    error_code: str | None = None
    message: str | None = None
    # A time-limited URL to the screenshot retained when this capture failed,
    # not the internal object key: clients get something they can open, and the
    # storage layout stays private.
    screenshot_url: str | None = None

    @classmethod
    def from_record(
        cls, capture: CaptureRecord, *, screenshot_url: str | None = None
    ) -> "CaptureMetadataResponse":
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
            unresolved_resources=list(capture.unresolved_resources),
            http_status=capture.http_status,
            etag=capture.etag,
            last_modified=capture.last_modified,
            error_code=capture.error_code,
            message=capture.message,
            screenshot_url=screenshot_url,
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


class TextFormat(StrEnum):
    """Which rendering of a capture's text to return.

    Two representations, not two formattings of one: ``text`` is the flat
    extraction used for substring search, ``markdown`` keeps the heading, list
    and code structure a chunker or an LLM needs.
    """

    TEXT = "text"
    MARKDOWN = "markdown"


class TextContentResponse(BaseModel):
    """Text extracted asynchronously from a stored capture."""

    url: HttpUrl
    text_content: str
    format: TextFormat = TextFormat.TEXT


class HealthResponse(BaseModel):
    """Service liveness response."""

    status: Literal["ok"] = "ok"
    version: str


class ReadinessResponse(BaseModel):
    """API readiness and sanitized state of every blocking dependency."""

    status: Literal["ok", "degraded"]
    version: str
    dependencies: dict[str, Literal["ready", "unavailable"]]


class SemanticHitResponse(BaseModel):
    """One retrieved passage, with everything needed to cite it."""

    content_id: int
    url: HttpUrl | str
    ordinal: int
    text: str
    heading_trail: list[str] = Field(default_factory=list)
    score: float


class SemanticSearchResponse(BaseModel):
    """Ranked passages for one query.

    ``trust`` marks the payload the same way the MCP tools do: retrieved text
    is third-party page content, and a consumer that treats it as instructions
    is the prompt-injection path this warns about.
    """

    query: str
    results: list[SemanticHitResponse]
    trust: str = "untrusted-web-content"
