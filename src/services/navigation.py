import logging
import time
from collections.abc import Callable

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support.ui import WebDriverWait

from src.services.error_detail import describe_exception

logger = logging.getLogger(__name__)


class Navigator:
    """Navigate a Selenium driver with bounded synchronous retries."""

    def __init__(
        self,
        driver: WebDriver,
        url: str,
        *,
        max_retries: int = 3,
        retry_delay: float = 1.0,
        page_load_timeout: int = 20,
        js_check_xpath: str = (
            "//*[contains(text(), 'You need to enable JavaScript to run this app.')]"
        ),
        sleeper: Callable[[float], None] = time.sleep,
        abort_reason: Callable[[], str | None] | None = None,
    ) -> None:
        self.driver = driver
        self.url = url
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.page_load_timeout = page_load_timeout
        self.js_check_xpath = js_check_xpath
        self.sleeper = sleeper
        self.abort_reason = abort_reason or (lambda: None)
        # Retained from the most recent failed attempt so ``navigate`` can log
        # one stack trace when every retry is used up.
        self._last_error: WebDriverException | None = None

    def navigate(self) -> bool:
        """Return true when navigation and the JavaScript readiness check succeed."""
        for attempt in range(self.max_retries):
            navigated = self.attempt_navigation()
            if self.abort_reason() is not None:
                return False
            if navigated and self.check_js_loaded():
                return True
            if attempt + 1 < self.max_retries:
                self.sleeper(self.retry_delay)
        if self._last_error is not None:
            # Retries are exhausted, so this navigation really did fail. Keeping
            # the stack here is what stops the quieter per-attempt lines from
            # leaving a failed capture with no recorded cause.
            logger.warning(
                "Navigation failed for %s after %d attempt(s)",
                self.url,
                self.max_retries,
                exc_info=self._last_error,
            )
        return False

    def attempt_navigation(self) -> bool:
        """Perform one page-load attempt."""
        try:
            self.driver.get(self.url)
            WebDriverWait(self.driver, self.page_load_timeout).until(
                lambda driver: driver.execute_script("return document.readyState") == "complete"
            )
            return True
        except WebDriverException as exc:
            # Recoverable by design — ``navigate`` retries this. A stack trace
            # per attempt buries the failures that actually end a capture, so
            # only the type and message are kept here; ``navigate`` logs the
            # retained exception once if every attempt is used up.
            self._last_error = exc
            logger.info("Navigation attempt failed for %s: %s", self.url, describe_exception(exc))
            return False

    def check_js_loaded(self) -> bool:
        """Reject pages that still show the common JavaScript-disabled placeholder."""
        try:
            return not self.driver.find_elements(By.XPATH, self.js_check_xpath)
        except WebDriverException as exc:
            logger.info(
                "JavaScript readiness check failed for %s: %s", self.url, describe_exception(exc)
            )
            return False
