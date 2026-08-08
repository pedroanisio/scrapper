"""Transport-free orchestration for durable sitemap-seeded crawls."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol

from src.application.crawl.use_cases import CrawlStore
from src.db.database import IDatabase
from src.domain.crawl_job import CrawlJob, CrawlState, InvalidCrawlTransition
from src.domain.scoping import UrlScope
from src.domain.sitemap import (
    SitemapAdmissionReason,
    SitemapCrawlConfig,
    SitemapDocument,
    SitemapDocumentKind,
    SitemapDocumentMetrics,
    SitemapDocumentReservation,
)
from src.services.link_extractor import normalize_url
from src.services.sitemap_parser import parse_sitemap


class SitemapStore(Protocol):  # pragma: no cover - structural contract
    def configure_crawl(
        self,
        crawl_id: int,
        max_documents: int,
        max_entries_per_document: int,
        max_document_bytes: int,
    ) -> SitemapCrawlConfig: ...
    def get_config(self, crawl_id: int) -> SitemapCrawlConfig | None: ...
    def reserve_document(
        self, crawl_id: int, url: str, parent_document_id: int | None, depth: int
    ) -> SitemapDocumentReservation: ...
    def claim_document(self, document_id: int) -> SitemapDocument | None: ...
    def complete_document(
        self,
        document_id: int,
        *,
        kind: SitemapDocumentKind,
        metrics: SitemapDocumentMetrics,
    ) -> None: ...
    def fail_document(self, document_id: int, *, error_code: str, message: str) -> None: ...
    def has_unfinished_documents(self, crawl_id: int) -> bool: ...


class SitemapFetcher(Protocol):  # pragma: no cover - structural contract
    def fetch(self, url: str) -> bytes: ...


class RobotsGate(Protocol):  # pragma: no cover - structural contract
    def can_fetch(self, url: str) -> bool: ...


@dataclass(frozen=True)
class SitemapProcessingResult:
    """Outcome and evidence produced by one queue delivery."""

    crawl_id: int | None
    document_id: int
    kind: SitemapDocumentKind | None = None
    documents_enqueued: int = 0
    pages_enqueued: int = 0
    duplicates: int = 0
    rejected: int = 0
    robots_blocked: int = 0
    truncated: bool = False
    failed: bool = False
    skipped: bool = False


def start_sitemap_crawl(
    *,
    seed_url: str,
    max_depth: int,
    scope: UrlScope,
    max_pages: int,
    respect_robots: bool,
    max_documents: int,
    max_entries_per_document: int,
    max_document_bytes: int,
    crawl_repo: CrawlStore,
    sitemap_repo: SitemapStore,
) -> tuple[CrawlJob, SitemapDocument]:
    """Create a crawl and durably queue its sitemap seed, not a browser job."""
    crawl = crawl_repo.add(
        seed_url=seed_url,
        max_depth=max_depth,
        scope=scope,
        max_pages=max_pages,
        respect_robots=respect_robots,
    )
    sitemap_repo.configure_crawl(
        crawl.id,
        max_documents,
        max_entries_per_document,
        max_document_bytes,
    )
    seed_key = normalize_url(seed_url) or seed_url
    reservation = sitemap_repo.reserve_document(crawl.id, seed_key, None, 0)
    if reservation.document is None:  # pragma: no cover - fresh crawl has one free slot
        raise RuntimeError("Sitemap seed could not be admitted.")
    return crawl, reservation.document


def _settle_if_finished(
    crawl: CrawlJob,
    *,
    crawl_repo: CrawlStore,
    sitemap_repo: SitemapStore,
) -> None:
    if (
        not crawl.is_active
        or sitemap_repo.has_unfinished_documents(crawl.id)
        or crawl_repo.has_unfinished_work(crawl.id)
    ):
        return
    with suppress(InvalidCrawlTransition):
        crawl_repo.set_state(crawl.id, CrawlState.COMPLETED)


def process_sitemap_document(
    document_id: int,
    *,
    database: IDatabase,
    crawl_repo: CrawlStore,
    sitemap_repo: SitemapStore,
    fetcher: SitemapFetcher,
    robots: RobotsGate | None = None,
) -> SitemapProcessingResult:
    """Process one claimed sitemap, queueing child documents or page captures."""
    document = sitemap_repo.claim_document(document_id)
    if document is None:
        return SitemapProcessingResult(crawl_id=None, document_id=document_id, skipped=True)
    crawl = crawl_repo.get(document.crawl_id)
    config = sitemap_repo.get_config(document.crawl_id)
    if crawl is None or config is None:
        sitemap_repo.fail_document(
            document.id,
            error_code="missing_crawl",
            message="Sitemap crawl configuration was not found.",
        )
        return SitemapProcessingResult(
            crawl_id=document.crawl_id, document_id=document.id, failed=True
        )

    documents_enqueued = 0
    pages_enqueued = 0
    duplicates = 0
    rejected = 0
    robots_blocked = 0
    truncated = False
    parsed_kind: SitemapDocumentKind | None = None
    try:
        if not crawl.is_active:
            raise RuntimeError("Sitemap crawl is not active.")
        parsed = parse_sitemap(
            fetcher.fetch(document.url),
            max_entries=config.max_entries_per_document,
        )
        parsed_kind = parsed.kind
        truncated = parsed.truncated
        for location in parsed.locations:
            normalized = normalize_url(location)
            if normalized is None or not crawl.scope.matches(normalized):
                rejected += 1
                continue
            gate = robots if crawl.respect_robots else None
            if gate is not None and not gate.can_fetch(normalized):
                robots_blocked += 1
                continue
            if parsed.kind is SitemapDocumentKind.SITEMAP_INDEX:
                reservation = sitemap_repo.reserve_document(
                    crawl.id,
                    normalized,
                    document.id,
                    document.depth + 1,
                )
                if reservation.reason is SitemapAdmissionReason.ADMITTED:
                    documents_enqueued += 1
                elif reservation.reason is SitemapAdmissionReason.DUPLICATE:
                    duplicates += 1
                else:
                    truncated = True
                    break
                continue

            if crawl_repo.count_urls(crawl.id) >= crawl.max_pages:
                truncated = True
                break
            frontier_id = crawl_repo.reserve_url(crawl.id, normalized, 0, None)
            if frontier_id is None:
                duplicates += 1
                continue
            capture, _event_id = database.enqueue_capture(normalized)
            crawl_repo.attach_capture(frontier_id, capture.id)
            pages_enqueued += 1

        metrics = SitemapDocumentMetrics(
            locations_discovered=parsed.total_locations,
            documents_enqueued=documents_enqueued,
            pages_enqueued=pages_enqueued,
            duplicates=duplicates,
            rejected=rejected,
            robots_blocked=robots_blocked,
            truncated=truncated,
        )
        sitemap_repo.complete_document(document.id, kind=parsed.kind, metrics=metrics)
    except Exception as exc:
        sitemap_repo.fail_document(
            document.id,
            error_code=type(exc).__name__,
            message=str(exc)[:500] or "Sitemap processing failed.",
        )
        _settle_if_finished(crawl, crawl_repo=crawl_repo, sitemap_repo=sitemap_repo)
        return SitemapProcessingResult(
            crawl_id=crawl.id,
            document_id=document.id,
            kind=parsed_kind,
            failed=True,
        )

    _settle_if_finished(crawl, crawl_repo=crawl_repo, sitemap_repo=sitemap_repo)
    return SitemapProcessingResult(
        crawl_id=crawl.id,
        document_id=document.id,
        kind=parsed_kind,
        documents_enqueued=documents_enqueued,
        pages_enqueued=pages_enqueued,
        duplicates=duplicates,
        rejected=rejected,
        robots_blocked=robots_blocked,
        truncated=truncated,
    )
