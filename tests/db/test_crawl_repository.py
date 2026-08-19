"""Behavioral tests for the PostgreSQL crawl repository and frontier semantics."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from src.db.crawl_repositories import (
    build_crawl_repository,
    crawl_schema_exists,
    ensure_crawl_schema,
)
from src.db.postgres_db import PostgresDB
from src.db.schema import migrate_component
from src.domain.crawl_job import CrawlState, InvalidCrawlTransition
from src.domain.scoping import ScopeKind, UrlScope

SCOPE = UrlScope(ScopeKind.DOMAIN, "example.com")


@pytest.fixture
def db(new_database: Callable[[], PostgresDB], tmp_path: Path) -> Iterator[PostgresDB]:
    database = new_database()
    ensure_crawl_schema(database)
    yield database
    database.close()


def repo(db: PostgresDB):  # type: ignore[no-untyped-def]
    return build_crawl_repository(db)


def test_schema_is_installed_before_runtime_ensure(
    new_database: Callable[[], PostgresDB], tmp_path: Path
) -> None:
    fresh = new_database()
    try:
        assert crawl_schema_exists(fresh) is True
        ensure_crawl_schema(fresh)
        assert crawl_schema_exists(fresh) is True
    finally:
        fresh.close()


def test_add_and_get_roundtrip(db: PostgresDB) -> None:
    crawl = repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=50)
    loaded = repo(db).get(crawl.id)
    assert loaded is not None
    assert loaded.seed_url == "https://example.com/"
    assert loaded.max_depth == 2
    assert loaded.scope == SCOPE
    assert loaded.max_pages == 50
    assert loaded.state is CrawlState.RUNNING
    assert loaded.respect_robots is True  # default


def test_respect_robots_roundtrips(db: PostgresDB) -> None:
    crawl = repo(db).add(
        seed_url="https://example.com/",
        max_depth=1,
        scope=SCOPE,
        max_pages=10,
        respect_robots=False,
    )
    loaded = repo(db).get(crawl.id)
    assert loaded is not None
    assert loaded.respect_robots is False


def test_existing_crawl_jobs_without_the_column_are_migrated(
    new_database: Callable[[], PostgresDB],
) -> None:
    # Simulate the component immediately before the robots migration, then run
    # the explicit control plane rather than a runtime ensure helper.
    old = new_database()
    try:
        old.connection.execute("DROP TABLE crawl_urls, crawl_jobs CASCADE")
        old.connection.execute("DELETE FROM schema_version WHERE component = 'crawl'")
        old.connection.execute(
            """
            CREATE TABLE crawl_jobs (
                id SERIAL PRIMARY KEY,
                seed_url TEXT NOT NULL, max_depth INTEGER NOT NULL,
                scope_kind TEXT NOT NULL, scope_value TEXT NOT NULL,
                max_pages INTEGER NOT NULL, state TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL
            )
            """
        )
        old.connection.execute(
            "INSERT INTO crawl_jobs (seed_url, max_depth, scope_kind, scope_value, "
            "max_pages, state, created_at, updated_at) VALUES "
            "('https://example.com/', 1, 'domain', 'example.com', 10, 'running', now(), now())",
        )
        old.connection.commit()
        migrate_component(old.connection, "crawl")
        ensure_crawl_schema(old)
        migrated = build_crawl_repository(old).get(1)
        assert migrated is not None
        assert migrated.respect_robots is True
    finally:
        old.close()


def test_list_all_newest_first(db: PostgresDB) -> None:
    a = repo(db).add(seed_url="https://example.com/a", max_depth=1, scope=SCOPE, max_pages=10)
    b = repo(db).add(seed_url="https://example.com/b", max_depth=1, scope=SCOPE, max_pages=10)
    assert [c.id for c in repo(db).list_all()] == [b.id, a.id]


def test_cancel_transitions_and_rejects_reactivation(db: PostgresDB) -> None:
    crawl = repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=10)
    cancelled = repo(db).set_state(crawl.id, CrawlState.CANCELLED)
    assert cancelled is not None and cancelled.state is CrawlState.CANCELLED
    with pytest.raises(InvalidCrawlTransition):
        repo(db).set_state(crawl.id, CrawlState.RUNNING)


def test_set_state_missing_crawl_returns_none(db: PostgresDB) -> None:
    assert repo(db).set_state(9999, CrawlState.CANCELLED) is None


def test_reserve_url_dedups_within_crawl(db: PostgresDB) -> None:
    crawl = repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=10)
    first = repo(db).reserve_url(crawl.id, "https://example.com/a", 1, None)
    assert first is not None
    assert repo(db).reserve_url(crawl.id, "https://example.com/a", 1, None) is None
    assert repo(db).count_urls(crawl.id) == 1


def test_same_url_reservable_across_distinct_crawls(db: PostgresDB) -> None:
    one = repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=10)
    two = repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=10)
    assert repo(db).reserve_url(one.id, "https://example.com/x", 1, None) is not None
    assert repo(db).reserve_url(two.id, "https://example.com/x", 1, None) is not None


def test_attach_capture_and_frontier_lookup(db: PostgresDB) -> None:
    crawl = repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=10)
    capture, _ = db.enqueue_capture("https://example.com/page")
    frontier_id = repo(db).reserve_url(crawl.id, "https://example.com/page", 1, None)
    assert frontier_id is not None
    repo(db).attach_capture(frontier_id, capture.id)
    frontier = repo(db).get_frontier_for_capture(capture.id)
    assert frontier is not None
    assert frontier.crawl_id == crawl.id
    assert frontier.depth == 1


def test_frontier_lookup_missing_returns_none(db: PostgresDB) -> None:
    assert repo(db).get_frontier_for_capture(12345) is None


def test_list_captures_joins_state_and_orders_by_depth(db: PostgresDB) -> None:
    crawl = repo(db).add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=10)
    seed, _ = db.enqueue_capture("https://example.com/")
    seed_fid = repo(db).reserve_url(crawl.id, "https://example.com/", 0, None)
    assert seed_fid is not None
    repo(db).attach_capture(seed_fid, seed.id)
    child, _ = db.enqueue_capture("https://example.com/child")
    child_fid = repo(db).reserve_url(crawl.id, "https://example.com/child", 1, seed.id)
    assert child_fid is not None
    repo(db).attach_capture(child_fid, child.id)

    rows = repo(db).list_captures(crawl.id, page=1, per_page=50)
    assert [(r.url, r.depth, r.capture_state) for r in rows] == [
        ("https://example.com/", 0, "queued"),
        ("https://example.com/child", 1, "queued"),
    ]
    assert rows[1].parent_capture_id == seed.id


def test_state_counts_groups_by_capture_state(db: PostgresDB) -> None:
    crawl = repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=10)
    seed, _ = db.enqueue_capture("https://example.com/")
    fid = repo(db).reserve_url(crawl.id, "https://example.com/", 0, None)
    assert fid is not None
    repo(db).attach_capture(fid, seed.id)
    # An unattached reservation (reserved but never enqueued) counts as unlinked.
    repo(db).reserve_url(crawl.id, "https://example.com/orphan", 1, seed.id)

    assert repo(db).state_counts(crawl.id) == {"queued": 1, "unlinked": 1}


def test_list_captures_paginates(db: PostgresDB) -> None:
    crawl = repo(db).add(seed_url="https://example.com/", max_depth=1, scope=SCOPE, max_pages=10)
    for index in range(5):
        repo(db).reserve_url(crawl.id, f"https://example.com/{index}", 1, None)
    page1 = repo(db).list_captures(crawl.id, page=1, per_page=2)
    page2 = repo(db).list_captures(crawl.id, page=2, per_page=2)
    assert len(page1) == 2
    assert len(page2) == 2
    assert {r.url for r in page1}.isdisjoint({r.url for r in page2})
