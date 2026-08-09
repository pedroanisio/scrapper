"""Playwright rendering engine for bounded capture.

This is the second track of the dual-track capture path. It enforces the same
network-policy gates as the Selenium engine and reuses
``classify_rendered_page`` so challenge detection and body-discarding cannot
diverge between engines: a fallback that classified pages differently would let
a challenge body reach persistence simply by failing over.

Playwright is an optional runtime dependency. The import is deferred into the
factory so a deployment without the browser installed skips this engine (the
orchestrator records ``engine_unavailable``) instead of failing at import time.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol, cast

from src.services.capture import (
    CaptureConfig,
    CaptureObservation,
    CaptureOutcome,
    _failure,
    classify_rendered_page,
    grab_screenshot,
)
from src.services.error_detail import describe_exception
from src.services.network_policy import PublicNetworkPolicy, UnsafeDestination
from src.services.user_agent import UserAgentProvider

logger = logging.getLogger(__name__)

#: Route pattern covering every request the page issues, so policy validation
#: sees subresources and redirects rather than only the top-level document.
_ROUTE_PATTERN = "**/*"

# Chromium under automation advertises itself: AutomationControlled is exposed
# to page scripts as navigator.webdriver. This is a signal we emit about
# ourselves, not a defence on the far side — suppressing it makes the browser
# report what it actually is, consistent with the user-agent we send.
_BROWSER_LAUNCH_ARGS: tuple[str, ...] = ("--disable-blink-features=AutomationControlled",)

# Kept consistent with the Selenium engine so both report one identity.
DEFAULT_LOCALE = "en-US"
DEFAULT_TIMEZONE = "UTC"
DEFAULT_ACCEPT_LANGUAGE = "en-US,en;q=0.9"


class PlaywrightDriver(Protocol):
    """Typed subset of a *started* sync Playwright driver.

    ``sync_playwright().start()`` returns this object, which is not a context
    manager — only the unstarted manager is. It must be released with ``stop()``.
    """

    chromium: Any

    def stop(self) -> None: ...


type PlaywrightFactory = Callable[[], PlaywrightDriver]


def _default_playwright_factory() -> PlaywrightDriver:
    """Start sync Playwright, importing it only when this engine actually runs.

    The import is local and untyped on purpose: Playwright is an optional extra,
    so neither the module nor its stubs are guaranteed to be installed in the
    public image. A missing runtime surfaces as ``engine_unavailable`` in the
    fallback orchestrator rather than an import error at startup.
    """
    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    return cast(PlaywrightDriver, sync_playwright().start())


def capture_page_playwright(
    url: str,
    config: CaptureConfig,
    *,
    playwright_factory: PlaywrightFactory = _default_playwright_factory,
    policy: PublicNetworkPolicy | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    user_agent_factory: Callable[[], str] | None = None,
) -> CaptureObservation:
    """Capture one URL with Playwright and return the same typed evidence as Selenium.

    Playwright's synchronous API refuses to start when the calling thread already
    has a running event loop, so when one is detected the whole capture is
    delegated to a worker thread that has none. Without this the engine would
    fail wherever it is invoked from inside a coroutine.
    """
    if _has_running_loop():
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(
                _capture_page_playwright_sync,
                url,
                config,
                playwright_factory=playwright_factory,
                policy=policy,
                clock=clock,
                sleeper=sleeper,
                user_agent_factory=user_agent_factory,
            ).result()
    return _capture_page_playwright_sync(
        url,
        config,
        playwright_factory=playwright_factory,
        policy=policy,
        clock=clock,
        sleeper=sleeper,
        user_agent_factory=user_agent_factory,
    )


def _has_running_loop() -> bool:
    """Report whether this thread is executing inside a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _capture_page_playwright_sync(
    url: str,
    config: CaptureConfig,
    *,
    playwright_factory: PlaywrightFactory = _default_playwright_factory,
    policy: PublicNetworkPolicy | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    user_agent_factory: Callable[[], str] | None = None,
) -> CaptureObservation:
    """Run the capture on a thread guaranteed to have no running event loop."""
    started = clock()
    network_policy = policy or PublicNetworkPolicy()
    build_user_agent = user_agent_factory or UserAgentProvider().build

    try:
        network_policy.validate(url)
    except UnsafeDestination as exc:
        return _failure(
            CaptureOutcome.BLOCKED_BY_POLICY,
            url,
            started=started,
            clock=clock,
            final_url=exc.url,
            error_code="unsafe_destination",
            message="Requested URL is not a permitted public HTTP(S) destination.",
        )

    blocked_url: str | None = None

    def route_request(route: Any) -> None:
        """Abort any request whose destination the policy refuses."""
        nonlocal blocked_url
        request_url = str(route.request.url)
        try:
            network_policy.validate(request_url)
        except UnsafeDestination as exc:
            if blocked_url is None:
                blocked_url = exc.url
            route.abort("blockedbyclient")
        else:
            if request_url == url and config.conditional_headers:
                headers = dict(getattr(route.request, "headers", {}) or {})
                headers.update(dict(config.conditional_headers))
                route.continue_(headers=headers)
            else:
                route.continue_()

    try:
        driver = playwright_factory()
        try:
            browser = driver.chromium.launch(
                headless=config.headless, args=list(_BROWSER_LAUNCH_ARGS)
            )
            try:
                context = browser.new_context(
                    user_agent=build_user_agent(),
                    viewport={"width": 1920, "height": 1080},
                    # A context with no locale renders as a bare fingerprint;
                    # the header must agree with the locale or the two disagree
                    # and the mismatch is itself a signal.
                    locale=DEFAULT_LOCALE,
                    timezone_id=DEFAULT_TIMEZONE,
                    extra_http_headers={"Accept-Language": DEFAULT_ACCEPT_LANGUAGE},
                )
                try:
                    page = context.new_page()
                    page.set_default_timeout(config.page_load_timeout * 1000)
                    page.route(_ROUTE_PATTERN, route_request)

                    navigated, response = _navigate(
                        page,
                        url,
                        config=config,
                        sleeper=sleeper,
                        blocked=lambda: blocked_url,
                    )

                    if blocked_url is not None:
                        return _failure(
                            CaptureOutcome.BLOCKED_BY_POLICY,
                            url,
                            started=started,
                            clock=clock,
                            final_url=blocked_url,
                            error_code="unsafe_redirect",
                            message="Navigation attempted a non-public destination.",
                        )
                    if not navigated:
                        return _failure(
                            CaptureOutcome.NAVIGATION_FAILED,
                            url,
                            started=started,
                            clock=clock,
                            error_code="navigation_failed",
                            message="Page navigation did not reach a rendered document.",
                        )

                    final_url = str(page.url or url)
                    try:
                        network_policy.validate(final_url)
                    except UnsafeDestination as exc:
                        return _failure(
                            CaptureOutcome.BLOCKED_BY_POLICY,
                            url,
                            started=started,
                            clock=clock,
                            final_url=exc.url,
                            error_code="unsafe_redirect",
                            message="Navigation ended at a non-public destination.",
                        )

                    http_status = getattr(response, "status", None)
                    http_status = http_status if isinstance(http_status, int) else None
                    response_headers = getattr(response, "headers", {}) if response else {}
                    response_headers = (
                        response_headers if isinstance(response_headers, dict) else {}
                    )
                    lowered_headers = {
                        str(name).lower(): str(value) for name, value in response_headers.items()
                    }
                    etag = lowered_headers.get("etag")
                    last_modified = lowered_headers.get("last-modified")
                    if http_status == 304:
                        return CaptureObservation(
                            outcome=CaptureOutcome.NOT_MODIFIED,
                            requested_url=url,
                            final_url=final_url,
                            elapsed_seconds=max(0.0, clock() - started),
                            http_status=http_status,
                            etag=etag,
                            last_modified=last_modified,
                        )

                    content = str(page.content() or "")
                    if not content:
                        return _failure(
                            CaptureOutcome.NAVIGATION_FAILED,
                            url,
                            started=started,
                            clock=clock,
                            final_url=final_url,
                            error_code="empty_rendered_page",
                            message="The rendered page was empty.",
                        )

                    return classify_rendered_page(
                        requested_url=url,
                        final_url=final_url,
                        title=str(page.title() or ""),
                        content=content,
                        elapsed_seconds=max(0.0, clock() - started),
                        http_status=http_status,
                        etag=etag,
                        last_modified=last_modified,
                        screenshot=grab_screenshot(page),
                        keep_on_success=config.screenshot_on_success,
                    )
                finally:
                    context.close()
            finally:
                browser.close()
        finally:
            driver.stop()
    except Exception as exc:
        logger.warning("Playwright capture failed for %s", url, exc_info=True)
        return _failure(
            CaptureOutcome.CAPTURE_FAILED,
            url,
            started=started,
            clock=clock,
            error_code="capture_failed",
            message=f"Capture process failed: {describe_exception(exc)}",
        )


def _navigate(
    page: Any,
    url: str,
    *,
    config: CaptureConfig,
    sleeper: Callable[[float], None],
    blocked: Callable[[], str | None],
) -> tuple[bool, Any | None]:
    """Load the page with bounded retries, stopping early on a policy block."""
    last_error: Exception | None = None
    for attempt in range(config.navigation_retries):
        try:
            response = page.goto(url, wait_until="domcontentloaded")
        except Exception as exc:
            # No stack trace per attempt: a retried navigation is an expected,
            # recoverable event, and fifteen frames of driver internals each
            # time is how the traceback that does matter gets scrolled past.
            # The type and message stay, because they are the whole diagnosis
            # for a retry.
            last_error = exc
            logger.info(
                "Playwright navigation attempt %d/%d failed for %s: %s",
                attempt + 1,
                config.navigation_retries,
                url,
                describe_exception(exc),
            )
        else:
            return blocked() is None, response
        if blocked() is not None:
            return False, None
        if attempt + 1 < config.navigation_retries:
            sleeper(config.retry_delay)
    if last_error is not None:
        # Retries are exhausted, so this navigation really did fail. This is the
        # one place the stack is worth keeping: without it, dropping the
        # per-attempt traces would leave a failed capture with no recorded cause.
        logger.warning(
            "Playwright navigation failed for %s after %d attempt(s)",
            url,
            config.navigation_retries,
            exc_info=last_error,
        )
    return False, None
