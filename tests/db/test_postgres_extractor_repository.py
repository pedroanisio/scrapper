"""Postgres binding of the extraction repository contract suite.

Two layers:
- Plumbing tests with mocked connections (always run): SQL shape, parameter
  passing, error translation.
- The full behavioral contract against a REAL Postgres (run when
  PG_CONTRACT_DSN is set): JSONB round-trips, ON CONFLICT semantics,
  FK cascades — things mocks cannot prove.
"""

import itertools
import os
from collections.abc import Iterator
from unittest.mock import MagicMock

import psycopg
import pytest

from src.db.extractor_repositories import (
    PostgresExtractionResultRepository,
    PostgresExtractorRepository,
)
from src.domain.extraction.model import DuplicateExtractorName, ExtractionResult
from tests.db.contract import ExtractorRepositoryContract, RepoHarness, make_definition

# ---------------------------------------------------------------------------
# Plumbing (mocked connection)
# ---------------------------------------------------------------------------


def make_mocks() -> tuple[MagicMock, MagicMock]:
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    return connection, cursor


def result_row() -> tuple[object, ...]:
    return (5, 1, 2, "hash", {"title": "A"}, [], 0, None)


def test_add_returns_id_and_translates_unique_violation() -> None:
    connection, cursor = make_mocks()
    cursor.fetchone.return_value = (42,)
    repo = PostgresExtractorRepository(connection)
    assert repo.add(make_definition()) == 42
    assert "INSERT INTO extractors" in cursor.execute.call_args.args[0]

    cursor.execute.side_effect = psycopg.errors.UniqueViolation()
    with pytest.raises(DuplicateExtractorName):
        repo.add(make_definition())


def test_update_translates_unique_violation_and_reports_rowcount() -> None:
    connection, cursor = make_mocks()
    repo = PostgresExtractorRepository(connection)
    definition = make_definition()
    definition.id = 7

    cursor.rowcount = 1
    assert repo.update(definition)
    cursor.rowcount = 0
    assert not repo.update(definition)

    cursor.execute.side_effect = psycopg.errors.UniqueViolation()
    with pytest.raises(DuplicateExtractorName):
        repo.update(definition)


def test_get_list_and_delete_round_trip_rows() -> None:
    connection, cursor = make_mocks()
    repo = PostgresExtractorRepository(connection)
    definition = make_definition()
    row = (
        3,
        definition.name,
        definition.scope.kind.value,
        definition.scope.value,
        definition.rule.source,
        True,
        definition.created_at,
        definition.updated_at,
    )

    cursor.fetchone.side_effect = [row, None, row, None]
    loaded = repo.get(3)
    assert loaded is not None and loaded.id == 3 and loaded.rule.source == RULE_SOURCE
    assert repo.get(99) is None
    by_name = repo.get_by_name(definition.name)
    assert by_name is not None and by_name.name == definition.name
    assert repo.get_by_name("ghost") is None

    cursor.fetchall.side_effect = [[row], [row]]
    assert len(repo.list_all()) == 1
    assert len(repo.list_enabled()) == 1

    cursor.rowcount = 1
    assert repo.delete(3)
    cursor.rowcount = 0
    assert not repo.delete(3)


def test_result_repository_upsert_get_and_list() -> None:
    connection, cursor = make_mocks()
    repo = PostgresExtractionResultRepository(connection)

    cursor.fetchone.return_value = (5,)
    row_id = repo.upsert(
        ExtractionResult(
            scrap_id=1, extractor_id=2, rule_hash="h", records=None, errors=[], dropped=1
        )
    )
    assert row_id == 5
    assert "ON CONFLICT (scrap_id, extractor_id)" in cursor.execute.call_args.args[0]

    cursor.fetchone.side_effect = [result_row(), None]
    loaded = repo.get(1, 2)
    assert loaded is not None and loaded.records == {"title": "A"}
    assert repo.get(9, 9) is None

    cursor.fetchall.return_value = [result_row()]
    assert len(repo.list_for_scrap(1)) == 1


RULE_SOURCE = make_definition().rule.source


# ---------------------------------------------------------------------------
# Behavioral contract (real Postgres, opt-in)
# ---------------------------------------------------------------------------


@pytest.fixture
def harness() -> Iterator[RepoHarness]:
    dsn = os.environ.get("PG_CONTRACT_DSN")
    if not dsn:
        pytest.skip("PG_CONTRACT_DSN not set; live Postgres contract run skipped")
    from src.db.postgres_db import PostgresDB

    connection = psycopg.connect(dsn, autocommit=True)
    db = PostgresDB(connection=connection)
    with connection.cursor() as cursor:
        cursor.execute(
            "TRUNCATE extraction_results, extractors, extracted_texts, scraps "
            "RESTART IDENTITY CASCADE"
        )
    counter = itertools.count()

    def make_scrap() -> int:
        n = next(counter)
        scrap_id = db.store_scrap(f"https://example.com/{n}", f"<html>{n}</html>")
        assert scrap_id is not None
        return scrap_id

    def delete_scrap(scrap_id: int) -> None:
        assert db.delete_scrap(scrap_id)

    yield RepoHarness(
        extractors=PostgresExtractorRepository(connection),
        results=PostgresExtractionResultRepository(connection),
        make_scrap=make_scrap,
        delete_scrap=delete_scrap,
    )
    db.close()


class TestPostgresExtractorRepositoryLive(ExtractorRepositoryContract):
    """Runs the shared contract against a real Postgres when PG_CONTRACT_DSN is set."""
