import logging
from importlib import metadata
from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.services.telemetry import CaptureContextFilter, JsonLogFormatter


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
    postgres_db: str = Field(
        default="database",
        description="PostgreSQL database name",
        json_schema_extra={"env_example": "scraped_data"},
    )
    postgres_runtime_user: str = Field(
        default="scrapper_runtime",
        description="Data-only PostgreSQL runtime role name",
    )
    postgres_runtime_password: SecretStr = Field(
        default=SecretStr("password"),
        description="Data-only PostgreSQL runtime role password",
        json_schema_extra={"env_example": "change-me"},
    )
    postgres_owner_user: str = Field(
        default="scrapper_owner",
        description="Migration-only PostgreSQL owner role name",
    )
    postgres_owner_password: SecretStr = Field(
        default=SecretStr("password"),
        description="Migration-only PostgreSQL owner role password",
        json_schema_extra={"env_example": "change-owner-password"},
    )
    postgres_host: str = Field(default="db", description="PostgreSQL host name")
    postgres_port: int = Field(default=5432, ge=1, le=65535, description="PostgreSQL TCP port")
    rabbitmq_url: str = Field(
        default="amqp://guest:guest@rabbitmq/", description="AMQP connection URL"
    )
    # S3-compatible object storage. Postgres keeps capture metadata and the
    # object key; the bytes (screenshots of blocked pages, oversized bodies)
    # live in the bucket, where storing them does not bloat every row read.
    minio_endpoint: str = Field(
        default="http://minio:9000", description="S3-compatible object storage endpoint"
    )
    minio_root_user: str = Field(default="scrapper", description="Object storage access key")
    minio_root_password: SecretStr = Field(
        default=SecretStr("change-me"),
        description="Object storage secret key",
        json_schema_extra={"env_example": "change-me"},
    )
    minio_bucket: str = Field(
        default="scrapper-evidence", description="Bucket holding capture evidence objects"
    )
    minio_secure: bool = Field(default=False, description="Use TLS when talking to object storage")
    screenshot_on_success: bool = Field(
        default=False,
        description=(
            "Retain a screenshot of successfully captured pages, not only failed ones. "
            "Off by default: a successful capture already stores its HTML, so the image "
            "is an extra object per captured page"
        ),
    )
    evidence_url_ttl_seconds: int = Field(
        default=900,
        ge=1,
        le=604800,
        description="Lifetime of a generated capture-evidence URL in seconds",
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
    interaction_service_url: AnyHttpUrl | None = Field(
        default=None,
        description="Private base URL for the isolated visible-browser controller",
    )
    interaction_service_token: SecretStr = Field(
        default=SecretStr("change-me"),
        description="Bearer token shared only by the API and interaction controller",
        json_schema_extra={"env_example": "replace-with-a-long-random-secret"},
    )
    interaction_operator_token: SecretStr = Field(
        default=SecretStr("change-me"),
        description="Operator token required by public interaction-management endpoints",
        json_schema_extra={"env_example": "replace-with-a-different-random-secret"},
    )
    interaction_service_request_timeout: int = Field(
        default=30,
        ge=1,
        description="HTTP timeout for visible-browser controller requests",
    )
    interaction_session_ttl_seconds: int = Field(
        default=600,
        ge=60,
        le=3600,
        description="Operator interaction lifetime in seconds (60 to 3600)",
    )
    novnc_public_url: AnyHttpUrl = Field(
        default=AnyHttpUrl("http://127.0.0.1:6080/vnc.html"),
        description="Operator-reachable noVNC viewer URL; publish only through a trusted channel",
    )
    novnc_token_file: Path = Field(
        default=Path("/run/scrapper/novnc.tokens"),
        description="Ephemeral websockify token-map file inside the interaction container",
    )
    crawl_delay_seconds: float = Field(
        default=5.0,
        ge=0,
        le=3600,
        description="Minimum seconds between outbound captures of one registrable domain",
    )
    max_concurrent_per_domain: int = Field(
        default=1,
        ge=0,
        le=100,
        description="Maximum simultaneous captures per registrable domain; zero disables the cap",
    )
    capture_max_concurrency: int = Field(
        default=4,
        ge=0,
        le=64,
        description=(
            "Maximum simultaneous browser renders inside one capture service container; "
            "zero disables the cap. Bounds Chromium against the container's pids_limit "
            "and shm_size, so it must be raised only alongside those"
        ),
    )
    metrics_dsn: str | None = Field(
        default=None,
        description=(
            "Optional PostgreSQL DSN for cross-process Prometheus metric aggregates; "
            "unset keeps aggregates in process memory"
        ),
    )
    crawl_slot_lease_seconds: float = Field(
        default=120.0,
        ge=1,
        le=3600,
        description="Crash-recovery lifetime for a shared per-domain capture slot",
    )
    scheduler_claim_lease_seconds: float = Field(
        default=7200.0,
        ge=120,
        le=86400,
        description=(
            "Crash-recovery lifetime for a claimed scheduled refetch; keep above the "
            "maximum crawl wait plus capture deadline"
        ),
    )
    crawl_max_depth_limit: int = Field(
        default=5,
        ge=0,
        le=20,
        description="Hard ceiling on a crawl's requested link-following depth",
    )
    crawl_default_max_pages: int = Field(
        default=100,
        ge=1,
        description="Default page cap for a crawl when the request omits one",
    )
    crawl_max_pages_limit: int = Field(
        default=10000,
        ge=1,
        description="Hard ceiling on the number of pages a single crawl may capture",
    )
    crawl_respect_robots: bool = Field(
        default=True,
        description="Default for whether a crawl honors robots.txt and Crawl-delay",
    )
    crawl_robots_user_agent: str = Field(
        default="*",
        description="User-agent token matched against robots.txt groups",
    )
    crawl_robots_timeout: float = Field(
        default=10.0,
        gt=0,
        description="HTTP timeout in seconds for fetching a site's robots.txt",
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
    firecrawl_ingest_secret: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Shared secret verifying the HMAC-SHA256 `X-Firecrawl-Signature` on "
            "`POST /api/ingest/firecrawl`. Empty disables the endpoint, so a "
            "deployment that never ingests exposes no unauthenticated write path"
        ),
        json_schema_extra={"env_example": ""},
    )
    firecrawl_ingest_max_bytes: int = Field(
        default=10 * 1024 * 1024,
        ge=1024,
        description="Largest accepted Firecrawl webhook body in bytes",
    )
    ollama_base_url: AnyHttpUrl = Field(
        default=AnyHttpUrl("http://ollama:11434"),
        description=(
            "Ollama server used for embeddings. Local by default so no API key "
            "travels with a deployment and no captured content leaves the host"
        ),
    )
    embedding_model: str = Field(
        default="nomic-embed-text",
        description=(
            "Embedding model name. Its output width is baked into the "
            "capture_chunks.embedding column, so changing this to a model of a "
            "different width requires a migration and a full re-embed"
        ),
    )
    embedding_request_timeout: float = Field(
        default=120.0, gt=0, description="Timeout in seconds for one embedding request"
    )
    embedding_batch_size: int = Field(
        default=25,
        ge=1,
        description="Captures embedded per sweep before the worker yields",
    )
    embedding_poll_interval: float = Field(
        default=15.0,
        gt=0,
        description="Seconds between embedding sweeps when nothing is pending",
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
    handler = logging.StreamHandler()
    handler.addFilter(CaptureContextFilter())
    handler.setFormatter(JsonLogFormatter())
    logging.basicConfig(level=level or settings.log_level, handlers=[handler])
