"""PostgreSQL integration tests for the durable sitemap frontier."""

from __future__ import annotations

from src.db.crawl_repositories import build_crawl_repository, ensure_crawl_schema
from src.db.postgres_db import PostgresDB
from src.db.sitemap_repositories import (
    build_sitemap_repository,
    ensure_sitemap_schema,
    sitemap_schema_exists,
)
from src.domain.scoping import ScopeKind, UrlScope
from src.domain.sitemap import (
    SitemapAdmissionReason,
    SitemapDocumentKind,
    SitemapDocumentMetrics,
    SitemapDocumentState,
    parse_sitemap_job,
)

SCOPE = UrlScope(ScopeKind.DOMAIN, "example.com")


def _crawl(database: PostgresDB) -> int:
    ensure_crawl_schema(database)
    return (
        build_crawl_repository(database)
        .add(
            seed_url="https://example.com/sitemap.xml",
            max_depth=1,
            scope=SCOPE,
            max_pages=10,
        )
        .id
    )


def test_sitemap_schema_is_preinstalled_and_runtime_checks_are_idempotent(
    postgres_db: PostgresDB,
) -> None:
    assert sitemap_schema_exists(postgres_db) is True
    ensure_sitemap_schema(postgres_db)
    ensure_sitemap_schema(postgres_db)
    assert sitemap_schema_exists(postgres_db) is True


def test_reserve_document_atomically_creates_queue_event(postgres_db: PostgresDB) -> None:
    crawl_id = _crawl(postgres_db)
    ensure_sitemap_schema(postgres_db)
    repository = build_sitemap_repository(postgres_db)
    repository.configure_crawl(
        crawl_id,
        max_documents=10,
        max_entries_per_document=100,
        max_document_bytes=1024,
    )

    reservation = repository.reserve_document(
        crawl_id=crawl_id,
        url="https://example.com/sitemap.xml",
        parent_document_id=None,
        depth=0,
    )

    assert reservation.reason is SitemapAdmissionReason.ADMITTED
    assert reservation.document is not None
    event = postgres_db.list_pending_outbox_events(10)[0]
    assert event.topic == "sitemap_queue"
    job = parse_sitemap_job(event.payload.encode())
    assert job.document_id == reservation.document.id
    assert job.crawl_id == crawl_id
    assert job.url == "https://example.com/sitemap.xml"


def test_document_uniqueness_preserves_first_parent_lineage(postgres_db: PostgresDB) -> None:
    crawl_id = _crawl(postgres_db)
    ensure_sitemap_schema(postgres_db)
    repository = build_sitemap_repository(postgres_db)
    repository.configure_crawl(crawl_id, 10, 100, 1024)
    parent = repository.reserve_document(crawl_id, "https://example.com/root.xml", None, 0)
    assert parent.document is not None
    first = repository.reserve_document(
        crawl_id, "https://example.com/leaf.xml", parent.document.id, 1
    )
    duplicate = repository.reserve_document(crawl_id, "https://example.com/leaf.xml", None, 7)

    assert first.reason is SitemapAdmissionReason.ADMITTED
    assert duplicate.reason is SitemapAdmissionReason.DUPLICATE
    assert duplicate.document == first.document
    loaded = repository.get_document(first.document.id)  # type: ignore[union-attr]
    assert loaded is not None
    assert loaded.parent_document_id == parent.document.id
    assert loaded.depth == 1


def test_document_budget_is_enforced_before_queueing(postgres_db: PostgresDB) -> None:
    crawl_id = _crawl(postgres_db)
    ensure_sitemap_schema(postgres_db)
    repository = build_sitemap_repository(postgres_db)
    repository.configure_crawl(crawl_id, 1, 100, 1024)

    assert (
        repository.reserve_document(crawl_id, "https://example.com/one.xml", None, 0).reason
        is SitemapAdmissionReason.ADMITTED
    )
    refused = repository.reserve_document(crawl_id, "https://example.com/two.xml", None, 0)

    assert refused.reason is SitemapAdmissionReason.LIMIT_REACHED
    assert refused.document is None
    assert len(postgres_db.list_pending_outbox_events(10)) == 1


def test_claim_is_idempotent_and_terminal_metrics_aggregate(postgres_db: PostgresDB) -> None:
    crawl_id = _crawl(postgres_db)
    ensure_sitemap_schema(postgres_db)
    repository = build_sitemap_repository(postgres_db)
    repository.configure_crawl(crawl_id, 10, 100, 1024)
    reservation = repository.reserve_document(crawl_id, "https://example.com/root.xml", None, 0)
    assert reservation.document is not None

    claimed = repository.claim_document(reservation.document.id)
    assert claimed is not None and claimed.state is SitemapDocumentState.PROCESSING
    assert repository.claim_document(reservation.document.id) is None
    repository.complete_document(
        reservation.document.id,
        kind=SitemapDocumentKind.SITEMAP_INDEX,
        metrics=SitemapDocumentMetrics(
            locations_discovered=5,
            documents_enqueued=2,
            pages_enqueued=0,
            duplicates=1,
            rejected=1,
            robots_blocked=0,
            truncated=True,
        ),
    )

    evidence = repository.get_evidence(crawl_id)
    assert evidence.documents_total == 1
    assert evidence.state_counts == {"completed": 1}
    assert evidence.kind_counts == {"sitemapindex": 1}
    assert evidence.document_urls_discovered == 5
    assert evidence.documents_enqueued == 2
    assert evidence.duplicates == 1
    assert evidence.rejected == 1
    assert evidence.truncated_documents == 1
    assert evidence.errors == 0
    assert repository.has_unfinished_documents(crawl_id) is False


def test_failed_document_retains_sanitized_diagnostic(postgres_db: PostgresDB) -> None:
    crawl_id = _crawl(postgres_db)
    ensure_sitemap_schema(postgres_db)
    repository = build_sitemap_repository(postgres_db)
    repository.configure_crawl(crawl_id, 10, 100, 1024)
    reservation = repository.reserve_document(crawl_id, "https://example.com/bad.xml", None, 0)
    assert reservation.document is not None
    assert repository.claim_document(reservation.document.id) is not None

    repository.fail_document(
        reservation.document.id,
        error_code="InvalidSitemap",
        message="Sitemap XML is malformed.",
    )

    failed = repository.get_document(reservation.document.id)
    assert failed is not None
    assert failed.state is SitemapDocumentState.FAILED
    assert failed.error_code == "InvalidSitemap"
    assert failed.message == "Sitemap XML is malformed."
    assert repository.get_evidence(crawl_id).errors == 1


def test_list_documents_exposes_parent_child_provenance(postgres_db: PostgresDB) -> None:
    crawl_id = _crawl(postgres_db)
    ensure_sitemap_schema(postgres_db)
    repository = build_sitemap_repository(postgres_db)
    repository.configure_crawl(crawl_id, 10, 100, 1024)
    parent = repository.reserve_document(crawl_id, "https://example.com/root.xml", None, 0)
    assert parent.document is not None
    repository.reserve_document(crawl_id, "https://example.com/leaf.xml", parent.document.id, 1)

    documents = repository.list_documents(crawl_id, page=1, per_page=20)
    assert [document.url for document in documents] == [
        "https://example.com/root.xml",
        "https://example.com/leaf.xml",
    ]
    assert documents[1].parent_document_id == documents[0].id
