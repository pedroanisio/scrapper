"""The extraction worker's crawl-expansion hook: gating and failure isolation."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.db.postgres_db import PostgresDB
from src.workers.scrape_worker import run_crawl_expansion


def test_hook_is_a_noop_without_crawl_schema(
    new_database: Callable[[], PostgresDB], tmp_path: Path
) -> None:
    database = new_database()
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
        patch("src.workers.scrape_worker.get_robots_policy", return_value=MagicMock()),
        patch("src.workers.scrape_worker.expand_crawl", side_effect=RuntimeError("boom")),
    ):
        # Must not raise: text extraction and message ack are never affected.
        run_crawl_expansion(1, database)


def test_hook_runs_expansion_with_a_robots_gate() -> None:
    from src.application.crawl import CrawlExpansion

    database = MagicMock()
    robots = MagicMock()
    with (
        patch("src.workers.scrape_worker.crawl_schema_exists", return_value=True),
        patch("src.workers.scrape_worker.build_crawl_repository", return_value=MagicMock()),
        patch("src.workers.scrape_worker.get_robots_policy", return_value=robots),
        patch(
            "src.workers.scrape_worker.expand_crawl",
            return_value=CrawlExpansion(
                crawl_id=3, children_enqueued=2, truncated=True, robots_blocked=1
            ),
        ) as expand,
    ):
        run_crawl_expansion(7, database)
    expand.assert_called_once()
    assert expand.call_args.kwargs["robots"] is robots


def test_get_robots_policy_builds_a_policy(
    ledger_connection_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.services.crawl_policy import PostgresCrawlLedger
    from src.services.robots import RobotsPolicy
    from src.workers import scrape_worker

    monkeypatch.setattr(
        scrape_worker,
        "build_crawl_ledger",
        lambda _settings: PostgresCrawlLedger(ledger_connection_factory),
    )
    scrape_worker.get_robots_policy.cache_clear()
    try:
        assert isinstance(scrape_worker.get_robots_policy(), RobotsPolicy)
    finally:
        scrape_worker.get_robots_policy.cache_clear()
