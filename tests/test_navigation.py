from unittest.mock import MagicMock, patch

from selenium.common.exceptions import WebDriverException

from src.services.navigation import Navigator


def test_navigator_returns_on_first_success_without_sleeping() -> None:
    sleeper = MagicMock()
    navigator = Navigator(MagicMock(), "https://example.com", sleeper=sleeper)
    navigator.attempt_navigation = MagicMock(return_value=True)
    navigator.check_js_loaded = MagicMock(return_value=True)

    assert navigator.navigate() is True
    sleeper.assert_not_called()


def test_navigator_retries_and_does_not_sleep_after_last_attempt() -> None:
    sleeper = MagicMock()
    navigator = Navigator(
        MagicMock(), "https://example.com", max_retries=3, retry_delay=0.25, sleeper=sleeper
    )
    navigator.attempt_navigation = MagicMock(side_effect=[False, True, False])
    navigator.check_js_loaded = MagicMock(side_effect=[False])

    assert navigator.navigate() is False
    assert sleeper.call_count == 2
    sleeper.assert_called_with(0.25)


def test_attempt_navigation_waits_for_complete_document() -> None:
    driver = MagicMock()
    navigator = Navigator(driver, "https://example.com", page_load_timeout=7)

    with patch("src.services.navigation.WebDriverWait") as wait:
        assert navigator.attempt_navigation() is True

    driver.get.assert_called_once_with("https://example.com")
    wait.assert_called_once_with(driver, 7)
    predicate = wait.return_value.until.call_args.args[0]
    driver.execute_script.return_value = "complete"
    assert predicate(driver) is True


def test_navigation_failures_are_reported_as_false() -> None:
    driver = MagicMock()
    driver.get.side_effect = WebDriverException("unavailable")
    navigator = Navigator(driver, "https://example.com")

    assert navigator.attempt_navigation() is False

    driver.find_elements.side_effect = WebDriverException("gone")
    assert navigator.check_js_loaded() is False


def test_check_js_loaded_detects_javascript_placeholder() -> None:
    driver = MagicMock()
    navigator = Navigator(driver, "https://example.com")
    driver.find_elements.side_effect = [[], [MagicMock()]]

    assert navigator.check_js_loaded() is True
    assert navigator.check_js_loaded() is False


def test_navigator_stops_retries_when_request_guard_blocks_a_redirect() -> None:
    sleeper = MagicMock()
    blocked_url = MagicMock(return_value="http://127.0.0.1/admin")
    navigator = Navigator(
        MagicMock(),
        "https://example.com/redirect",
        max_retries=3,
        sleeper=sleeper,
        abort_reason=blocked_url,
    )
    navigator.attempt_navigation = MagicMock(return_value=False)

    assert navigator.navigate() is False
    navigator.attempt_navigation.assert_called_once_with()
    sleeper.assert_not_called()
