"""Postgres crawl repository plumbing: SQL shape, params, conflict handling.

Mirrors the extractor suite: mocked-connection plumbing tests always run and
cover the Postgres SQL paths; the behavioral guarantees (real ON CONFLICT,
FK cascades) are proven by the SQLite behavioral suite and, in CI, by a live
Postgres run of the same operations.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from src.db.crawl_repositories import (
    PostgresCrawlRepository,
    crawl_schema_exists,
)
from src.domain.crawl_job import CrawlState
from src.domain.scoping import ScopeKind, UrlScope

SCOPE = UrlScope(ScopeKind.DOMAIN, "example.com")
_TS = datetime(2026, 8, 6, tzinfo=UTC)


def make_mocks() -> tuple[MagicMock, MagicMock]:
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    return connection, cursor


def crawl_row(state: str = "running") -> tuple[object, ...]:
    return (1, "https://example.com/", 2, "domain", "example.com", 50, state, _TS, _TS, True)


def test_create_schema_issues_table_and_index_ddl() -> None:
    connection, cursor = make_mocks()
    PostgresCrawlRepository(connection).create_schema()
    executed = " ".join(call.args[0] for call in cursor.execute.call_args_list)
    assert "CREATE TABLE IF NOT EXISTS crawl_jobs" in executed
    assert "CREATE TABLE IF NOT EXISTS crawl_urls" in executed
    assert "UNIQUE(crawl_id, url)" in executed
    assert "idx_crawl_urls_capture" in executed


def test_add_returns_stored_row() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.side_effect = [(1,), crawl_row()]
    repo = PostgresCrawlRepository(connection)
    crawl = repo.add(seed_url="https://example.com/", max_depth=2, scope=SCOPE, max_pages=50)
    assert crawl.id == 1
    assert crawl.scope == SCOPE
    assert "INSERT INTO crawl_jobs" in cursor.execute.call_args_list[0].args[0]


def test_get_stringifies_timestamps() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = crawl_row()
    crawl = PostgresCrawlRepository(connection).get(1)
    assert crawl is not None
    assert crawl.created_at == _TS.isoformat()


def test_get_missing_returns_none() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = None
    assert PostgresCrawlRepository(connection).get(1) is None


def test_list_all_maps_rows() -> None:
    connection, cursor = make_mocks()
    cursor.fetchall.return_value = [crawl_row(), crawl_row()]
    assert len(PostgresCrawlRepository(connection).list_all()) == 2


def test_set_state_validates_then_updates() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = crawl_row("running")
    PostgresCrawlRepository(connection).set_state(1, CrawlState.CANCELLED)
    updates = [c.args[0] for c in cursor.execute.call_args_list if "UPDATE crawl_jobs" in c.args[0]]
    assert updates


def test_set_state_missing_returns_none() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = None
    assert PostgresCrawlRepository(connection).set_state(1, CrawlState.CANCELLED) is None


def test_reserve_url_returns_id_on_insert() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = (7,)
    assert PostgresCrawlRepository(connection).reserve_url(1, "https://example.com/a", 1, None) == 7
    assert "ON CONFLICT (crawl_id, url) DO NOTHING" in cursor.execute.call_args.args[0]


def test_reserve_url_returns_none_on_conflict() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = None
    assert PostgresCrawlRepository(connection).reserve_url(1, "https://example.com/a", 1, 5) is None


def test_attach_capture_updates_frontier_row() -> None:
    connection, cursor = make_mocks()
    PostgresCrawlRepository(connection).attach_capture(3, 9)
    assert cursor.execute.call_args.args[1] == (9, 3)


def test_count_urls_reads_scalar() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = (4,)
    assert PostgresCrawlRepository(connection).count_urls(1) == 4


def test_frontier_lookup_maps_row() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = (2, 3)
    frontier = PostgresCrawlRepository(connection).get_frontier_for_capture(9)
    assert frontier is not None and frontier.crawl_id == 2 and frontier.depth == 3


def test_frontier_lookup_missing_returns_none() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = None
    assert PostgresCrawlRepository(connection).get_frontier_for_capture(9) is None


def test_list_captures_maps_join_rows() -> None:
    connection, cursor = make_mocks()
    cursor.fetchall.return_value = [("https://example.com/a", 1, 5, 6, "ready")]
    rows = PostgresCrawlRepository(connection).list_captures(1, page=1, per_page=10)
    assert rows[0].capture_state == "ready"
    assert rows[0].parent_capture_id == 5


def test_state_counts_labels_null_state_unlinked() -> None:
    connection, cursor = make_mocks()
    cursor.fetchall.return_value = [("ready", 2), (None, 1)]
    assert PostgresCrawlRepository(connection).state_counts(1) == {"ready": 2, "unlinked": 1}


def test_schema_exists_true_and_false() -> None:
    connection, cursor = make_mocks()
    database = MagicMock()
    database.connection = connection
    cursor.fetchone.return_value = ("crawl_urls",)
    assert crawl_schema_exists(database) is True
    cursor.fetchone.return_value = (None,)
    assert crawl_schema_exists(database) is False
