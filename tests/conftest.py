from collections.abc import Iterator
from pathlib import Path

import pytest

from src.db.sqlite_db import SQLiteDB


@pytest.fixture
def sqlite_db(tmp_path: Path) -> Iterator[SQLiteDB]:
    database = SQLiteDB(tmp_path / "scrapper.db")
    yield database
    database.close()
