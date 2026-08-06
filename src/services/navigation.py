import logging
import time
from collections.abc import Callable

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support.ui import WebDriverWait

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
        return False

    def attempt_navigation(self) -> bool:
        """Perform one page-load attempt."""
        try:
            self.driver.get(self.url)
            WebDriverWait(self.driver, self.page_load_timeout).until(
                lambda driver: driver.execute_script("return document.readyState") == "complete"
            )
            return True
        except WebDriverException:
            logger.warning("Navigation attempt failed for %s", self.url, exc_info=True)
            return False

    def check_js_loaded(self) -> bool:
        """Reject pages that still show the common JavaScript-disabled placeholder."""
        try:
            return not self.driver.find_elements(By.XPATH, self.js_check_xpath)
        except WebDriverException:
            logger.warning("JavaScript readiness check failed for %s", self.url, exc_info=True)
            return False
