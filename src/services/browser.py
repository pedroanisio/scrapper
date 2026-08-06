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
    ) -> None:
        self.headless = headless
        self.page_load_timeout = page_load_timeout
        self.driver: WebDriver | None = None
        self._driver_factory = driver_factory or webdriver.Chrome
        self._request_validator = request_validator
        self._user_agent_factory = user_agent_factory or UserAgentProvider().build
        self._devtools_connection: DevToolsConnection | None = None
        self._guard_active = False
        self.blocked_url: str | None = None
        self.blocked_reason: str | None = None
        self._unresolved: list[str] = []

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
            devtools.fetch.RequestPattern(url_pattern="http://*"),
            devtools.fetch.RequestPattern(url_pattern="https://*"),
        ]
        connection.execute(devtools.fetch.enable(patterns=patterns))

        def validate_request(event: Any) -> None:
            request_url = str(event.request.url)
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
                connection.execute(
                    devtools.fetch.fail_request(
                        event.request_id,
                        devtools.network.ErrorReason.NAME_NOT_RESOLVED,
                    )
                )
            except UnsafeDestination as exc:
                if self.blocked_url is None:
                    self.blocked_url = exc.url
                    self.blocked_reason = exc.reason
                connection.execute(
                    devtools.fetch.fail_request(
                        event.request_id,
                        devtools.network.ErrorReason.BLOCKED_BY_CLIENT,
                    )
                )
            else:
                connection.execute(devtools.fetch.continue_request(event.request_id))

        connection.add_callback(devtools.fetch.RequestPaused, validate_request)

    def get_driver(self) -> WebDriver:
        """Return the existing driver or create it on first use."""
        return self.driver or self.setup()

    def close(self) -> None:
        """Release the driver if it was created."""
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
