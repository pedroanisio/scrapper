"""Credential-free internal ASGI service for bounded browser capture."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from typing import Protocol

from fastapi import FastAPI
from pydantic import BaseModel, Field, HttpUrl

from src.api.schemas import HealthResponse
from src.config import Settings, configure_logging
from src.config import settings as default_settings
from src.services.capture import CaptureConfig, CaptureObservation, CaptureOutcome
from src.services.capture_client import capture_config
from src.services.capture_engines import CaptureEngine, capture_with_fallback, resolve_engine_order
from src.services.telemetry import capture_context


class CaptureServiceRequest(BaseModel):
    """Internal request accepted from the public API container."""

    url: HttpUrl
    etag: str | None = Field(default=None, max_length=1024)
    last_modified: str | None = Field(default=None, max_length=1024)
    capture_id: int | None = Field(default=None, gt=0)


class EngineAttemptResponse(BaseModel):
    """One engine's terminal result inside a dual-track capture."""

    engine: str
    outcome: CaptureOutcome
    error_code: str | None = None
    elapsed_seconds: float = 0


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
    engine: str | None = None
    attempts: list[EngineAttemptResponse] = Field(default_factory=list)
    unresolved_resources: list[str] = Field(default_factory=list)
    http_status: int | None = Field(default=None, ge=100, le=599)
    etag: str | None = None
    last_modified: str | None = None

    @classmethod
    def from_observation(cls, observation: CaptureObservation) -> "CaptureServiceResponse":
        fields = dict(observation.__dict__)
        attempts = fields.pop("attempts", ())
        # Drop the evidence bytes explicitly. Pydantic silently ignores an extra
        # key today, so this is not a live leak — but the moment this model grows
        # a matching field or `extra="allow"`, a raw PNG would start travelling
        # inside every capture response. The screenshot reaches clients as a
        # presigned URL on the capture record, never as a body payload.
        fields.pop("screenshot", None)
        return cls(
            **fields,
            attempts=[
                EngineAttemptResponse(
                    engine=str(attempt.engine),
                    outcome=attempt.outcome,
                    error_code=attempt.error_code,
                    elapsed_seconds=attempt.elapsed_seconds,
                )
                for attempt in attempts
            ],
        )


class CaptureRunner(Protocol):
    """Async boundary used by the ASGI route and its in-process tests."""

    def __call__(
        self,
        url: str,
        config: CaptureConfig,
        *,
        deadline_seconds: float,
        engines: Sequence[CaptureEngine],
    ) -> Awaitable[CaptureObservation]: ...


async def _capture_off_thread(
    url: str,
    config: CaptureConfig,
    *,
    deadline_seconds: float,
    engines: Sequence[CaptureEngine],
) -> CaptureObservation:
    return await asyncio.to_thread(
        capture_with_fallback,
        url,
        config,
        deadline_seconds=deadline_seconds,
        engines=engines,
    )


@asynccontextmanager
async def _null_gate() -> AsyncIterator[None]:
    """Admit a render immediately; used when the concurrency cap is disabled."""
    yield


def _render_gate(limit: int) -> Callable[[], AbstractAsyncContextManager[None]]:
    """Build the admission gate bounding simultaneous renders in this container.

    The semaphore is created lazily, on first use, rather than at app-build
    time: ``asyncio.Semaphore`` binds to the running loop, and the app object is
    constructed at import (module-level ``app``) before uvicorn starts its loop.
    Building it eagerly would bind it to the wrong loop and deadlock.
    """
    if limit <= 0:
        return _null_gate

    semaphore: asyncio.Semaphore | None = None

    @asynccontextmanager
    async def gate() -> AsyncIterator[None]:
        nonlocal semaphore
        if semaphore is None:
            semaphore = asyncio.Semaphore(limit)
        async with semaphore:
            yield

    return gate


def create_capture_app(
    settings: Settings = default_settings,
    *,
    capture_runner: CaptureRunner = _capture_off_thread,
) -> FastAPI:
    """Build the internal capture service without database or broker dependencies."""
    configure_logging(settings.log_level)
    application = FastAPI(
        title="Scrapper Capture Service",
        version=settings.app_version,
        description="Internal credential-free browser capture boundary.",
    )
    # Chromium, not the event loop, is the scarce resource here: each render
    # forks a browser against a fixed pids_limit and shm_size. Callers scale
    # horizontally (N capture_worker replicas), so without this gate their
    # queue backpressure would arrive as fork pressure and fail every capture
    # with BlockingIOError rather than simply queueing.
    gate = _render_gate(settings.capture_max_concurrency)

    @application.get("/health", response_model=HealthResponse, tags=["system"])
    async def health() -> HealthResponse:
        return HealthResponse(version=settings.app_version)

    @application.post("/capture", response_model=CaptureServiceResponse, tags=["capture"])
    async def capture(request: CaptureServiceRequest) -> CaptureServiceResponse:
        conditional_headers: list[tuple[str, str]] = []
        if request.etag:
            conditional_headers.append(("If-None-Match", request.etag))
        if request.last_modified:
            conditional_headers.append(("If-Modified-Since", request.last_modified))
        config = replace(
            capture_config(settings),
            conditional_headers=tuple(conditional_headers),
        )
        with capture_context(request.capture_id):
            async with gate():
                observation = await capture_runner(
                    str(request.url),
                    config,
                    deadline_seconds=settings.browser_capture_timeout,
                    engines=resolve_engine_order(settings.capture_engine_track),
                )
        return CaptureServiceResponse.from_observation(observation)

    return application


app = create_capture_app()
