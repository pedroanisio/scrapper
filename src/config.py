import logging
from importlib import metadata
from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def _package_version() -> str:
    """Resolve the installed package version; ``pyproject.toml`` is the single source."""
    try:
        return metadata.version("scrapper")
    except metadata.PackageNotFoundError:
        return "0.0.0+unknown"


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables or ``.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = Field(default="Scrapper API", description="Service title shown in API docs")
    app_version: str = Field(
        default_factory=_package_version,
        description="Reported service version; defaults to the installed package version",
    )
    database_type: Literal["sqlite", "postgres"] = Field(
        default="sqlite", description="Persistence backend: `sqlite` or `postgres`"
    )
    sqlite_path: Path = Field(default=Path("scrapper.db"), description="SQLite database file path")
    postgres_db: str = Field(
        default="database",
        description="PostgreSQL database name",
        json_schema_extra={"env_example": "scraped_data"},
    )
    postgres_user: str = Field(
        default="user",
        description="PostgreSQL role name",
        json_schema_extra={"env_example": "scrapper"},
    )
    postgres_password: SecretStr = Field(
        default=SecretStr("password"),
        description="PostgreSQL role password",
        json_schema_extra={"env_example": "change-me"},
    )
    postgres_host: str = Field(default="db", description="PostgreSQL host name")
    postgres_port: int = Field(default=5432, ge=1, le=65535, description="PostgreSQL TCP port")
    rabbitmq_url: str = Field(
        default="amqp://guest:guest@rabbitmq/", description="AMQP connection URL"
    )
    outbox_poll_interval: float = Field(
        default=1.0,
        gt=0,
        description="Seconds the outbox dispatcher waits between delivery batches",
    )
    outbox_batch_size: int = Field(
        default=100,
        ge=1,
        description="Maximum pending outbox events attempted in one delivery batch",
    )
    scraper_api_url: str = Field(
        default="http://web:5006/api",
        description="Base URL the admin UI uses to reach the scraper API",
    )
    capture_service_url: AnyHttpUrl | None = Field(
        default=None,
        description=("Private base URL for the isolated capture service; local capture when unset"),
    )
    capture_service_request_timeout: int = Field(
        default=100,
        ge=1,
        description="HTTP timeout for isolated capture requests; keep above capture deadline",
    )
    admin_secret_key: SecretStr = Field(
        default=SecretStr("change-me"), description="Flask session signing secret"
    )
    browser_headless: bool = Field(default=True, description="Run Chrome without a visible window")
    browser_page_load_timeout: int = Field(
        default=20, ge=1, description="Page-load timeout in seconds"
    )
    browser_capture_timeout: int = Field(
        default=90,
        ge=1,
        description=(
            "Hard whole-capture deadline in seconds, including browser startup and teardown"
        ),
    )
    capture_engine_track: Literal["selenium", "playwright", "selenium_only", "playwright_only"] = (
        Field(
            default="selenium",
            description=(
                "Dual-track capture order: `selenium` tries Selenium then falls back to "
                "Playwright, `playwright` inverts it, and the `_only` tracks disable fallback"
            ),
        )
    )
    navigation_retries: int = Field(default=3, ge=1, description="Maximum page-load attempts")
    navigation_retry_delay: float = Field(
        default=1.0, ge=0, description="Delay between navigation retries in seconds"
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO", description="Root log level for all processes"
    )


settings = Settings()


def configure_logging(level: str | None = None) -> None:
    """Configure root logging once, honoring the configured level.

    ``logging.basicConfig`` is a no-op when the root logger already has
    handlers, so repeated calls (tests, app factories) are safe.
    """
    logging.basicConfig(
        level=level or settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
