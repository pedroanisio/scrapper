"""Request and response models for external document ingestion.

Kept separate from ``src/api/schemas.py`` by the same convention the crawl,
scheduler, and extractor surfaces follow.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, HttpUrl


class FirecrawlWebhookDocument(BaseModel):
    """One page from a Firecrawl ``crawl.page`` delivery.

    Firecrawl nests the source URL under ``metadata.sourceURL`` and returns each
    requested format as a sibling field. Only ``rawHtml``/``html`` is load-bearing
    here: Scrapper stores HTML and derives text from it, so a markdown-only
    delivery has nothing this service can extract from.
    """

    model_config = {"extra": "allow"}

    rawHtml: str | None = None  # noqa: N815 - Firecrawl's wire name
    html: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def source_url(self) -> str | None:
        """Return the page's own URL as Firecrawl reports it."""
        for key in ("sourceURL", "url", "ogUrl"):
            value = self.metadata.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    def document_html(self) -> str | None:
        """Return the stored-document HTML, preferring the unmodified body."""
        return self.rawHtml or self.html

    def title(self) -> str:
        value = self.metadata.get("title")
        return value if isinstance(value, str) else ""

    def status_code(self) -> int | None:
        value = self.metadata.get("statusCode")
        return value if isinstance(value, int) else None


class FirecrawlWebhookRequest(BaseModel):
    """A Firecrawl webhook envelope.

    Mirrors the delivered payload: ``type`` is the dotted event name, ``id`` the
    crawl job, and ``data`` the pages in this delivery. Unknown fields are kept
    permissively so an upstream addition does not reject a valid delivery.
    """

    model_config = {"extra": "allow"}

    type: str
    success: bool = True
    id: str | None = None
    data: list[FirecrawlWebhookDocument] = Field(default_factory=list)
    error: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)


class IngestedCaptureResponse(BaseModel):
    """One page accepted from an external source."""

    url: HttpUrl
    capture_id: int = Field(gt=0)
    state: str
    disposition: Literal["ingested", "duplicate", "replayed"] = Field(
        description=(
            "`ingested` stored a new document, `duplicate` matched content already "
            "stored, `replayed` matched an earlier delivery of the same webhook"
        )
    )


class IngestAcceptedResponse(BaseModel):
    """The result of one webhook delivery.

    Reports per-page outcomes rather than a bare acknowledgement so an operator
    can tell an ignored delivery from a stored one without querying afterwards.
    """

    event: str
    source_job_id: str | None = None
    accepted: list[IngestedCaptureResponse] = Field(default_factory=list)
    skipped: int = Field(default=0, ge=0)
