"""Worker pipeline integration: structured extraction rides along with visible text.

Invariant c6 (phase-2 plan): a failing extractor NEVER blocks or loses the
visible-text extraction for the same capture.
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from src.application.extraction.use_cases import ExtractionService
from src.db.factory import DatabaseFactory
from src.db.postgres_db import PostgresDB
from src.domain.extraction.model import ExtractorDefinition, HxlRule, ScopeKind, UrlScope
from src.workers.scrape_worker import process_content

RULE = 'extract "article" { field title = $("h1") | text | collapse | required }'
HTML = "<html><h1>  A   Title </h1><p>Body</p></html>"


@pytest.fixture
def database(new_database: Callable[[], PostgresDB], tmp_path: Path) -> PostgresDB:
    return new_database()


def seed_extractor(database: PostgresDB, *, domain: str = "estadao.com.br") -> int:
    extractors, _ = DatabaseFactory.extractor_repositories(database)
    return extractors.add(
        ExtractorDefinition.create(
            name=f"seeded-{domain}",
            scope=UrlScope(ScopeKind.DOMAIN, domain),
            rule=HxlRule(RULE),
        )
    )


def seed_scrap(database: PostgresDB, url: str = "https://estadao.com.br/x") -> int:
    scrap_id = database.store_scrap(url, HTML)
    assert scrap_id is not None
    return scrap_id


def test_matching_extractor_persists_results(database: PostgresDB) -> None:
    extractor_id = seed_extractor(database)
    scrap_id = seed_scrap(database)

    assert process_content(scrap_id, database)

    assert database.get_extracted_text(scrap_id)  # visible text still stored
    _, results = DatabaseFactory.extractor_repositories(database)
    stored = results.get(scrap_id, extractor_id)
    assert stored is not None
    assert stored.records == {"title": "A Title"}
    assert stored.rule_hash


def test_no_matching_extractor_is_a_clean_noop(database: PostgresDB) -> None:
    seed_extractor(database, domain="elsewhere.org")
    scrap_id = seed_scrap(database)

    assert process_content(scrap_id, database)

    _, results = DatabaseFactory.extractor_repositories(database)
    assert results.list_for_scrap(scrap_id) == []


def test_extraction_failure_never_blocks_visible_text_isolation(
    database: PostgresDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_extractor(database)
    scrap_id = seed_scrap(database)

    def explode(self: ExtractionService, content_id: int) -> object:
        raise RuntimeError("structured extraction blew up")

    monkeypatch.setattr(ExtractionService, "run_extractors_for_capture", explode)

    assert process_content(scrap_id, database)  # ack path unaffected

    assert database.get_extracted_text(scrap_id)  # visible text survived
    _, results = DatabaseFactory.extractor_repositories(database)
    assert results.list_for_scrap(scrap_id) == []
