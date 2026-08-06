"""SQLite binding of the extraction repository contract suite."""

import itertools
from collections.abc import Iterator
from pathlib import Path

import pytest

from src.db.extractor_repositories import (
    SqliteExtractionResultRepository,
    SqliteExtractorRepository,
)
from src.db.sqlite_db import SQLiteDB
from tests.db.contract import ExtractorRepositoryContract, RepoHarness


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[RepoHarness]:
    db = SQLiteDB(tmp_path / "contract.db")
    counter = itertools.count()

    def make_scrap() -> int:
        n = next(counter)
        scrap_id = db.store_scrap(f"https://example.com/{n}", f"<html>{n}</html>")
        assert scrap_id is not None
        return scrap_id

    def delete_scrap(scrap_id: int) -> None:
        assert db.delete_scrap(scrap_id)

    yield RepoHarness(
        extractors=SqliteExtractorRepository(db.connection),
        results=SqliteExtractionResultRepository(db.connection),
        make_scrap=make_scrap,
        delete_scrap=delete_scrap,
    )
    db.close()


class TestSqliteExtractorRepository(ExtractorRepositoryContract):
    """Runs the shared contract against the SQLite adapter."""
