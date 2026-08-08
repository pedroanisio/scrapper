"""Single-session visible-browser manager behind noVNC/websockify."""

from __future__ import annotations

import logging
import os
import secrets
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from src.services.browser import Browser
from src.services.capture import (
    CaptureObservation,
    CaptureOutcome,
    classify_rendered_page,
    grab_screenshot,
)
from src.services.network_policy import PublicNetworkPolicy

logger = logging.getLogger(__name__)


class SessionCapacityExceeded(RuntimeError):
    """Raised when the single visible display already has an operator session."""


class SessionNotFound(LookupError):
    """Raised when an interaction-service session does not exist."""


class SessionExpired(RuntimeError):
    """Raised after an expired visible browser has been torn down."""


class Driver(Protocol):  # pragma: no cover - structural runtime boundary
    current_url: str
    title: str
    page_source: str

    def get(self, url: str) -> None: ...


class BrowserHandle(Protocol):  # pragma: no cover - structural runtime boundary
    unresolved_urls: tuple[str, ...]

    def get_driver(self) -> Driver: ...

    def close(self) -> None: ...


type BrowserFactory = Callable[..., BrowserHandle]


class ExpiryTimer(Protocol):  # pragma: no cover - structural runtime boundary
    daemon: bool

    def start(self) -> None: ...

    def cancel(self) -> None: ...


type TimerFactory = Callable[[float, Callable[[], None]], ExpiryTimer]


def _new_expiry_timer(seconds: float, callback: Callable[[], None]) -> ExpiryTimer:
    timer = threading.Timer(seconds, callback)
    timer.daemon = True
    return timer


class TokenStore(Protocol):  # pragma: no cover - structural runtime boundary
    """Grant and revoke websockify routing tokens."""

    def grant(self, token: str) -> None: ...

    def revoke(self, token: str) -> None: ...


class WebsockifyTokenStore:
    """Atomically maintain the one-token websockify ``TokenFile`` map."""

    def __init__(self, path: str | Path, *, vnc_target: str) -> None:
        self.path = Path(path)
        self.vnc_target = vnc_target

    def _replace(self, content: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(f"{self.path.suffix}.tmp")
        temporary.write_text(content, encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(self.path)

    def grant(self, token: str) -> None:
        """Route one unguessable viewer token to the local VNC server."""
        self._replace(f"{token}: {self.vnc_target}\n")

    def revoke(self, token: str) -> None:
        """Remove the current route without retaining the supplied secret."""
        _ = token
        self._replace("")


@dataclass(frozen=True)
class VisibleSession:
    """Wire-safe visible-session metadata returned to the API container."""

    id: str
    requested_url: str
    viewer_url: str
    created_at: datetime
    expires_at: datetime


@dataclass
class _ManagedSession:
    visible: VisibleSession
    viewer_token: str
    browser: BrowserHandle
    expiry_timer: ExpiryTimer | None = None


class NoVNCSessionManager:
    """Own at most one headed browser attached to the container's X display."""

    def __init__(
        self,
        *,
        public_url: str,
        token_store: TokenStore,
        browser_factory: BrowserFactory | None = None,
        policy: PublicNetworkPolicy | None = None,
        page_load_timeout: int = 20,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        token_factory: Callable[[], str] = lambda: secrets.token_urlsafe(32),
        timer_factory: TimerFactory = _new_expiry_timer,
    ) -> None:
        self.public_url = public_url
        self.token_store = token_store
        self.browser_factory = browser_factory or cast(BrowserFactory, Browser)
        self.policy = policy or PublicNetworkPolicy()
        self.page_load_timeout = page_load_timeout
        self.now = now
        self.token_factory = token_factory
        self.timer_factory = timer_factory
        self._active: _ManagedSession | None = None
        self._lock = threading.Lock()

    def _viewer_url(self, token: str) -> str:
        parsed = urlsplit(self.public_url)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query.update(
            {
                "autoconnect": "true",
                "resize": "scale",
                "path": f"websockify?token={token}",
            }
        )
        return urlunsplit(parsed._replace(query=urlencode(query)))

    def _close_locked(self) -> bool:
        active = self._active
        if active is None:
            return False
        self._active = None
        if active.expiry_timer is not None:
            active.expiry_timer.cancel()
        with suppress(Exception):
            self.token_store.revoke(active.viewer_token)
        with suppress(Exception):
            active.browser.close()
        return True

    def start(self, session_id: str, url: str, *, ttl_seconds: int) -> VisibleSession:
        """Start one headed browser and grant a session-scoped noVNC token."""
        if ttl_seconds <= 0:
            raise ValueError("Interaction TTL must be positive")
        with self._lock:
            current_time = self.now()
            if self._active is not None and current_time >= self._active.visible.expires_at:
                self._close_locked()
            if self._active is not None:
                raise SessionCapacityExceeded("A visible browser session is already active")

            self.policy.validate(url)
            viewer_token = self.token_factory()
            browser = self.browser_factory(
                headless=False,
                page_load_timeout=self.page_load_timeout,
                request_validator=self.policy.validate,
            )
            try:
                browser.get_driver().get(url)
                self.token_store.grant(viewer_token)
            except Exception:
                with suppress(Exception):
                    self.token_store.revoke(viewer_token)
                with suppress(Exception):
                    browser.close()
                raise
            visible = VisibleSession(
                id=session_id,
                requested_url=url,
                viewer_url=self._viewer_url(viewer_token),
                created_at=current_time,
                expires_at=current_time + timedelta(seconds=ttl_seconds),
            )
            self._active = _ManagedSession(
                visible=visible, viewer_token=viewer_token, browser=browser
            )
            timer = self.timer_factory(float(ttl_seconds), lambda: self._expire_session(session_id))
            timer.daemon = True
            self._active.expiry_timer = timer
            timer.start()
            return visible

    def _expire_session(self, session_id: str) -> None:
        """Revoke viewer access at TTL even when no API request follows."""
        with self._lock:
            if self._active is not None and self._active.visible.id == session_id:
                self._close_locked()

    def snapshot(self, session_id: str) -> CaptureObservation:
        """Capture the page the operator is looking at, body included.

        This is the one capture path with a human watching the render, so it
        does not re-adjudicate whether a challenge is present. Cloudflare leaves
        its challenge script in the DOM after clearing, and classifying on those
        residual markers reported a block that was no longer on screen — which
        made import impossible on exactly the sites this flow exists for.

        The body is therefore always retained. ``classify_rendered_page`` still
        runs, but only to record what it saw for the audit trail; the operator's
        decision to import is what settles the outcome.
        """
        with self._lock:
            active = self._active
            if active is None or active.visible.id != session_id:
                raise SessionNotFound(f"Visible session {session_id} does not exist")
            current_time = self.now()
            if current_time >= active.visible.expires_at:
                self._close_locked()
                raise SessionExpired(f"Visible session {session_id} expired")
            driver = active.browser.get_driver()
            final_url = str(driver.current_url or active.visible.requested_url)
            self.policy.validate(final_url)
            content = str(driver.page_source or "")
            observation = classify_rendered_page(
                requested_url=active.visible.requested_url,
                final_url=final_url,
                title=str(driver.title or ""),
                content=content,
                elapsed_seconds=max(
                    0.0, (current_time - active.visible.created_at).total_seconds()
                ),
                # The interactive path is where an operator is actively looking at
                # a block, so it is where evidence is most worth keeping.
                screenshot=grab_screenshot(driver),
            )
            if observation.outcome is CaptureOutcome.CHALLENGE_DETECTED:
                # Keep the classification visible in error_code for the audit
                # trail, but restore the body the classifier dropped and let the
                # operator's import proceed.
                logger.info(
                    "Visible session %s still carries challenge markers; importing "
                    "the operator-reviewed page anyway",
                    session_id,
                )
                observation = replace(observation, outcome=CaptureOutcome.CAPTURED, content=content)
            if active.browser.unresolved_urls:
                return CaptureObservation(
                    **{
                        **observation.__dict__,
                        "unresolved_resources": active.browser.unresolved_urls,
                    }
                )
            return observation

    def close(self, session_id: str) -> bool:
        """Revoke viewer access and tear down the browser; safe to repeat."""
        with self._lock:
            if self._active is None or self._active.visible.id != session_id:
                return False
            return self._close_locked()
