"""A recoverable retry must not look like a failure in the log.

A 20-second timeout against a flaky host is routine, and both engines retry it.
Logging each attempt at ``warning`` with a full stack trace put fifteen frames
of driver internals into the operator's log for an event the system recovered
from by itself. Tracebacks that mean nothing are how the traceback that means
something gets scrolled past, so the stack is reserved for the terminal failure
that actually ends the capture.

The tests assert on level, ``exc_info``, and the presence of a diagnosable
cause rather than on exact wording, so rephrasing a message does not fail them.
"""

import logging

import pytest
from selenium.common.exceptions import WebDriverException

from src.services.capture import CaptureConfig, CaptureOutcome
from src.services.navigation import Navigator
from src.services.playwright_capture import capture_page_playwright
from tests.test_playwright_capture import FakePage, _driver, _public_policy


def _records(caplog: pytest.LogCaptureFixture, logger_name: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == logger_name]


class TestPlaywrightRetryLogging:
    """The engine that produced the reported traceback."""

    def test_a_recoverable_attempt_logs_no_stack_trace(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Fails once, then succeeds: the capture recovers on its own.
        page = FakePage(goto_error=TimeoutError("Timeout 20000ms exceeded"), fail_times=1)
        playwright, _browser, _context = _driver(page)

        with caplog.at_level(logging.DEBUG, logger="src.services.playwright_capture"):
            observation = capture_page_playwright(
                "https://example.org/",
                CaptureConfig(page_load_timeout=5, navigation_retries=3, retry_delay=0),
                playwright_factory=lambda: playwright,
                policy=_public_policy(),
                sleeper=lambda _seconds: None,
            )

        assert observation.outcome is CaptureOutcome.CAPTURED
        attempts = _records(caplog, "src.services.playwright_capture")
        assert attempts, "a recoverable retry must still leave a trace"
        assert all(record.exc_info is None for record in attempts), (
            "a recovered retry must not print a stack trace"
        )
        assert all(record.levelno <= logging.INFO for record in attempts), (
            "a recovered retry is not a warning"
        )

    def test_the_attempt_line_still_names_the_url_and_the_cause(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        page = FakePage(goto_error=TimeoutError("Timeout 20000ms exceeded"), fail_times=1)
        playwright, _browser, _context = _driver(page)

        with caplog.at_level(logging.DEBUG, logger="src.services.playwright_capture"):
            capture_page_playwright(
                "https://example.org/",
                CaptureConfig(page_load_timeout=5, navigation_retries=3, retry_delay=0),
                playwright_factory=lambda: playwright,
                policy=_public_policy(),
                sleeper=lambda _seconds: None,
            )

        # Dropping the stack must not drop diagnosability: the exception type
        # and the URL are the whole story for a retry.
        message = "\n".join(
            record.getMessage() for record in _records(caplog, "src.services.playwright_capture")
        )
        assert "https://example.org/" in message
        assert "TimeoutError" in message

    def test_exhausting_every_retry_still_logs_one_stack_trace(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        page = FakePage(goto_error=TimeoutError("Timeout 20000ms exceeded"))
        playwright, _browser, _context = _driver(page)

        with caplog.at_level(logging.DEBUG, logger="src.services.playwright_capture"):
            observation = capture_page_playwright(
                "https://example.org/",
                CaptureConfig(page_load_timeout=5, navigation_retries=3, retry_delay=0),
                playwright_factory=lambda: playwright,
                policy=_public_policy(),
                sleeper=lambda _seconds: None,
            )

        assert observation.outcome is CaptureOutcome.NAVIGATION_FAILED
        records = _records(caplog, "src.services.playwright_capture")
        traced = [record for record in records if record.exc_info is not None]
        assert len(traced) == 1, "the capture that really failed keeps exactly one stack trace"
        assert traced[0].levelno >= logging.WARNING

    def test_a_recovered_navigation_logs_no_stack_trace_at_all(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        page = FakePage(goto_error=TimeoutError("Timeout 20000ms exceeded"), fail_times=2)
        playwright, _browser, _context = _driver(page)

        with caplog.at_level(logging.DEBUG, logger="src.services.playwright_capture"):
            observation = capture_page_playwright(
                "https://example.org/",
                CaptureConfig(page_load_timeout=5, navigation_retries=3, retry_delay=0),
                playwright_factory=lambda: playwright,
                policy=_public_policy(),
                sleeper=lambda _seconds: None,
            )

        assert observation.outcome is CaptureOutcome.CAPTURED
        assert not [
            record
            for record in _records(caplog, "src.services.playwright_capture")
            if record.exc_info is not None
        ], "the last retry succeeded, so nothing failed"

    def test_a_credential_in_a_driver_error_is_redacted_before_it_reaches_the_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Driver errors echo the failing URL and can quote headers. The retry
        # line is new output, so it must honour the same redaction the stored
        # failure message already did.
        page = FakePage(
            goto_error=TimeoutError("navigating to https://user:hunter2@example.org/"),
            fail_times=1,
        )
        playwright, _browser, _context = _driver(page)

        with caplog.at_level(logging.DEBUG, logger="src.services.playwright_capture"):
            capture_page_playwright(
                "https://example.org/",
                CaptureConfig(page_load_timeout=5, navigation_retries=3, retry_delay=0),
                playwright_factory=lambda: playwright,
                policy=_public_policy(),
                sleeper=lambda _seconds: None,
            )

        message = "\n".join(
            record.getMessage() for record in _records(caplog, "src.services.playwright_capture")
        )
        assert "hunter2" not in message
        assert "[redacted]" in message

    def test_the_stack_trace_survives_for_an_unexpected_engine_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def exploding_factory() -> object:
            raise RuntimeError("driver is gone")

        with caplog.at_level(logging.DEBUG, logger="src.services.playwright_capture"):
            observation = capture_page_playwright(
                "https://example.org/",
                CaptureConfig(page_load_timeout=5, navigation_retries=1, retry_delay=0),
                playwright_factory=exploding_factory,
                policy=_public_policy(),
            )

        assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
        traced = [
            record
            for record in _records(caplog, "src.services.playwright_capture")
            if record.exc_info is not None
        ]
        assert len(traced) == 1


class TestSeleniumRetryLogging:
    """The same defect exists verbatim in the Selenium path."""

    def test_a_recoverable_attempt_logs_no_stack_trace(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        driver = MagicMock()
        driver.get.side_effect = WebDriverException("timeout")
        navigator = Navigator(driver, "https://example.org/")

        with caplog.at_level(logging.DEBUG, logger="src.services.navigation"):
            assert navigator.attempt_navigation() is False

        records = _records(caplog, "src.services.navigation")
        assert records, "a failed attempt must still leave a trace"
        assert all(record.exc_info is None for record in records)
        assert all(record.levelno <= logging.INFO for record in records)

    def test_the_attempt_line_still_names_the_url_and_the_cause(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from unittest.mock import MagicMock

        driver = MagicMock()
        driver.get.side_effect = WebDriverException("connection refused")
        navigator = Navigator(driver, "https://example.org/")

        with caplog.at_level(logging.DEBUG, logger="src.services.navigation"):
            navigator.attempt_navigation()

        message = "\n".join(
            record.getMessage() for record in _records(caplog, "src.services.navigation")
        )
        assert "https://example.org/" in message
        assert "WebDriverException" in message

    def test_the_readiness_check_also_drops_its_stack_trace(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from unittest.mock import MagicMock

        driver = MagicMock()
        driver.find_elements.side_effect = WebDriverException("gone")
        navigator = Navigator(driver, "https://example.org/")

        with caplog.at_level(logging.DEBUG, logger="src.services.navigation"):
            assert navigator.check_js_loaded() is False

        records = _records(caplog, "src.services.navigation")
        assert records
        assert all(record.exc_info is None for record in records)

    def test_exhausting_every_retry_still_logs_one_stack_trace(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from unittest.mock import MagicMock

        driver = MagicMock()
        driver.get.side_effect = WebDriverException("timeout")
        navigator = Navigator(
            driver, "https://example.org/", max_retries=3, sleeper=lambda _seconds: None
        )

        with caplog.at_level(logging.DEBUG, logger="src.services.navigation"):
            assert navigator.navigate() is False

        traced = [
            record
            for record in _records(caplog, "src.services.navigation")
            if record.exc_info is not None
        ]
        assert len(traced) == 1, "a capture that really failed keeps exactly one stack trace"
        assert traced[0].levelno >= logging.WARNING

    def test_a_recovered_navigation_logs_no_stack_trace_at_all(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from unittest.mock import MagicMock

        # Fails once, then succeeds. Nothing here is a real failure, so the
        # terminal warning must not fire.
        driver = MagicMock()
        navigator = Navigator(
            driver, "https://example.org/", max_retries=3, sleeper=lambda _seconds: None
        )
        navigator.attempt_navigation = MagicMock(side_effect=[False, True])  # type: ignore[method-assign]
        navigator.check_js_loaded = MagicMock(return_value=True)  # type: ignore[method-assign]

        with caplog.at_level(logging.DEBUG, logger="src.services.navigation"):
            assert navigator.navigate() is True

        assert not [
            record
            for record in _records(caplog, "src.services.navigation")
            if record.exc_info is not None
        ]

    def test_navigation_still_returns_false_so_retry_behaviour_is_unchanged(self) -> None:
        from unittest.mock import MagicMock

        # The logging change must not alter control flow: a driver that always
        # raises still exhausts its retries and reports failure.
        driver = MagicMock()
        driver.get.side_effect = WebDriverException("timeout")
        sleeper = MagicMock()
        navigator = Navigator(
            driver, "https://example.org/", max_retries=3, retry_delay=0.25, sleeper=sleeper
        )

        assert navigator.navigate() is False
        assert driver.get.call_count == 3
        assert sleeper.call_count == 2
