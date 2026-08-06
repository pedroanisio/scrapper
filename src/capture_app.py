"""Credential-free internal ASGI service for bounded browser capture."""

from asyncio import to_thread

from fastapi import FastAPI
from pydantic import BaseModel, HttpUrl

from src.api.schemas import HealthResponse
from src.config import Settings, configure_logging
from src.config import settings as default_settings
from src.services.capture import CaptureObservation, CaptureOutcome, capture_with_deadline
from src.services.capture_client import capture_config


class CaptureServiceRequest(BaseModel):
    """Internal request accepted from the public API container."""

    url: HttpUrl


class CaptureServiceResponse(BaseModel):
    """Wire-safe representation of a complete capture observation."""

    outcome: CaptureOutcome
    requested_url: str
    final_url: str | None = None
    title: str = ""
    elapsed_seconds: float = 0
    content_sha256: str | None = None
    content: str | None = None
    error_code: str | None = None
    message: str | None = None

    @classmethod
    def from_observation(cls, observation: CaptureObservation) -> "CaptureServiceResponse":
        return cls(**observation.__dict__)


def create_capture_app(settings: Settings = default_settings) -> FastAPI:
    """Build the internal capture service without database or broker dependencies."""
    configure_logging(settings.log_level)
    application = FastAPI(
        title="Scrapper Capture Service",
        version=settings.app_version,
        description="Internal credential-free browser capture boundary.",
    )

    @application.get("/health", response_model=HealthResponse, tags=["system"])
    async def health() -> HealthResponse:
        return HealthResponse(version=settings.app_version)

    @application.post("/capture", response_model=CaptureServiceResponse, tags=["capture"])
    async def capture(request: CaptureServiceRequest) -> CaptureServiceResponse:
        observation = await to_thread(
            capture_with_deadline,
            str(request.url),
            capture_config(settings),
            deadline_seconds=settings.browser_capture_timeout,
        )
        return CaptureServiceResponse.from_observation(observation)

    return application


app = create_capture_app()
