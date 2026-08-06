"""Public REST models for operator-visible browser interaction."""

from datetime import datetime

from pydantic import BaseModel, Field, HttpUrl

from src.api.schemas import CaptureMetadataResponse
from src.domain.interaction_session import InteractionSession, InteractionState


class InteractionMetadataResponse(BaseModel):
    """Persisted session metadata without any viewer credential."""

    session_id: str
    capture_id: int = Field(gt=0)
    state: InteractionState
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    closed_at: datetime | None = None
    error_code: str | None = None
    message: str | None = None

    @classmethod
    def from_record(cls, session: InteractionSession) -> "InteractionMetadataResponse":
        return cls(
            session_id=session.id,
            capture_id=session.capture_id,
            state=session.state,
            created_at=session.created_at,
            updated_at=session.updated_at,
            expires_at=session.expires_at,
            closed_at=session.closed_at,
            error_code=session.error_code,
            message=session.message,
        )


class InteractionStartResponse(InteractionMetadataResponse):
    """Fresh session metadata plus the return-once operator viewer URL."""

    viewer_url: HttpUrl


class InteractionResolveResponse(BaseModel):
    """Resolved session and its capture-pipeline result."""

    session: InteractionMetadataResponse
    capture: CaptureMetadataResponse
    content_id: int = Field(gt=0)
