from unittest.mock import MagicMock

from src.services.browser import Browser


def test_browser_builds_driver_lazily_with_modern_headless_options() -> None:
    driver = MagicMock()
    driver_factory = MagicMock(return_value=driver)
    browser = Browser(headless=True, page_load_timeout=12, driver_factory=driver_factory)

    assert browser.driver is None
    assert browser.get_driver() is driver
    assert browser.get_driver() is driver

    driver_factory.assert_called_once()
    options = driver_factory.call_args.kwargs["options"]
    assert "--headless=new" in options.arguments
    assert "--disable-dev-shm-usage" in options.arguments
    assert options.page_load_strategy == "eager"
    driver.set_page_load_timeout.assert_called_once_with(12)


def test_browser_context_manager_always_closes_driver() -> None:
    driver = MagicMock()
    browser = Browser(driver_factory=MagicMock(return_value=driver))

    with browser as active_driver:
        assert active_driver is driver

    driver.quit.assert_called_once_with()
    assert browser.driver is None


def test_browser_close_is_safe_before_setup() -> None:
    Browser().close()
