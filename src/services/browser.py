from collections.abc import Callable
from contextlib import suppress
from typing import Any, Protocol, cast

from selenium import webdriver
from selenium.webdriver.remote.webdriver import WebDriver

from src.services.network_policy import UnresolvableDestination, UnsafeDestination
from src.services.user_agent import UserAgentProvider

type DriverFactory = Callable[..., WebDriver]
type RequestValidator = Callable[[str], object]
type UserAgentFactory = Callable[[], str]

MAX_RECORDED_UNRESOLVED = 20


class DevToolsConnection(Protocol):
    """Typed subset of Selenium's otherwise untyped DevTools connection."""

    def execute(self, command: Any) -> Any: ...

    def add_callback(self, event: Any, callback: Callable[[Any], None]) -> None: ...

    def close(self) -> None: ...


# Sent as --lang / Accept-Language. Headless Chrome sends none by default, and
# no real browser omits it; a plausible default is less anomalous than silence.
DEFAULT_ACCEPT_LANGUAGE = "en-US,en;q=0.9"


class Browser:
    """Own a lazily created Selenium driver for one capture operation."""

    def __init__(
        self,
        *,
        headless: bool = True,
        page_load_timeout: int = 20,
        driver_factory: DriverFactory | None = None,
        request_validator: RequestValidator | None = None,
        user_agent_factory: UserAgentFactory | None = None,
        conditional_url: str | None = None,
        conditional_headers: tuple[tuple[str, str], ...] = (),
        accept_language: str = DEFAULT_ACCEPT_LANGUAGE,
    ) -> None:
        self.accept_language = accept_language
        self.headless = headless
        self.page_load_timeout = page_load_timeout
        self.driver: WebDriver | None = None
        self._driver_factory = driver_factory or webdriver.Chrome
        self._request_validator = request_validator
        self._user_agent_factory = user_agent_factory or UserAgentProvider().build
        self._conditional_url = conditional_url
        self._conditional_headers = conditional_headers
        self._devtools_connection: DevToolsConnection | None = None
        self._guard_active = False
        self.blocked_url: str | None = None
        self.blocked_reason: str | None = None
        self._unresolved: list[str] = []
        self.http_status: int | None = None
        self.etag: str | None = None
        self.last_modified: str | None = None

    @property
    def unresolved_urls(self) -> tuple[str, ...]:
        """Sub-resource URLs that failed DNS resolution during this capture."""
        return tuple(self._unresolved)

    def setup(self) -> WebDriver:
        options = webdriver.ChromeOptions()
        options.page_load_strategy = "eager"
        if self.headless:
            options.add_argument("--headless=new")
        options.add_argument("--window-size=1920,1080")
        options.add_argument(f"--user-agent={self._user_agent_factory()}")

        # Chrome under automation announces itself in ways a real browser never
        # does. These are signals we emit about ourselves, not defences on the
        # far side: `--enable-automation` (on by default under WebDriver) sets
        # navigator.webdriver=true and raises the "controlled by automated test
        # software" infobar, and AutomationControlled is a second independent
        # tell. Suppressing them makes the browser describe what it really is —
        # a genuine Chrome on Linux, matching the user-agent we send.
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option("useAutomationExtension", False)
        # Headless Chrome otherwise sends no Accept-Language at all, and an
        # absent header is itself the anomaly.
        options.add_argument(f"--lang={self.accept_language}")

        driver = self._driver_factory(options=options)
        driver.set_page_load_timeout(self.page_load_timeout)
        self.driver = driver
        if self._request_validator is not None:
            try:
                self._enable_request_guard(driver)
            except Exception:
                with suppress(Exception):
                    self.close()
                raise
        return driver

    def _enable_request_guard(self, driver: WebDriver) -> None:
        """Pause every HTTP(S) request and continue it only after policy validation."""
        devtools, raw_connection = driver.start_devtools()
        connection = cast(DevToolsConnection, raw_connection)
        self._devtools_connection = connection
        patterns = [
            devtools.fetch.RequestPattern(
                url_pattern="http://*", request_stage=devtools.fetch.RequestStage.REQUEST
            ),
            devtools.fetch.RequestPattern(
                url_pattern="https://*", request_stage=devtools.fetch.RequestStage.REQUEST
            ),
            devtools.fetch.RequestPattern(
                url_pattern="http://*", request_stage=devtools.fetch.RequestStage.RESPONSE
            ),
            devtools.fetch.RequestPattern(
                url_pattern="https://*", request_stage=devtools.fetch.RequestStage.RESPONSE
            ),
        ]
        connection.execute(devtools.fetch.enable(patterns=patterns))
        self._guard_active = True

        def resolve(command: Any) -> None:
            """Answer a paused request, tolerating a connection torn down mid-flight.

            Chrome keeps delivering queued RequestPaused events while the websocket
            is closing, and Selenium's connection raises once its socket is gone.
            A request we can no longer answer is already dead with its browser.
            """
            with suppress(Exception):
                connection.execute(command)

        def validate_request(event: Any) -> None:
            # A disarmed guard, or one belonging to a superseded driver, must not
            # answer requests or mutate capture state that has already been reported.
            if not self._guard_active or self._devtools_connection is not connection:
                return
            request_url = str(event.request.url)
            response_status = getattr(event, "response_status_code", None)
            if isinstance(response_status, int):
                if request_url == self._conditional_url:
                    self.http_status = response_status
                    response_headers = {
                        str(header.name).lower(): str(header.value)
                        for header in (getattr(event, "response_headers", None) or ())
                    }
                    self.etag = response_headers.get("etag")
                    self.last_modified = response_headers.get("last-modified")
                resolve(devtools.fetch.continue_response(event.request_id))
                return
            try:
                assert self._request_validator is not None
                self._request_validator(request_url)
            except UnresolvableDestination as exc:
                # A sub-resource whose host does not resolve cannot reach a
                # private network, so it fails alone instead of condemning
                # the capture (dead trackers and ad hosts are routine).
                if (
                    exc.url not in self._unresolved
                    and len(self._unresolved) < MAX_RECORDED_UNRESOLVED
                ):
                    self._unresolved.append(exc.url)
                resolve(
                    devtools.fetch.fail_request(
                        event.request_id,
                        devtools.network.ErrorReason.NAME_NOT_RESOLVED,
                    )
                )
            except UnsafeDestination as exc:
                if self.blocked_url is None:
                    self.blocked_url = exc.url
                    self.blocked_reason = exc.reason
                resolve(
                    devtools.fetch.fail_request(
                        event.request_id,
                        devtools.network.ErrorReason.BLOCKED_BY_CLIENT,
                    )
                )
            else:
                if request_url == self._conditional_url and self._conditional_headers:
                    current_headers = dict(getattr(event.request, "headers", {}) or {})
                    current_headers.update(dict(self._conditional_headers))
                    request_headers = [
                        devtools.fetch.HeaderEntry(name=name, value=value)
                        for name, value in current_headers.items()
                    ]
                    resolve(
                        devtools.fetch.continue_request(
                            event.request_id,
                            headers=request_headers,
                        )
                    )
                else:
                    resolve(devtools.fetch.continue_request(event.request_id))

        connection.add_callback(devtools.fetch.RequestPaused, validate_request)

    def get_driver(self) -> WebDriver:
        """Return the existing driver or create it on first use."""
        return self.driver or self.setup()

    def close(self) -> None:
        """Release the driver if it was created."""
        # Disarm before tearing anything down: the callback thread is still draining
        # queued RequestPaused events and must stop answering them first.
        self._guard_active = False
        close_error: Exception | None = None
        if self._devtools_connection is not None:
            try:
                self._devtools_connection.close()
            except Exception as exc:
                close_error = exc
            finally:
                self._devtools_connection = None
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                if close_error is None:
                    raise
            finally:
                self.driver = None
        if close_error is not None:
            raise close_error

    def __enter__(self) -> WebDriver:
        return self.get_driver()

    def __exit__(self, *_error: object) -> None:
        self.close()
