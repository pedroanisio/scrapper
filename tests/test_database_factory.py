from unittest.mock import Mock

import pytest

from src.config import Settings
from src.db.base_db import BaseDB
from src.db.factory import DatabaseFactory


def test_content_hash_is_deterministic_sha256() -> None:
    assert BaseDB.generate_content_hash("hello") == (
        "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    )


def test_factory_creates_sqlite_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    sqlite_cls = Mock()
    monkeypatch.setattr("src.db.factory.SQLiteDB", sqlite_cls)
    settings = Settings(database_type="sqlite", sqlite_path="test.db", _env_file=None)

    result = DatabaseFactory.from_settings(settings)

    sqlite_cls.assert_called_once_with(settings.sqlite_path)
    assert result is sqlite_cls.return_value


def test_factory_creates_postgres_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    postgres_cls = Mock()
    monkeypatch.setattr("src.db.factory.PostgresDB", postgres_cls)
    settings = Settings(
        database_type="postgres",
        postgres_db="scraps",
        postgres_user="api",
        postgres_password="secret",
        postgres_host="postgres",
        postgres_port=5433,
        _env_file=None,
    )

    result = DatabaseFactory.from_settings(settings)

    postgres_cls.assert_called_once_with(
        db_name="scraps",
        user="api",
        password="secret",
        host="postgres",
        port=5433,
    )
    assert result is postgres_cls.return_value


def test_legacy_factory_rejects_unknown_database_type() -> None:
    with pytest.raises(ValueError, match="Unsupported database type: oracle"):
        DatabaseFactory.create_database("oracle")
