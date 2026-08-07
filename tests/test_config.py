import logging

import pytest
from pydantic import SecretStr, ValidationError

from src import config
from src.config import Settings, configure_logging, settings
from src.services.telemetry import CaptureContextFilter, JsonLogFormatter


def test_settings_defaults_are_safe_for_local_development() -> None:
    settings = Settings(_env_file=None)

    assert settings.app_name == "Scrapper API"
    assert settings.app_version == "2.2.0"
    assert settings.database_type == "sqlite"
    assert str(settings.sqlite_path) == "scrapper.db"
    assert settings.browser_headless is True
    assert settings.browser_capture_timeout == 90
    assert settings.navigation_retries == 3
    assert settings.outbox_poll_interval == 1.0
    assert settings.outbox_batch_size == 100
    assert settings.capture_service_url is None
    assert settings.capture_service_request_timeout == 100
    assert settings.interaction_service_url is None
    assert settings.interaction_service_request_timeout == 30
    assert settings.interaction_session_ttl_seconds == 600
    assert settings.interaction_operator_token.get_secret_value() == "change-me"
    assert str(settings.novnc_public_url) == "http://127.0.0.1:6080/vnc.html"
    assert str(settings.novnc_token_file) == "/run/scrapper/novnc.tokens"
    assert settings.crawl_delay_seconds == 5.0
    assert settings.max_concurrent_per_domain == 1
    assert str(settings.crawl_ledger_path) == "crawl-policy.db"
    assert settings.metrics_path is None
    assert settings.crawl_slot_lease_seconds == 120.0
    assert settings.scheduler_claim_lease_seconds == 7200.0


def test_settings_read_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_TYPE", "postgres")
    monkeypatch.setenv("POSTGRES_PASSWORD", "not-a-real-secret")
    monkeypatch.setenv("POSTGRES_PORT", "6432")
    monkeypatch.setenv("BROWSER_HEADLESS", "false")
    monkeypatch.setenv("BROWSER_CAPTURE_TIMEOUT", "45")
    monkeypatch.setenv("OUTBOX_POLL_INTERVAL", "0.25")
    monkeypatch.setenv("OUTBOX_BATCH_SIZE", "25")
    monkeypatch.setenv("CAPTURE_SERVICE_URL", "http://capture:5010")
    monkeypatch.setenv("CAPTURE_SERVICE_REQUEST_TIMEOUT", "50")
    monkeypatch.setenv("INTERACTION_SERVICE_URL", "http://interaction:5020")
    monkeypatch.setenv("INTERACTION_SERVICE_TOKEN", "internal-secret")
    monkeypatch.setenv("INTERACTION_SERVICE_REQUEST_TIMEOUT", "25")
    monkeypatch.setenv("INTERACTION_SESSION_TTL_SECONDS", "900")
    monkeypatch.setenv("INTERACTION_OPERATOR_TOKEN", "operator-secret")
    monkeypatch.setenv("NOVNC_PUBLIC_URL", "https://ops.example/vnc.html")
    monkeypatch.setenv("NOVNC_TOKEN_FILE", "/tmp/scrapper-novnc.tokens")
    monkeypatch.setenv("CRAWL_DELAY_SECONDS", "7.5")
    monkeypatch.setenv("MAX_CONCURRENT_PER_DOMAIN", "3")
    monkeypatch.setenv("CRAWL_LEDGER_PATH", "/tmp/shared-crawl.db")
    monkeypatch.setenv("METRICS_PATH", "/tmp/shared-metrics.db")
    monkeypatch.setenv("CRAWL_SLOT_LEASE_SECONDS", "180")
    monkeypatch.setenv("SCHEDULER_CLAIM_LEASE_SECONDS", "900")

    settings = Settings(_env_file=None)

    assert settings.database_type == "postgres"
    assert isinstance(settings.postgres_password, SecretStr)
    assert settings.postgres_password.get_secret_value() == "not-a-real-secret"
    assert settings.postgres_port == 6432
    assert settings.browser_headless is False
    assert settings.browser_capture_timeout == 45
    assert settings.outbox_poll_interval == 0.25
    assert settings.outbox_batch_size == 25
    assert str(settings.capture_service_url) == "http://capture:5010/"
    assert settings.capture_service_request_timeout == 50
    assert str(settings.interaction_service_url) == "http://interaction:5020/"
    assert settings.interaction_service_token.get_secret_value() == "internal-secret"
    assert settings.interaction_service_request_timeout == 25
    assert settings.interaction_session_ttl_seconds == 900
    assert settings.interaction_operator_token.get_secret_value() == "operator-secret"
    assert str(settings.novnc_public_url) == "https://ops.example/vnc.html"
    assert str(settings.novnc_token_file) == "/tmp/scrapper-novnc.tokens"
    assert settings.crawl_delay_seconds == 7.5
    assert settings.max_concurrent_per_domain == 3
    assert str(settings.crawl_ledger_path) == "/tmp/shared-crawl.db"
    assert str(settings.metrics_path) == "/tmp/shared-metrics.db"
    assert settings.crawl_slot_lease_seconds == 180.0
    assert settings.scheduler_claim_lease_seconds == 900.0


def test_settings_reject_non_positive_capture_deadline() -> None:
    with pytest.raises(ValidationError):
        Settings(browser_capture_timeout=0, _env_file=None)


@pytest.mark.parametrize(
    "values",
    [{"outbox_poll_interval": 0}, {"outbox_batch_size": 0}],
)
def test_settings_reject_invalid_outbox_controls(values: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        Settings(**values, _env_file=None)


def test_settings_reject_unknown_database_type() -> None:
    with pytest.raises(ValidationError):
        Settings(database_type="oracle", _env_file=None)


@pytest.mark.parametrize("ttl", [59, 3601])
def test_settings_reject_interaction_ttl_outside_bounded_window(ttl: int) -> None:
    with pytest.raises(ValidationError):
        Settings(interaction_session_ttl_seconds=ttl, _env_file=None)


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
    handlers = captured["handlers"]
    assert isinstance(handlers, list)
    assert len(handlers) == 1
    assert isinstance(handlers[0].formatter, JsonLogFormatter)
    assert any(isinstance(log_filter, CaptureContextFilter) for log_filter in handlers[0].filters)

    configure_logging("DEBUG")
    assert captured["level"] == "DEBUG"
