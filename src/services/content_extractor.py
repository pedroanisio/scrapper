from selenium.webdriver.remote.webdriver import WebDriver


class ContentExtractor:
    """Read rendered markup from a Selenium driver."""

    def __init__(self, driver: WebDriver) -> None:
        self.driver = driver

    def get_content(self) -> str:
        """Return the current rendered page source."""
        return self.driver.page_source

    def get_element_content(self, by: str, value: str) -> str:
        """Return an element's outer HTML, normalizing a missing attribute."""
        content = self.driver.find_element(by, value).get_attribute("outerHTML")
        return content or ""

    def get_elements_content(self, by: str, value: str) -> list[str]:
        """Return outer HTML for every matching element."""
        return [
            element.get_attribute("outerHTML") or ""
            for element in self.driver.find_elements(by, value)
        ]
