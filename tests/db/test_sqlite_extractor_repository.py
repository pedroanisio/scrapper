"""SQLite binding of the extraction repository contract suite."""

import itertools
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from src.db.extractor_repositories import (
    PostgresExtractionResultRepository,
    PostgresExtractorRepository,
)
from src.db.postgres_db import PostgresDB
from tests.db.contract import ExtractorRepositoryContract, RepoHarness


@pytest.fixture
def harness(new_database: Callable[[], PostgresDB], tmp_path: Path) -> Iterator[RepoHarness]:
    db = new_database()
    counter = itertools.count()

    def make_scrap() -> int:
        n = next(counter)
        scrap_id = db.store_scrap(f"https://example.com/{n}", f"<html>{n}</html>")
        assert scrap_id is not None
        return scrap_id

    def delete_scrap(scrap_id: int) -> None:
        assert db.delete_scrap(scrap_id)

    yield RepoHarness(
        extractors=PostgresExtractorRepository(db.connection),
        results=PostgresExtractionResultRepository(db.connection),
        make_scrap=make_scrap,
        delete_scrap=delete_scrap,
    )
    db.close()


class TestPostgresExtractorRepository(ExtractorRepositoryContract):
    """Runs the shared contract against the SQLite adapter."""
