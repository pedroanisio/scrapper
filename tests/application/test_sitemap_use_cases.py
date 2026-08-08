"""Application tests for recursive sitemap discovery and page admission."""

from __future__ import annotations

from unittest.mock import MagicMock

from src.application.crawl import expand_crawl
from src.application.sitemap import process_sitemap_document, start_sitemap_crawl
from src.db.crawl_repositories import CrawlFrontier, build_crawl_repository, ensure_crawl_schema
from src.db.postgres_db import PostgresDB
from src.db.sitemap_repositories import build_sitemap_repository, ensure_sitemap_schema
from src.domain.crawl_job import CrawlJob, CrawlState
from src.domain.scoping import ScopeKind, UrlScope
from src.domain.sitemap import SitemapDocumentState

SCOPE = UrlScope(ScopeKind.DOMAIN, "example.com")


class StaticFetcher:
    def __init__(self, documents: dict[str, bytes]) -> None:
        self.documents = documents
        self.fetched: list[str] = []

    def fetch(self, url: str) -> bytes:
        self.fetched.append(url)
        return self.documents[url]


class BlockingRobots:
    def __init__(self, suffix: str) -> None:
        self.suffix = suffix

    def can_fetch(self, url: str) -> bool:
        return not url.endswith(self.suffix)


def _repositories(database: PostgresDB):  # type: ignore[no-untyped-def]
    ensure_crawl_schema(database)
    ensure_sitemap_schema(database)
    return build_crawl_repository(database), build_sitemap_repository(database)


def _start(database: PostgresDB, **overrides: int):  # type: ignore[no-untyped-def]
    crawl_repository, sitemap_repository = _repositories(database)
    crawl, document = start_sitemap_crawl(
        seed_url="https://example.com/root.xml",
        max_depth=1,
        scope=SCOPE,
        max_pages=10,
        respect_robots=True,
        max_documents=overrides.get("max_documents", 10),
        max_entries_per_document=overrides.get("max_entries_per_document", 100),
        max_document_bytes=overrides.get("max_document_bytes", 1024),
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
    )
    return crawl, document, crawl_repository, sitemap_repository


def test_start_sitemap_crawl_queues_document_not_browser_capture(
    postgres_db: PostgresDB,
) -> None:
    crawl, document, crawl_repository, sitemap_repository = _start(postgres_db)

    assert crawl.state is CrawlState.RUNNING
    assert document.state is SitemapDocumentState.QUEUED
    assert crawl_repository.count_urls(crawl.id) == 0
    assert sitemap_repository.has_unfinished_documents(crawl.id) is True
    events = postgres_db.list_pending_outbox_events(10)
    assert [event.topic for event in events] == ["sitemap_queue"]


def test_sitemap_index_queues_unique_children_with_parent_lineage(
    postgres_db: PostgresDB,
) -> None:
    crawl, root, _crawl_repository, sitemap_repository = _start(postgres_db)
    fetcher = StaticFetcher(
        {
            root.url: b"<sitemapindex>"
            b"<sitemap><loc>https://example.com/a.xml</loc></sitemap>"
            b"<sitemap><loc>https://example.com/a.xml#fragment</loc></sitemap>"
            b"<sitemap><loc>https://other.example.net/off.xml</loc></sitemap>"
            b"</sitemapindex>"
        }
    )

    result = process_sitemap_document(
        root.id,
        database=postgres_db,
        crawl_repo=build_crawl_repository(postgres_db),
        sitemap_repo=sitemap_repository,
        fetcher=fetcher,
        robots=BlockingRobots("never"),
    )

    assert result.documents_enqueued == 1
    assert result.duplicates == 1
    assert result.rejected == 1
    documents = sitemap_repository.list_documents(crawl.id, 1, 20)
    assert len(documents) == 2
    assert documents[1].url == "https://example.com/a.xml"
    assert documents[1].parent_document_id == root.id
    assert documents[1].depth == 1
    assert build_crawl_repository(postgres_db).get(crawl.id).state is CrawlState.RUNNING  # type: ignore[union-attr]


def test_urlset_enqueues_pages_through_capture_queue_and_records_evidence(
    postgres_db: PostgresDB,
) -> None:
    crawl, root, crawl_repository, sitemap_repository = _start(postgres_db)
    fetcher = StaticFetcher(
        {
            root.url: b"<urlset>"
            b"<url><loc>https://example.com/a?utm_source=x</loc></url>"
            b"<url><loc>https://example.com/a</loc></url>"
            b"<url><loc>https://example.com/private</loc></url>"
            b"<url><loc>https://other.example.net/off</loc></url>"
            b"</urlset>"
        }
    )

    result = process_sitemap_document(
        root.id,
        database=postgres_db,
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
        fetcher=fetcher,
        robots=BlockingRobots("/private"),
    )

    assert result.pages_enqueued == 1
    assert result.duplicates == 1
    assert result.robots_blocked == 1
    assert result.rejected == 1
    captures = crawl_repository.list_captures(crawl.id, 1, 20)
    assert [(row.url, row.depth, row.parent_capture_id) for row in captures] == [
        ("https://example.com/a", 0, None)
    ]
    topics = [event.topic for event in postgres_db.list_pending_outbox_events(20)]
    assert topics.count("capture_queue") == 1
    evidence = sitemap_repository.get_evidence(crawl.id)
    assert evidence.page_urls_discovered == 4
    assert evidence.pages_enqueued == 1
    assert evidence.duplicates == 1
    assert evidence.robots_blocked == 1
    assert evidence.rejected == 1


def test_document_and_entry_budgets_are_visible_as_truncation(postgres_db: PostgresDB) -> None:
    crawl, root, crawl_repository, sitemap_repository = _start(
        postgres_db, max_documents=2, max_entries_per_document=2
    )
    fetcher = StaticFetcher(
        {
            root.url: b"<sitemapindex>"
            b"<sitemap><loc>https://example.com/a.xml</loc></sitemap>"
            b"<sitemap><loc>https://example.com/b.xml</loc></sitemap>"
            b"<sitemap><loc>https://example.com/c.xml</loc></sitemap>"
            b"</sitemapindex>"
        }
    )

    result = process_sitemap_document(
        root.id,
        database=postgres_db,
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
        fetcher=fetcher,
    )

    assert result.documents_enqueued == 1  # seed consumes one of two slots
    assert result.truncated is True
    evidence = sitemap_repository.get_evidence(crawl.id)
    assert evidence.document_urls_discovered == 3
    assert evidence.truncated_documents == 1


def test_discovery_failure_is_persisted_and_settles_empty_crawl(postgres_db: PostgresDB) -> None:
    crawl, root, crawl_repository, sitemap_repository = _start(postgres_db)

    result = process_sitemap_document(
        root.id,
        database=postgres_db,
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
        fetcher=StaticFetcher({root.url: b"<not-a-sitemap />"}),
    )

    assert result.failed is True
    failed = sitemap_repository.get_document(root.id)
    assert failed is not None and failed.error_code == "InvalidSitemap"
    assert sitemap_repository.get_evidence(crawl.id).errors == 1
    assert crawl_repository.get(crawl.id).state is CrawlState.COMPLETED  # type: ignore[union-attr]


def test_crawl_does_not_settle_while_child_sitemap_is_queued(postgres_db: PostgresDB) -> None:
    crawl, root, crawl_repository, sitemap_repository = _start(postgres_db)
    fetcher = StaticFetcher(
        {
            root.url: b"<sitemapindex>"
            b"<sitemap><loc>https://example.com/child.xml</loc></sitemap>"
            b"</sitemapindex>"
        }
    )

    process_sitemap_document(
        root.id,
        database=postgres_db,
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
        fetcher=fetcher,
    )

    assert crawl_repository.get(crawl.id).state is CrawlState.RUNNING  # type: ignore[union-attr]
    child = sitemap_repository.list_documents(crawl.id, 1, 20)[1]
    fetcher.documents[child.url] = b"<urlset />"
    process_sitemap_document(
        child.id,
        database=postgres_db,
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
        fetcher=fetcher,
    )
    assert crawl_repository.get(crawl.id).state is CrawlState.COMPLETED  # type: ignore[union-attr]


def test_html_expansion_cannot_settle_crawl_while_sitemap_discovery_is_pending() -> None:
    database = MagicMock()
    database.get_capture_for_scrap.return_value = MagicMock(id=12)
    crawl_repository = MagicMock()
    crawl_repository.get_frontier_for_capture.return_value = CrawlFrontier(crawl_id=7, depth=0)
    crawl_repository.get.return_value = CrawlJob(
        id=7,
        seed_url="https://example.com/root.xml",
        max_depth=0,
        scope=SCOPE,
        max_pages=10,
        state=CrawlState.RUNNING,
        created_at="now",
        updated_at="now",
    )
    crawl_repository.has_unfinished_work.return_value = False

    expand_crawl(
        3,
        database=database,
        crawl_repo=crawl_repository,
        has_pending_discovery=lambda crawl_id: crawl_id == 7,
    )

    crawl_repository.set_state.assert_not_called()


def test_duplicate_document_delivery_is_idempotently_skipped(postgres_db: PostgresDB) -> None:
    _crawl, root, crawl_repository, sitemap_repository = _start(postgres_db)
    fetcher = StaticFetcher({root.url: b"<urlset />"})
    process_sitemap_document(
        root.id,
        database=postgres_db,
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
        fetcher=fetcher,
    )

    duplicate = process_sitemap_document(
        root.id,
        database=postgres_db,
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
        fetcher=fetcher,
    )

    assert duplicate.skipped is True
    assert fetcher.fetched == [root.url]


def test_cancelled_crawl_records_pending_document_as_failed(postgres_db: PostgresDB) -> None:
    crawl, root, crawl_repository, sitemap_repository = _start(postgres_db)
    crawl_repository.set_state(crawl.id, CrawlState.CANCELLED)

    result = process_sitemap_document(
        root.id,
        database=postgres_db,
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
        fetcher=StaticFetcher({root.url: b"<urlset />"}),
    )

    assert result.failed is True
    failed = sitemap_repository.get_document(root.id)
    assert failed is not None and failed.error_code == "RuntimeError"
    assert crawl_repository.get(crawl.id).state is CrawlState.CANCELLED  # type: ignore[union-attr]


def test_missing_crawl_configuration_is_visible_failure() -> None:
    document = MagicMock(id=9, crawl_id=4)
    sitemap_repository = MagicMock()
    sitemap_repository.claim_document.return_value = document
    sitemap_repository.get_config.return_value = None
    crawl_repository = MagicMock()
    crawl_repository.get.return_value = None

    result = process_sitemap_document(
        9,
        database=MagicMock(),
        crawl_repo=crawl_repository,
        sitemap_repo=sitemap_repository,
        fetcher=StaticFetcher({}),
    )

    assert result.failed is True
    sitemap_repository.fail_document.assert_called_once_with(
        9,
        error_code="missing_crawl",
        message="Sitemap crawl configuration was not found.",
    )
