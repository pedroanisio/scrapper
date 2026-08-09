"""Playwright capture engine: same policy and classification invariants as Selenium."""

from typing import Any
from unittest.mock import MagicMock

from src.services.capture import CaptureConfig, CaptureOutcome
from src.services.network_policy import PublicNetworkPolicy
from src.services.playwright_capture import capture_page_playwright


def _public_policy() -> PublicNetworkPolicy:
    return PublicNetworkPolicy(
        resolver=lambda *_args, **_kwargs: [(2, 1, 6, "", ("93.184.216.34", 0))]
    )


class FakeRoute:
    """Records the terminal decision Playwright's router made for one request."""

    def __init__(self, url: str) -> None:
        self.request = MagicMock(url=url)
        self.aborted: str | None = None
        self.continued = False
        self.continue_headers: dict[str, str] | None = None

    def abort(self, reason: str = "failed") -> None:
        self.aborted = reason

    def continue_(self, *, headers: dict[str, str] | None = None) -> None:
        self.continued = True
        self.continue_headers = headers


class FakePage:
    def __init__(
        self,
        *,
        url: str = "https://example.com/",
        title: str = "Example",
        content: str = "<main>Rendered article</main>",
        goto_error: Exception | None = None,
        fail_times: int | None = None,
        status: int = 200,
        response_headers: dict[str, str] | None = None,
    ) -> None:
        self._url = url
        self._title = title
        self._content = content
        self._goto_error = goto_error
        # ``None`` fails every attempt; an integer fails only the first N, which
        # models the common production case of a navigation that recovers on a
        # later retry.
        self._fail_times = fail_times
        self._status = status
        self._response_headers = response_headers or {}
        self.content_calls = 0
        self.routes: list[tuple[str, Any]] = []
        self.goto_calls: list[str] = []
        self.default_timeout: float | None = None

    @property
    def url(self) -> str:
        return self._url

    def set_default_timeout(self, timeout: float) -> None:
        self.default_timeout = timeout

    def route(self, pattern: str, handler: Any) -> None:
        self.routes.append((pattern, handler))

    def goto(self, url: str, **_kwargs: object) -> Any:
        self.goto_calls.append(url)
        if self._goto_error is not None and (
            self._fail_times is None or len(self.goto_calls) <= self._fail_times
        ):
            raise self._goto_error
        return MagicMock(status=self._status, headers=self._response_headers)

    def title(self) -> str:
        return self._title

    def content(self) -> str:
        self.content_calls += 1
        return self._content

    def wait_for_load_state(self, state: str = "load", **_kwargs: object) -> None:
        return None


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self._page = page
        self.closed = False
        self.init_scripts: list[str] = []

    def new_page(self) -> FakePage:
        return self._page

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(self, context: FakeContext) -> None:
        self._context = context
        self.closed = False
        self.context_kwargs: dict[str, Any] = {}

    def new_context(self, **kwargs: Any) -> FakeContext:
        self.context_kwargs = kwargs
        return self._context

    def close(self) -> None:
        self.closed = True


class FakePlaywright:
    """Stands in for a *started* sync Playwright driver.

    ``sync_playwright().start()`` returns an object released via ``stop()`` — it
    is deliberately NOT a context manager, matching the real API.
    """

    def __init__(self, browser: FakeBrowser) -> None:
        self.chromium = MagicMock()
        self.chromium.launch.return_value = browser
        self._browser = browser
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


def _driver(page: FakePage) -> tuple[FakePlaywright, FakeBrowser, FakeContext]:
    context = FakeContext(page)
    browser = FakeBrowser(context)
    return FakePlaywright(browser), browser, context


def test_playwright_capture_returns_classified_content_with_engine_provenance() -> None:
    page = FakePage()
    playwright, browser, context = _driver(page)

    observation = capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.content == "<main>Rendered article</main>"
    assert observation.title == "Example"
    assert browser.closed and context.closed


def test_playwright_conditional_main_document_preserves_status_and_validators() -> None:
    page = FakePage(response_headers={"etag": 'W/"edition-7"'})
    playwright, _browser, _context = _driver(page)
    observation = capture_page_playwright(
        "https://example.com/",
        CaptureConfig(
            navigation_retries=1,
            conditional_headers=(("If-None-Match", '"edition-7"'),),
        ),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
    )

    _pattern, handler = page.routes[0]
    main = FakeRoute("https://example.com/")
    handler(main)
    asset = FakeRoute("https://example.com/app.js")
    handler(asset)

    assert main.continue_headers == {"If-None-Match": '"edition-7"'}
    assert asset.continue_headers is None
    assert observation.http_status == 200
    assert observation.etag == 'W/"edition-7"'


def test_playwright_not_modified_does_not_read_page_content() -> None:
    page = FakePage(status=304, response_headers={"etag": '"edition-7"'})
    playwright, _browser, _context = _driver(page)

    observation = capture_page_playwright(
        "https://example.com/",
        CaptureConfig(navigation_retries=1),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.NOT_MODIFIED
    assert observation.http_status == 304
    assert observation.etag == '"edition-7"'
    assert page.content_calls == 0


def test_playwright_capture_stops_the_driver_and_closes_the_browser() -> None:
    """A started Playwright driver leaks a node subprocess unless stop() is called."""
    page = FakePage()
    playwright, browser, context = _driver(page)

    capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
    )

    assert playwright.stopped, "the Playwright driver must be stopped"
    assert browser.closed and context.closed


def test_playwright_capture_releases_the_driver_even_when_navigation_explodes() -> None:
    page = FakePage(goto_error=RuntimeError("net::ERR_FAILED"))
    playwright, browser, _context = _driver(page)

    capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
        sleeper=lambda _seconds: None,
    )

    assert playwright.stopped
    assert browser.closed


def test_playwright_capture_rejects_unsafe_url_before_launching_a_browser() -> None:
    factory = MagicMock()
    private_policy = PublicNetworkPolicy(
        resolver=lambda *_args, **_kwargs: [(2, 1, 6, "", ("127.0.0.1", 0))]
    )

    observation = capture_page_playwright(
        "http://localhost/internal",
        CaptureConfig(),
        playwright_factory=factory,
        policy=private_policy,
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.error_code == "unsafe_destination"
    factory.assert_not_called()


def test_playwright_route_handler_aborts_requests_to_private_addresses() -> None:
    page = FakePage()
    playwright, _browser, _context = _driver(page)

    def resolver(host: str, *_args: object, **_kwargs: object) -> list[tuple]:
        address = "169.254.169.254" if host == "169.254.169.254" else "93.184.216.34"
        return [(2, 1, 6, "", (address, 0))]

    policy = PublicNetworkPolicy(resolver=resolver)

    capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=policy,
    )

    assert page.routes, "the engine must install a request router for policy enforcement"
    _pattern, handler = page.routes[0]
    blocked = FakeRoute("http://169.254.169.254/latest/meta-data")
    handler(blocked)

    assert blocked.aborted is not None
    assert not blocked.continued


def test_playwright_route_handler_continues_permitted_public_requests() -> None:
    page = FakePage()
    playwright, _browser, _context = _driver(page)

    capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
    )

    _pattern, handler = page.routes[0]
    allowed = FakeRoute("https://example.com/asset.js")
    handler(allowed)

    assert allowed.continued
    assert allowed.aborted is None


def test_playwright_capture_reports_blocked_redirect_when_router_tripped() -> None:
    page = FakePage(url="http://169.254.169.254/latest/meta-data")
    playwright, _browser, _context = _driver(page)
    calls = 0

    def resolver(*_args: object, **_kwargs: object) -> list[tuple]:
        nonlocal calls
        calls += 1
        address = "93.184.216.34" if calls == 1 else "169.254.169.254"
        return [(2, 1, 6, "", (address, 0))]

    observation = capture_page_playwright(
        "https://example.com/redirect",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=PublicNetworkPolicy(resolver=resolver),
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.error_code == "unsafe_redirect"
    assert observation.content is None


def test_playwright_capture_aborts_when_a_subresource_trips_the_router_mid_load() -> None:
    """A blocked subresource during navigation must fail the whole capture closed."""

    class RoutingPage(FakePage):
        def goto(self, url: str, **kwargs: object) -> Any:
            # Real Playwright invokes the router while the document loads.
            _pattern, handler = self.routes[0]
            handler(FakeRoute("http://169.254.169.254/latest/meta-data"))
            return super().goto(url, **kwargs)

    page = RoutingPage()
    playwright, _browser, _context = _driver(page)

    def resolver(host: str, *_args: object, **_kwargs: object) -> list[tuple]:
        address = "169.254.169.254" if host == "169.254.169.254" else "93.184.216.34"
        return [(2, 1, 6, "", (address, 0))]

    observation = capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=2, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=PublicNetworkPolicy(resolver=resolver),
        sleeper=lambda _seconds: None,
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.error_code == "unsafe_redirect"
    assert observation.final_url == "http://169.254.169.254/latest/meta-data"
    assert observation.content is None
    assert len(page.goto_calls) == 1, "a policy block must stop the retry loop immediately"


def test_playwright_capture_stops_retrying_when_a_blocked_request_fails_navigation() -> None:
    """An aborted request usually makes goto() raise; the block must still win."""

    class BlockingPage(FakePage):
        def goto(self, url: str, **_kwargs: object) -> Any:
            self.goto_calls.append(url)
            _pattern, handler = self.routes[0]
            handler(FakeRoute("http://127.0.0.1/admin"))
            raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")

    page = BlockingPage()
    playwright, _browser, _context = _driver(page)

    def resolver(host: str, *_args: object, **_kwargs: object) -> list[tuple]:
        address = "127.0.0.1" if host == "127.0.0.1" else "93.184.216.34"
        return [(2, 1, 6, "", (address, 0))]

    observation = capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=3, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=PublicNetworkPolicy(resolver=resolver),
        sleeper=lambda _seconds: None,
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.error_code == "unsafe_redirect"
    assert len(page.goto_calls) == 1, "a policy block must not be retried"


def test_playwright_capture_detects_challenge_and_discards_the_body() -> None:
    page = FakePage(
        title="Just a moment...",
        content='<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1"></script>',
    )
    playwright, _browser, _context = _driver(page)

    observation = capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
    assert observation.content is None
    assert observation.content_sha256 is not None


def test_playwright_capture_reports_empty_rendered_document() -> None:
    page = FakePage(content="")
    playwright, _browser, _context = _driver(page)

    observation = capture_page_playwright(
        "https://example.com/empty",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.NAVIGATION_FAILED
    assert observation.error_code == "empty_rendered_page"


def test_playwright_capture_retries_navigation_then_reports_failure() -> None:
    page = FakePage(goto_error=RuntimeError("net::ERR_CONNECTION_REFUSED"))
    playwright, _browser, _context = _driver(page)

    observation = capture_page_playwright(
        "https://example.com/down",
        CaptureConfig(page_load_timeout=5, navigation_retries=3, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
        sleeper=lambda _seconds: None,
    )

    assert observation.outcome is CaptureOutcome.NAVIGATION_FAILED
    assert observation.error_code == "navigation_failed"
    assert len(page.goto_calls) == 3


def test_playwright_capture_sanitizes_unexpected_engine_failure() -> None:
    def exploding_factory() -> FakePlaywright:
        raise RuntimeError("credential=do-not-return")

    observation = capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=exploding_factory,
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.error_code == "capture_failed"
    # The secret value must not survive; the key name may remain so the
    # operator can see which credential-bearing field the driver echoed.
    assert "do-not-return" not in str(observation.message)
    assert "[redacted]" in str(observation.message)
    assert "RuntimeError" in str(observation.message)


def test_playwright_capture_runs_off_thread_when_an_event_loop_is_running() -> None:
    """Sync Playwright cannot start inside a running loop; the engine must relocate."""
    import asyncio
    import threading

    page = FakePage()
    playwright, _browser, _context = _driver(page)
    factory_threads: list[int] = []

    def factory() -> FakePlaywright:
        factory_threads.append(threading.get_ident())
        return playwright

    async def run() -> Any:
        return capture_page_playwright(
            "https://example.com/",
            CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
            playwright_factory=factory,
            policy=_public_policy(),
        )

    observation = asyncio.run(run())

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert factory_threads and factory_threads[0] != threading.get_ident()


def test_playwright_capture_stays_on_the_calling_thread_without_a_loop() -> None:
    import threading

    page = FakePage()
    playwright, _browser, _context = _driver(page)
    factory_threads: list[int] = []

    def factory() -> FakePlaywright:
        factory_threads.append(threading.get_ident())
        return playwright

    observation = capture_page_playwright(
        "https://example.com/",
        CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
        playwright_factory=factory,
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert factory_threads == [threading.get_ident()]


def test_playwright_capture_applies_headless_and_user_agent_configuration() -> None:
    page = FakePage()
    playwright, browser, _context = _driver(page)

    capture_page_playwright(
        "https://example.com/",
        CaptureConfig(headless=True, page_load_timeout=7, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
        user_agent_factory=lambda: "Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0.0.0",
    )

    assert playwright.chromium.launch.call_args.kwargs["headless"] is True
    assert browser.context_kwargs["user_agent"].startswith("Mozilla/5.0")
    assert page.default_timeout == 7000


def test_playwright_context_declares_locale_and_suppresses_automation_flags() -> None:
    """Playwright's bundled Chromium announces automation the same way Selenium
    does, and a context with no locale is a conspicuously bare fingerprint."""
    page = FakePage(content="<html></html>")
    context = FakeContext(page)
    browser = FakeBrowser(context)
    playwright = FakePlaywright(browser)

    capture_page_playwright(
        "https://example.com/",
        CaptureConfig(headless=True, page_load_timeout=7, navigation_retries=1, retry_delay=0),
        playwright_factory=lambda: playwright,
        policy=_public_policy(),
        user_agent_factory=lambda: "Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0.0.0",
    )

    launch_args = playwright.chromium.launch.call_args.kwargs.get("args") or []
    assert "--disable-blink-features=AutomationControlled" in launch_args
    assert browser.context_kwargs.get("locale")
    # An Accept-Language header must accompany the locale, or the two disagree.
    headers = browser.context_kwargs.get("extra_http_headers") or {}
    assert headers.get("Accept-Language")
