"""Authenticated REST lifecycle for human challenge remediation."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, status
from fastapi.concurrency import run_in_threadpool

from src.api.interaction_schemas import (
    InteractionMetadataResponse,
    InteractionResolveResponse,
    InteractionStartResponse,
)
from src.api.schemas import CaptureMetadataResponse
from src.application.interaction_use_cases import (
    ChallengeStillPresent,
    InteractionConflict,
    InteractionExpired,
    cancel_interaction,
    resolve_interaction,
    start_interaction,
)
from src.config import Settings, settings
from src.db.database import IDatabase
from src.db.factory import DatabaseFactory
from src.services.interaction_client import (
    HttpInteractionGateway,
    InteractionGateway,
    InteractionServiceError,
)

router = APIRouter()


def get_interaction_settings() -> Settings:
    """Return interaction settings through an application-overridable boundary."""
    return settings


def get_interaction_database() -> Iterator[IDatabase]:
    """Yield one persistence adapter and close it after the request."""
    database = DatabaseFactory.from_settings(settings)
    try:
        yield database
    finally:
        database.close()


def get_interaction_gateway(
    runtime_settings: Annotated[Settings, Depends(get_interaction_settings)],
) -> InteractionGateway:
    """Build the authenticated client for the private interaction controller."""
    if runtime_settings.interaction_service_url is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Visible-browser interaction is not configured",
        )
    return HttpInteractionGateway(
        str(runtime_settings.interaction_service_url),
        service_token=runtime_settings.interaction_service_token.get_secret_value(),
        request_timeout=runtime_settings.interaction_service_request_timeout,
    )


async def authorize_interaction_operator(
    runtime_settings: Annotated[Settings, Depends(get_interaction_settings)],
    x_interaction_token: Annotated[str | None, Header(alias="X-Interaction-Token")] = None,
) -> None:
    """Require the operator token without exposing it in errors or logs."""
    supplied = x_interaction_token or ""
    expected = runtime_settings.interaction_operator_token.get_secret_value()
    if not secrets.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Valid interaction operator credentials are required",
        )


InteractionDatabase = Annotated[IDatabase, Depends(get_interaction_database)]
InteractionGatewayDependency = Annotated[InteractionGateway, Depends(get_interaction_gateway)]
OperatorAuth = Annotated[None, Depends(authorize_interaction_operator)]


@router.post(
    "/captures/{capture_id}/interaction-sessions",
    response_model=InteractionStartResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    tags=["interaction"],
)
async def create_interaction_session(
    capture_id: Annotated[int, Path(gt=0)],
    database: InteractionDatabase,
    gateway: InteractionGatewayDependency,
    _auth: OperatorAuth,
    runtime_settings: Annotated[Settings, Depends(get_interaction_settings)],
) -> InteractionStartResponse:
    """Provision a short-lived noVNC session for a challenge-blocked capture."""
    try:
        result = await run_in_threadpool(
            start_interaction,
            capture_id,
            database=database,
            gateway=gateway,
            ttl_seconds=runtime_settings.interaction_session_ttl_seconds,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Capture not found") from exc
    except (InteractionConflict, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (InteractionServiceError, RuntimeError) as exc:
        raise HTTPException(
            status_code=502, detail="Unable to provision interaction session"
        ) from exc
    metadata = InteractionMetadataResponse.from_record(result.session)
    return InteractionStartResponse(**metadata.model_dump(), viewer_url=result.viewer_url)


@router.get(
    "/interaction-sessions/{session_id}",
    response_model=InteractionMetadataResponse,
    response_model_exclude_none=True,
    tags=["interaction"],
)
async def get_interaction_session(
    session_id: str, database: InteractionDatabase, _auth: OperatorAuth
) -> InteractionMetadataResponse:
    """Return sanitized lifecycle metadata; viewer access is never replayed."""
    session = await run_in_threadpool(database.get_interaction_session, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Interaction session not found")
    return InteractionMetadataResponse.from_record(session)


@router.post(
    "/interaction-sessions/{session_id}/resolve",
    response_model=InteractionResolveResponse,
    response_model_exclude_none=True,
    tags=["interaction"],
)
async def resolve_interaction_session(
    session_id: str,
    database: InteractionDatabase,
    gateway: InteractionGatewayDependency,
    _auth: OperatorAuth,
) -> InteractionResolveResponse:
    """Snapshot a cleared page and enter the normal extraction pipeline."""
    try:
        result = await run_in_threadpool(
            resolve_interaction, session_id, database=database, gateway=gateway
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Interaction session not found") from exc
    except InteractionExpired as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    except (ChallengeStillPresent, InteractionConflict, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (InteractionServiceError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail="Unable to resolve interaction") from exc
    return InteractionResolveResponse(
        session=InteractionMetadataResponse.from_record(result.session),
        capture=CaptureMetadataResponse.from_record(result.capture),
        content_id=result.content_id,
    )


@router.delete(
    "/interaction-sessions/{session_id}",
    response_model=InteractionMetadataResponse,
    response_model_exclude_none=True,
    tags=["interaction"],
)
async def delete_interaction_session(
    session_id: str,
    database: InteractionDatabase,
    gateway: InteractionGatewayDependency,
    _auth: OperatorAuth,
) -> InteractionMetadataResponse:
    """Cancel an active session and terminate its capture workflow."""
    try:
        session = await run_in_threadpool(
            cancel_interaction, session_id, database=database, gateway=gateway
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Interaction session not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return InteractionMetadataResponse.from_record(session)
