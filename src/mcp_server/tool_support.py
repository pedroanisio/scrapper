"""Shared contracts and payload builders for MCP tool registries."""

from collections.abc import Callable
from typing import Any

from src.db.database import IDatabase
from src.domain.capture_job import CaptureRecord
from src.domain.interaction_session import InteractionSession
from src.services.evidence_store import EvidenceSink

TRUST_LABEL = "untrusted-web-content"
DEFAULT_TEXT_SLICE_CHARS = 50_000

type DatabaseProvider = Callable[[], IDatabase]
type GatewayProvider = Callable[[], Any]
type EvidenceProvider = Callable[[], EvidenceSink]
type EmbedderProvider = Callable[[], Any]


def provenance(
    *, source_url: str | None, content_sha256: str | None = None, captured_at: object = None
) -> dict[str, Any]:
    """Describe the origin and trust boundary of web-derived content."""
    envelope: dict[str, Any] = {"trust": TRUST_LABEL, "source_url": source_url}
    if content_sha256:
        envelope["content_sha256"] = content_sha256
    if captured_at is not None:
        envelope["captured_at"] = str(captured_at)
    return envelope


def capture_payload(capture: CaptureRecord, *, screenshot_url: str | None = None) -> dict[str, Any]:
    """Serialize a capture without exposing raw page content."""
    return {
        "capture_id": capture.id,
        "state": capture.state.value,
        "requested_url": capture.requested_url,
        "final_url": capture.final_url,
        "title": capture.title,
        "elapsed_seconds": capture.elapsed_seconds,
        "content_sha256": capture.content_sha256,
        "error_code": capture.error_code,
        "message": capture.message,
        "content_id": capture.scrap_id,
        "unresolved_resources": list(capture.unresolved_resources),
        "http_status": capture.http_status,
        "etag": capture.etag,
        "last_modified": capture.last_modified,
        "screenshot_url": screenshot_url,
    }


def interaction_payload(session: InteractionSession) -> dict[str, Any]:
    """Serialize an interaction session without replaying credentials."""
    return {
        "session_id": session.id,
        "capture_id": session.capture_id,
        "state": session.state.value,
        "created_at": str(session.created_at),
        "updated_at": str(session.updated_at),
        "expires_at": str(session.expires_at),
        "closed_at": str(session.closed_at) if session.closed_at is not None else None,
        "error_code": session.error_code,
        "message": session.message,
    }
