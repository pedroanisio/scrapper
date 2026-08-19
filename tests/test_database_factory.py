"""Construction and readiness-probe behaviour of the PostgreSQL factory.

PostgreSQL is the only backend, so there is no dispatch to test — what matters
is that ``from_settings`` passes the configured connection parameters through
unchanged, and that ``probe`` opens a *bounded* connection without running the
adapter's schema DDL. A probe that ran migrations would turn a readiness check
into a write.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest

from src.config import Settings
from src.db.base_db import BaseDB
from src.db.factory import DatabaseFactory


def test_content_hash_is_deterministic_sha256() -> None:
    assert BaseDB.generate_content_hash("hello") == (
        "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    )


def test_factory_creates_postgres_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    postgres_cls = Mock()
    monkeypatch.setattr("src.db.factory.PostgresDB", postgres_cls)
    settings = Settings(
        postgres_db="scraps",
        postgres_runtime_user="api",
        postgres_runtime_password="secret",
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


def test_readiness_probe_bounds_postgres_connection_without_running_adapter() -> None:
    settings = Settings(
        postgres_db="scraps",
        postgres_runtime_user="api",
        postgres_runtime_password="secret",
        postgres_host="postgres",
        postgres_port=5433,
        _env_file=None,
    )
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value

    with patch("src.db.factory.psycopg.connect", return_value=connection) as connect:
        DatabaseFactory.probe(settings, timeout_seconds=1.25)

    connect.assert_called_once_with(
        dbname="scraps",
        user="api",
        password="secret",
        host="postgres",
        port=5433,
        connect_timeout=2,
        autocommit=True,
    )
    cursor.execute.assert_called_once_with("SELECT 1")
    connection.close.assert_called_once_with()


def test_extractor_repositories_reject_a_foreign_adapter() -> None:
    """The factory must not silently return repositories for an unknown adapter."""
    with pytest.raises(ValueError, match="No extractor repositories"):
        DatabaseFactory.extractor_repositories(MagicMock())
