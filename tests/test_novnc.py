from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

from src.services.capture import CaptureOutcome
from src.services.novnc import (
    NoVNCSessionManager,
    SessionCapacityExceeded,
    SessionExpired,
    WebsockifyTokenStore,
)

NOW = datetime(2026, 8, 6, 18, 0, tzinfo=UTC)
URL = "https://example.com/challenge"


class FakeDriver:
    def __init__(self, *, content: str = "<main>Article</main>") -> None:
        self.current_url = URL
        self.title = "Article"
        self.page_source = content
        self.visited: list[str] = []

    def get(self, url: str) -> None:
        self.visited.append(url)


class FakeBrowser:
    instances: list["FakeBrowser"] = []

    def __init__(self, **options: Any) -> None:
        self.options = options
        self.driver = FakeDriver()
        self.closed = False
        self.unresolved_urls: tuple[str, ...] = ()
        self.instances.append(self)

    def get_driver(self) -> FakeDriver:
        return self.driver

    def close(self) -> None:
        self.closed = True


class FakeTokenStore:
    def __init__(self) -> None:
        self.granted: list[str] = []
        self.revoked: list[str] = []

    def grant(self, token: str) -> None:
        self.granted.append(token)

    def revoke(self, token: str) -> None:
        self.revoked.append(token)


class FakePolicy:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def validate(self, url: str) -> tuple[str, ...]:
        self.urls.append(url)
        return ("93.184.216.34",)


class FakeTimer:
    def __init__(self, seconds: float, callback: Any) -> None:
        self.seconds = seconds
        self.callback = callback
        self.started = False
        self.cancelled = False

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.cancelled = True

    def fire(self) -> None:
        self.callback()


def manager(
    *,
    token_store: FakeTokenStore | None = None,
    token: str = "viewer-token",
    timer_factory: Any = None,
) -> NoVNCSessionManager:
    FakeBrowser.instances.clear()
    return NoVNCSessionManager(
        public_url="http://127.0.0.1:6080/vnc.html",
        token_store=token_store or FakeTokenStore(),
        browser_factory=FakeBrowser,
        policy=FakePolicy(),
        page_load_timeout=20,
        now=lambda: NOW,
        token_factory=lambda: token,
        **({"timer_factory": timer_factory} if timer_factory is not None else {}),
    )


def test_novnc_session_forces_visible_browser_and_issues_scoped_viewer_token() -> None:
    tokens = FakeTokenStore()
    sessions = manager(token_store=tokens)

    session = sessions.start("session-1", URL, ttl_seconds=600)

    browser = FakeBrowser.instances[0]
    assert browser.options["headless"] is False
    assert browser.options["request_validator"] == sessions.policy.validate
    assert browser.driver.visited == [URL]
    assert session.expires_at == NOW + timedelta(minutes=10)
    assert "viewer-token" in unquote(session.viewer_url)
    assert "autoconnect=true" in session.viewer_url
    assert tokens.granted == ["viewer-token"]


def test_novnc_manager_allows_only_one_active_browser() -> None:
    sessions = manager()
    sessions.start("session-1", URL, ttl_seconds=600)

    with pytest.raises(SessionCapacityExceeded, match="already active"):
        sessions.start("session-2", URL, ttl_seconds=600)

    assert len(FakeBrowser.instances) == 1


def test_novnc_snapshot_retains_the_body_an_operator_is_looking_at() -> None:
    """Anti-bot vendors leave their challenge script in the DOM after clearing.

    Dropping the body on those residual markers made the import impossible on
    exactly the sites this flow exists for, so the visible path keeps what is on
    screen and lets the operator decide. ``error_code`` still records what the
    classifier saw.
    """
    sessions = manager()
    sessions.start("session-1", URL, ttl_seconds=600)
    browser = FakeBrowser.instances[0]
    browser.driver.title = "Just a moment"
    browser.driver.page_source = (
        '<script src="/cdn-cgi/challenge-platform/x"></script><main>Real article</main>'
    )

    observation = sessions.snapshot("session-1")

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.content is not None and "Real article" in observation.content
    assert observation.error_code == "challenge_detected"


def test_novnc_snapshot_returns_page_after_manual_clearance() -> None:
    sessions = manager()
    sessions.start("session-1", URL, ttl_seconds=600)
    browser = FakeBrowser.instances[0]
    browser.driver.current_url = "https://example.com/article"
    browser.driver.page_source = "<main>Cleared article</main>"
    browser.unresolved_urls = ("https://dead.example/asset.js",)

    observation = sessions.snapshot("session-1")

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.content == "<main>Cleared article</main>"
    assert observation.unresolved_resources == ("https://dead.example/asset.js",)
    assert sessions.policy.urls == [URL, "https://example.com/article"]


def test_novnc_expired_session_revokes_token_and_closes_browser() -> None:
    tokens = FakeTokenStore()
    sessions = manager(token_store=tokens)
    sessions.start("session-1", URL, ttl_seconds=600)
    sessions.now = lambda: NOW + timedelta(minutes=10)

    with pytest.raises(SessionExpired, match="expired"):
        sessions.snapshot("session-1")

    assert tokens.revoked == ["viewer-token"]
    assert FakeBrowser.instances[0].closed is True
    assert sessions.close("session-1") is False


def test_novnc_timer_revokes_viewer_access_without_a_followup_api_call() -> None:
    tokens = FakeTokenStore()
    timers: list[FakeTimer] = []

    def make_timer(seconds: float, callback: Any) -> FakeTimer:
        timer = FakeTimer(seconds, callback)
        timers.append(timer)
        return timer

    sessions = manager(token_store=tokens, timer_factory=make_timer)
    sessions.start("session-1", URL, ttl_seconds=600)

    assert timers[0].started is True
    assert timers[0].seconds == 600
    timers[0].fire()

    assert tokens.revoked == ["viewer-token"]
    assert FakeBrowser.instances[0].closed is True
    assert sessions.close("session-1") is False


def test_websockify_token_store_replaces_and_revokes_secret_file(tmp_path: Path) -> None:
    token_file = tmp_path / "run" / "tokens"
    tokens = WebsockifyTokenStore(token_file, vnc_target="127.0.0.1:5900")

    tokens.grant("viewer-token")

    assert token_file.read_text() == "viewer-token: 127.0.0.1:5900\n"
    assert token_file.stat().st_mode & 0o777 == 0o600
    tokens.revoke("viewer-token")
    assert token_file.read_text() == ""
