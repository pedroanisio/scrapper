from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

class Browser:
    """
    Singleton class for managing a Selenium WebDriver instance.

    Attributes:
        headless (bool): Whether the browser should run in headless mode.
        driver (WebDriver): Selenium WebDriver instance.
    """
    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(Browser, cls).__new__(cls)
        return cls._instance

    def __init__(self, headless=True):
        if not hasattr(self, 'initialized'):
            self.headless = headless
            self.driver = None
            self.initialized = True

    def setup_browser(self):
        """
        Set up the Selenium WebDriver with the specified options.
        """
        options = webdriver.ChromeOptions()
        if self.headless:
            options.add_argument('--headless')
        options.add_argument('--disable-gpu')
        options.add_argument('--window-size=1920x1080')
        options.add_argument('--no-sandbox')
        options.add_argument('--disable-dev-shm-usage')
        options.add_argument('--disable-blink-features=AutomationControlled')
        options.add_argument('--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36')

        service = Service(ChromeDriverManager().install())
        options.page_load_strategy = 'eager'
        self.driver = webdriver.Chrome(service=service, options=options)
        self.driver.execute_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")

    def get_driver(self):
        """
        Get the Selenium WebDriver instance, setting it up if necessary.

        Returns:
            WebDriver: Selenium WebDriver instance.
        """
        if not self.driver:
            self.setup_browser()
        return self.driver

    def close_browser(self):
        """
        Close the Selenium WebDriver instance.
        """
        if self.driver:
            self.driver.quit()
            self.driver = None
