# src/services/content_extractor.py
from selenium.webdriver.common.by import By
import traceback

class ContentExtractor:
    """
    ContentExtractor class to handle content extraction from web pages.

    Attributes:
        driver (WebDriver): Selenium WebDriver instance.
    """

    def __init__(self, driver):
        """
        Initialize the ContentExtractor with the WebDriver.

        Args:
            driver (WebDriver): Selenium WebDriver instance.
        """
        self.driver = driver

    def get_content(self):
        """
        Retrieve the entire page source.

        Returns:
            str: The page source as a string.
        """
        return self._get_attribute_content(lambda: self.driver.page_source)

    def get_element_content(self, by, value):
        """
        Retrieve content of a specific element.

        Args:
            by (By): The type of the selector (e.g., By.ID, By.XPATH).
            value (str): The value of the selector.

        Returns:
            str: The content of the element as a string, or None if an error occurs.
        """
        return self._get_attribute_content(lambda: self.driver.find_element(by, value).get_attribute('outerHTML'))

    def get_elements_content(self, by, value):
        """
        Retrieve content of multiple elements matching the selector.

        Args:
            by (By): The type of the selector (e.g., By.CLASS_NAME, By.CSS_SELECTOR).
            value (str): The value of the selector.

        Returns:
            list[str]: A list of strings representing the content of each element, or an empty list if an error occurs.
        """
        return self._get_attribute_content(lambda: [element.get_attribute('outerHTML') for element in self.driver.find_elements(by, value)])

    def _get_attribute_content(self, content_getter):
        """
        Helper method to get content and handle exceptions.

        Args:
            content_getter (Callable): A callable that retrieves content.

        Returns:
            str or list[str]: The content retrieved, or None if an error occurs.
        """
        try:
            return content_getter()
        except Exception as e:
            print(f"An error occurred while getting content: {e}")
            traceback.print_exc()
            return None if content_getter.__name__ == 'get_content' else []
