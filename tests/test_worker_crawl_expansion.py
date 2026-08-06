"""The extraction worker's crawl-expansion hook: gating and failure isolation."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from src.db.sqlite_db import SQLiteDB
from src.workers.scrape_worker import run_crawl_expansion


def test_hook_is_a_noop_without_crawl_schema(tmp_path: Path) -> None:
    database = SQLiteDB(tmp_path / "plain.db")
    try:
        # No ensure_crawl_schema: crawl tables do not exist, so the hook must
        # not touch the crawl subsystem at all.
        with patch("src.workers.scrape_worker.expand_crawl") as expand:
            run_crawl_expansion(1, database)
        expand.assert_not_called()
    finally:
        database.close()


def test_hook_swallows_and_logs_expansion_errors() -> None:
    database = MagicMock()
    with (
        patch("src.workers.scrape_worker.crawl_schema_exists", return_value=True),
        patch("src.workers.scrape_worker.build_crawl_repository", return_value=MagicMock()),
        patch("src.workers.scrape_worker.expand_crawl", side_effect=RuntimeError("boom")),
    ):
        # Must not raise: text extraction and message ack are never affected.
        run_crawl_expansion(1, database)


def test_hook_runs_expansion_when_schema_present() -> None:
    from src.application.crawl import CrawlExpansion

    database = MagicMock()
    with (
        patch("src.workers.scrape_worker.crawl_schema_exists", return_value=True),
        patch("src.workers.scrape_worker.build_crawl_repository", return_value=MagicMock()),
        patch(
            "src.workers.scrape_worker.expand_crawl",
            return_value=CrawlExpansion(crawl_id=3, children_enqueued=2, truncated=True),
        ) as expand,
    ):
        run_crawl_expansion(7, database)
    expand.assert_called_once()
