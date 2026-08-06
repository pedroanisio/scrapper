"""Credential-free controller for a headed browser exposed through noVNC."""

from __future__ import annotations

import secrets
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field, HttpUrl

from src.api.schemas import HealthResponse
from src.capture_app import CaptureServiceResponse
from src.config import Settings, configure_logging
from src.config import settings as default_settings
from src.services.network_policy import UnsafeDestination
from src.services.novnc import (
    NoVNCSessionManager,
    SessionCapacityExceeded,
    SessionExpired,
    SessionNotFound,
    WebsockifyTokenStore,
)


class InteractionServiceRequest(BaseModel):
    """Internal request to provision one visible browser."""

    session_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    url: HttpUrl
    ttl_seconds: int = Field(ge=60, le=3600)


class InteractionServiceResponse(BaseModel):
    """Fresh session metadata including the non-persisted viewer URL."""

    session_id: str
    viewer_url: HttpUrl
    expires_at: str


class InteractionCloseResponse(BaseModel):
    """Idempotent browser teardown result."""

    closed: bool
    session_id: str


def _default_manager(settings: Settings) -> NoVNCSessionManager:
    return NoVNCSessionManager(
        public_url=str(settings.novnc_public_url),
        token_store=WebsockifyTokenStore(settings.novnc_token_file, vnc_target="127.0.0.1:5900"),
        page_load_timeout=settings.browser_page_load_timeout,
    )


def create_interaction_app(
    settings: Settings = default_settings,
    *,
    manager: NoVNCSessionManager | None = None,
) -> FastAPI:
    """Build the private interaction controller over an injectable manager."""
    configure_logging(settings.log_level)
    sessions = manager or _default_manager(settings)
    expected_token = settings.interaction_service_token.get_secret_value()
    application = FastAPI(
        title="Scrapper Interaction Service",
        version=settings.app_version,
        description="Internal controller for bounded operator-visible browser sessions.",
    )

    async def authorize(
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        supplied = authorization or ""
        expected = f"Bearer {expected_token}"
        if not secrets.compare_digest(supplied, expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Valid interaction service credentials are required",
            )

    @application.get("/health", response_model=HealthResponse, tags=["system"])
    async def health() -> HealthResponse:
        return HealthResponse(version=settings.app_version)

    @application.post(
        "/sessions",
        response_model=InteractionServiceResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["interaction"],
    )
    async def start_session(
        request: InteractionServiceRequest, _auth: None = Depends(authorize)
    ) -> InteractionServiceResponse:
        if request.ttl_seconds > settings.interaction_session_ttl_seconds:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Requested TTL exceeds the configured interaction limit",
            )
        try:
            session = sessions.start(
                request.session_id,
                str(request.url),
                ttl_seconds=request.ttl_seconds,
            )
        except SessionCapacityExceeded as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except UnsafeDestination as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return InteractionServiceResponse(
            session_id=session.id,
            viewer_url=session.viewer_url,
            expires_at=session.expires_at.isoformat(),
        )

    @application.post(
        "/sessions/{session_id}/snapshot",
        response_model=CaptureServiceResponse,
        response_model_exclude_none=True,
        tags=["interaction"],
    )
    async def snapshot_session(
        session_id: str, _auth: None = Depends(authorize)
    ) -> CaptureServiceResponse:
        try:
            observation = sessions.snapshot(session_id)
        except SessionNotFound as exc:
            raise HTTPException(status_code=404, detail="Interaction session not found") from exc
        except SessionExpired as exc:
            raise HTTPException(status_code=410, detail="Interaction session expired") from exc
        except UnsafeDestination as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return CaptureServiceResponse.from_observation(observation)

    @application.delete(
        "/sessions/{session_id}",
        response_model=InteractionCloseResponse,
        tags=["interaction"],
    )
    async def close_session(
        session_id: str, _auth: None = Depends(authorize)
    ) -> InteractionCloseResponse:
        closed = sessions.close(session_id)
        return InteractionCloseResponse(closed=closed, session_id=session_id)

    return application


app = create_interaction_app()
