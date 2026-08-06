import pytest
from pydantic import SecretStr, ValidationError

from src.config import Settings


def test_settings_defaults_are_safe_for_local_development() -> None:
    settings = Settings(_env_file=None)

    assert settings.app_name == "Scrapper API"
    assert settings.app_version == "2.0.0"
    assert settings.database_type == "sqlite"
    assert str(settings.sqlite_path) == "scrapper.db"
    assert settings.browser_headless is True
    assert settings.navigation_retries == 3


def test_settings_read_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_TYPE", "postgres")
    monkeypatch.setenv("POSTGRES_PASSWORD", "not-a-real-secret")
    monkeypatch.setenv("POSTGRES_PORT", "6432")
    monkeypatch.setenv("BROWSER_HEADLESS", "false")

    settings = Settings(_env_file=None)

    assert settings.database_type == "postgres"
    assert isinstance(settings.postgres_password, SecretStr)
    assert settings.postgres_password.get_secret_value() == "not-a-real-secret"
    assert settings.postgres_port == 6432
    assert settings.browser_headless is False


def test_settings_reject_unknown_database_type() -> None:
    with pytest.raises(ValidationError):
        Settings(database_type="oracle", _env_file=None)
