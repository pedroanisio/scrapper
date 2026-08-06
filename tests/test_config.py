import logging

import pytest
from pydantic import SecretStr, ValidationError

from src import config
from src.config import Settings, configure_logging, settings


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


def test_app_version_comes_from_package_metadata() -> None:
    assert Settings(_env_file=None).app_version == config.metadata.version("scrapper")


def test_package_version_falls_back_when_package_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(_name: str) -> str:
        raise config.metadata.PackageNotFoundError

    monkeypatch.setattr(config.metadata, "version", missing)

    assert config._package_version() == "0.0.0+unknown"


def test_configure_logging_honors_settings_and_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: captured.update(kwargs))

    configure_logging()
    assert captured["level"] == settings.log_level

    configure_logging("DEBUG")
    assert captured["level"] == "DEBUG"
