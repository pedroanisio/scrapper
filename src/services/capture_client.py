"""Capture gateway implementations for local and isolated browser execution."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol

from src.config import Settings
from src.services.capture import (
    CaptureConfig,
    CaptureObservation,
    CaptureOutcome,
)
from src.services.capture_engines import (
    CaptureEngine,
    EngineAttempt,
    capture_with_fallback,
    resolve_engine_order,
)


@dataclass(frozen=True)
class HttpValidators:
    """Server-provided validators used for a later conditional main-document GET."""

    etag: str | None = None
    last_modified: str | None = None

    def request_headers(self) -> tuple[tuple[str, str], ...]:
        headers: list[tuple[str, str]] = []
        if self.etag:
            headers.append(("If-None-Match", self.etag))
        if self.last_modified:
            headers.append(("If-Modified-Since", self.last_modified))
        return tuple(headers)


class CaptureGateway(Protocol):
    """Boundary used by the public API to request one bounded capture."""

    def capture(
        self,
        url: str,
        *,
        validators: HttpValidators | None = None,
        capture_id: int | None = None,
    ) -> CaptureObservation: ...


type CaptureFunction = Callable[..., CaptureObservation]
type UrlOpener = Callable[..., Any]


class LocalCaptureGateway:
    """Run the dual-track child-process capture boundary in the current service."""

    def __init__(
        self,
        config: CaptureConfig,
        *,
        deadline_seconds: float,
        engine_track: str = "selenium",
        capture: CaptureFunction = capture_with_fallback,
    ) -> None:
        self.config = config
        self.deadline_seconds = deadline_seconds
        self.engines = resolve_engine_order(engine_track)
        self._capture = capture

    def capture(
        self,
        url: str,
        *,
        validators: HttpValidators | None = None,
        capture_id: int | None = None,
    ) -> CaptureObservation:
        config = (
            self.config
            if validators is None
            else replace(self.config, conditional_headers=validators.request_headers())
        )
        return self._capture(
            url,
            config,
            deadline_seconds=self.deadline_seconds,
            engines=self.engines,
        )


class HttpCaptureGateway:
    """Call the credential-free capture service over its private network endpoint."""

    def __init__(
        self,
        base_url: str,
        *,
        request_timeout: float,
        opener: UrlOpener = urllib.request.urlopen,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.request_timeout = request_timeout
        self._opener = opener

    @staticmethod
    def _failure(url: str, *, invalid_response: bool = False) -> CaptureObservation:
        return CaptureObservation(
            outcome=CaptureOutcome.CAPTURE_FAILED,
            requested_url=url,
            error_code=(
                "invalid_capture_response" if invalid_response else "capture_service_unavailable"
            ),
            message=(
                "The isolated capture service returned an invalid response."
                if invalid_response
                else "The isolated capture service is unavailable."
            ),
        )

    def capture(
        self,
        url: str,
        *,
        validators: HttpValidators | None = None,
        capture_id: int | None = None,
    ) -> CaptureObservation:
        request_payload: dict[str, object] = {"url": url}
        if capture_id is not None:
            request_payload["capture_id"] = capture_id
        if validators is not None:
            if validators.etag:
                request_payload["etag"] = validators.etag
            if validators.last_modified:
                request_payload["last_modified"] = validators.last_modified
        request = urllib.request.Request(
            f"{self.base_url}/capture",
            data=json.dumps(request_payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener(request, timeout=self.request_timeout) as response:
                payload = json.loads(response.read().decode())
        except (OSError, urllib.error.URLError):
            return self._failure(url)
        try:
            if not isinstance(payload, dict):
                raise TypeError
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
                engine=(str(payload["engine"]) if payload.get("engine") is not None else None),
                attempts=tuple(
                    EngineAttempt(
                        engine=CaptureEngine(str(attempt["engine"])),
                        outcome=CaptureOutcome(str(attempt["outcome"])),
                        error_code=(
                            str(attempt["error_code"])
                            if attempt.get("error_code") is not None
                            else None
                        ),
                        elapsed_seconds=float(attempt.get("elapsed_seconds", 0)),
                    )
                    for attempt in payload.get("attempts", [])
                ),
                unresolved_resources=tuple(
                    str(url) for url in payload.get("unresolved_resources", [])
                ),
                http_status=(
                    int(payload["http_status"]) if payload.get("http_status") is not None else None
                ),
                etag=(str(payload["etag"]) if payload.get("etag") is not None else None),
                last_modified=(
                    str(payload["last_modified"])
                    if payload.get("last_modified") is not None
                    else None
                ),
            )
        except (KeyError, TypeError, ValueError):
            return self._failure(url, invalid_response=True)


def capture_config(settings: Settings) -> CaptureConfig:
    """Build the pickle-safe browser config from application settings."""
    return CaptureConfig(
        headless=settings.browser_headless,
        page_load_timeout=settings.browser_page_load_timeout,
        navigation_retries=settings.navigation_retries,
        retry_delay=settings.navigation_retry_delay,
        screenshot_on_success=settings.screenshot_on_success,
    )


def build_capture_gateway(settings: Settings) -> CaptureGateway:
    """Select isolated HTTP capture when configured, otherwise local execution."""
    if settings.capture_service_url is not None:
        return HttpCaptureGateway(
            str(settings.capture_service_url),
            request_timeout=settings.capture_service_request_timeout,
        )
    return LocalCaptureGateway(
        capture_config(settings),
        deadline_seconds=settings.browser_capture_timeout,
        engine_track=settings.capture_engine_track,
    )
