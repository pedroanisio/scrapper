from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables or ``.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "Scrapper API"
    app_version: str = "2.0.0"
    database_type: Literal["sqlite", "postgres"] = "sqlite"
    sqlite_path: Path = Path("scrapper.db")
    postgres_db: str = "database"
    postgres_user: str = "user"
    postgres_password: SecretStr = SecretStr("password")
    postgres_host: str = "db"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    rabbitmq_url: str = "amqp://guest:guest@rabbitmq/"
    scraper_api_url: str = "http://web:5006/api"
    admin_secret_key: SecretStr = SecretStr("change-me")
    browser_headless: bool = True
    browser_page_load_timeout: int = Field(default=20, ge=1)
    navigation_retries: int = Field(default=3, ge=1)
    navigation_retry_delay: float = Field(default=1.0, ge=0)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"


settings = Settings()
