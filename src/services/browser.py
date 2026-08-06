from collections.abc import Callable

from selenium import webdriver
from selenium.webdriver.remote.webdriver import WebDriver

type DriverFactory = Callable[..., WebDriver]


class Browser:
    """Own a lazily created Selenium driver for one capture operation."""

    def __init__(
        self,
        *,
        headless: bool = True,
        page_load_timeout: int = 20,
        driver_factory: DriverFactory | None = None,
    ) -> None:
        self.headless = headless
        self.page_load_timeout = page_load_timeout
        self.driver: WebDriver | None = None
        self._driver_factory = driver_factory or webdriver.Chrome

    def setup(self) -> WebDriver:
        options = webdriver.ChromeOptions()
        options.page_load_strategy = "eager"
        if self.headless:
            options.add_argument("--headless=new")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--no-sandbox")
        options.add_argument("--window-size=1920,1080")

        driver = self._driver_factory(options=options)
        driver.set_page_load_timeout(self.page_load_timeout)
        self.driver = driver
        return driver

    def get_driver(self) -> WebDriver:
        """Return the existing driver or create it on first use."""
        return self.driver or self.setup()

    def close(self) -> None:
        """Release the driver if it was created."""
        if self.driver is not None:
            self.driver.quit()
            self.driver = None

    def __enter__(self) -> WebDriver:
        return self.get_driver()

    def __exit__(self, *_error: object) -> None:
        self.close()
