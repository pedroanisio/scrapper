"""Dependency-free value objects for native sitemap discovery."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

SITEMAP_QUEUE_TOPIC = "sitemap_queue"


class SitemapDocumentKind(StrEnum):
    """The two document roots defined by the sitemap protocol."""

    SITEMAP_INDEX = "sitemapindex"
    URL_SET = "urlset"


class SitemapDocumentState(StrEnum):
    """Durable processing state of one admitted sitemap document."""

    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class SitemapAdmissionReason(StrEnum):
    """Why a sitemap-document reservation did or did not create work."""

    ADMITTED = "admitted"
    DUPLICATE = "duplicate"
    LIMIT_REACHED = "limit_reached"


@dataclass(frozen=True)
class ParsedSitemap:
    """One classified sitemap and the bounded locations admitted from it."""

    kind: SitemapDocumentKind
    locations: tuple[str, ...]
    total_locations: int
    truncated: bool


@dataclass(frozen=True)
class SitemapCrawlConfig:
    """Independent safety budgets for a crawl's sitemap-document frontier."""

    crawl_id: int
    max_documents: int
    max_entries_per_document: int
    max_document_bytes: int


@dataclass(frozen=True)
class SitemapDocument:
    """One durable sitemap document and its parent-child provenance."""

    id: int
    crawl_id: int
    url: str
    parent_document_id: int | None
    depth: int
    kind: SitemapDocumentKind | None
    state: SitemapDocumentState
    locations_discovered: int
    documents_enqueued: int
    pages_enqueued: int
    duplicates: int
    rejected: int
    robots_blocked: int
    truncated: bool
    error_code: str | None
    message: str | None
    created_at: datetime | str
    updated_at: datetime | str


@dataclass(frozen=True)
class SitemapDocumentMetrics:
    """Auditable decisions made while processing one document."""

    locations_discovered: int = 0
    documents_enqueued: int = 0
    pages_enqueued: int = 0
    duplicates: int = 0
    rejected: int = 0
    robots_blocked: int = 0
    truncated: bool = False


@dataclass(frozen=True)
class SitemapDocumentReservation:
    """Result of unique, budget-aware sitemap document admission."""

    reason: SitemapAdmissionReason
    document: SitemapDocument | None


@dataclass(frozen=True)
class SitemapEvidence:
    """Aggregate operator evidence for one sitemap-seeded crawl."""

    documents_total: int
    state_counts: dict[str, int]
    kind_counts: dict[str, int]
    document_urls_discovered: int
    page_urls_discovered: int
    documents_enqueued: int
    pages_enqueued: int
    duplicates: int
    rejected: int
    robots_blocked: int
    truncated_documents: int
    errors: int


@dataclass(frozen=True)
class SitemapJob:
    """One dispatched sitemap-document job parsed from an outbox envelope."""

    event_id: int
    document_id: int
    crawl_id: int
    url: str


def sitemap_job_payload(*, event_id: int, document_id: int, crawl_id: int, url: str) -> str:
    """Serialize a versioned sitemap dispatch envelope."""
    return json.dumps(
        {
            "version": 1,
            "event_id": event_id,
            "document_id": document_id,
            "crawl_id": crawl_id,
            "url": url,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def parse_sitemap_job(body: bytes) -> SitemapJob:
    """Parse and validate a sitemap-dispatch outbox envelope."""
    try:
        payload = json.loads(body.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid sitemap dispatch envelope.") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("version") != 1
        or not isinstance(payload.get("event_id"), int)
        or not isinstance(payload.get("document_id"), int)
        or not isinstance(payload.get("crawl_id"), int)
        or not isinstance(payload.get("url"), str)
        or payload["event_id"] <= 0
        or payload["document_id"] <= 0
        or payload["crawl_id"] <= 0
        or not payload["url"]
    ):
        raise ValueError("Invalid sitemap dispatch envelope.")
    return SitemapJob(
        event_id=payload["event_id"],
        document_id=payload["document_id"],
        crawl_id=payload["crawl_id"],
        url=payload["url"],
    )
