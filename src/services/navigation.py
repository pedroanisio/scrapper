# src/services/navigation.py
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.by import By
import traceback
import time

class Navigator:
    """
    Navigator class to handle web navigation with retry functionality.

    Attributes:
        driver (WebDriver): Selenium WebDriver instance.
        url (str): URL to navigate to.
        max_retries (int): Maximum number of retries.
        retry_delay (int): Delay between retries in seconds.
        js_check_xpath (str): XPath to check if JavaScript is not loaded properly.
    """

    def __init__(self, driver, url, max_retries=3, retry_delay=5, js_check_xpath="//*[contains(text(), 'You need to enable JavaScript to run this app.')]"):
        """
        Initialize the Navigator with driver, url, and retry parameters.

        Args:
            driver (WebDriver): Selenium WebDriver instance.
            url (str): URL to navigate to.
            max_retries (int): Maximum number of retries.
            retry_delay (int): Delay between retries in seconds.
            js_check_xpath (str): XPath to check if JavaScript is not loaded properly.
        """
        self.driver = driver
        self.url = str(url)  # Ensure the URL is a string
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.js_check_xpath = js_check_xpath

    def navigate(self):
        """
        Attempt to navigate to the URL with retries.

        Returns:
            bool: True if navigation is successful, False otherwise.
        """
        for attempt in range(self.max_retries):
            if self.attempt_navigation():
                if self.check_js_loaded():
                    return True
                print(f"JavaScript not loaded, retrying... ({attempt + 1}/{self.max_retries})")
            else:
                print(f"Navigation failed, retrying... ({attempt + 1}/{self.max_retries})")
            time.sleep(self.retry_delay)
        return False

    def attempt_navigation(self):
        """
        Perform a single navigation attempt.

        Returns:
            bool: True if navigation is successful, False otherwise.
        """
        try:
            self.driver.get(self.url)
            WebDriverWait(self.driver, 20).until(
                lambda d: d.execute_script('return document.readyState') == 'complete'
            )
            return True
        except Exception as e:
            print(f"An error occurred while navigating: {e}")
            traceback.print_exc()
            return False

    def check_js_loaded(self):
        """
        Check if JavaScript has loaded properly by looking for specific elements.

        Returns:
            bool: True if JavaScript is loaded properly, False otherwise.
        """
        try:
            elements = self.driver.find_elements(By.XPATH, self.js_check_xpath)
            return not elements
        except Exception as e:
            print(f"An error occurred while checking JavaScript loading: {e}")
            traceback.print_exc()
            return False
