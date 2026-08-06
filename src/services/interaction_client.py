"""Credential-bearing client for the internal visible-browser service."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import quote

from src.services.capture import CaptureObservation, CaptureOutcome

type UrlOpener = Callable[..., Any]


class InteractionServiceError(RuntimeError):
    """Sanitized failure at the internal interaction-service boundary."""


@dataclass(frozen=True)
class ProvisionedInteraction:
    """One freshly provisioned noVNC session and its one-time viewer URL."""

    session_id: str
    viewer_url: str
    expires_at: datetime


class InteractionGateway(Protocol):  # pragma: no cover - structural contract
    """Operator-browser operations used by application orchestration."""

    def start(self, session_id: str, url: str, *, ttl_seconds: int) -> ProvisionedInteraction: ...

    def snapshot(self, session_id: str) -> CaptureObservation: ...

    def close(self, session_id: str) -> None: ...


class HttpInteractionGateway:
    """Call the isolated noVNC controller over its private HTTP API."""

    def __init__(
        self,
        service_url: str,
        *,
        service_token: str,
        request_timeout: float = 30,
        opener: UrlOpener = urllib.request.urlopen,
    ) -> None:
        self.service_url = service_url.rstrip("/")
        self.service_token = service_token
        self.request_timeout = request_timeout
        self._opener = opener

    def _request(
        self, path: str, *, method: str, payload: dict[str, object] | None = None
    ) -> dict[str, Any]:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            f"{self.service_url}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.service_token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with self._opener(request, timeout=self.request_timeout) as response:
                parsed = json.loads(response.read())
            if not isinstance(parsed, dict):
                raise ValueError("response is not an object")
            return parsed
        except (urllib.error.URLError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise InteractionServiceError("Interaction service unavailable.") from exc

    def start(self, session_id: str, url: str, *, ttl_seconds: int) -> ProvisionedInteraction:
        payload = self._request(
            "/sessions",
            method="POST",
            payload={"session_id": session_id, "url": url, "ttl_seconds": ttl_seconds},
        )
        try:
            return ProvisionedInteraction(
                session_id=str(payload["session_id"]),
                viewer_url=str(payload["viewer_url"]),
                expires_at=datetime.fromisoformat(str(payload["expires_at"])),
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise InteractionServiceError(
                "Interaction service returned an invalid response."
            ) from exc

    def snapshot(self, session_id: str) -> CaptureObservation:
        safe_id = quote(session_id, safe="")
        payload = self._request(f"/sessions/{safe_id}/snapshot", method="POST", payload={})
        try:
            return CaptureObservation(
                outcome=CaptureOutcome(str(payload["outcome"])),
                requested_url=str(payload["requested_url"]),
                final_url=(
                    str(payload["final_url"]) if payload.get("final_url") is not None else None
                ),
                title=str(payload.get("title", "")),
                elapsed_seconds=float(payload.get("elapsed_seconds", 0)),
                content_sha256=(
                    str(payload["content_sha256"])
                    if payload.get("content_sha256") is not None
                    else None
                ),
                content=(str(payload["content"]) if payload.get("content") is not None else None),
                error_code=(
                    str(payload["error_code"]) if payload.get("error_code") is not None else None
                ),
                message=(str(payload["message"]) if payload.get("message") is not None else None),
                unresolved_resources=tuple(
                    str(url) for url in payload.get("unresolved_resources", [])
                ),
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise InteractionServiceError(
                "Interaction service returned an invalid response."
            ) from exc

    def close(self, session_id: str) -> None:
        safe_id = quote(session_id, safe="")
        self._request(f"/sessions/{safe_id}", method="DELETE")
