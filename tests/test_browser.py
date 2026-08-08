import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from selenium.webdriver.common.devtools import v150
from selenium.webdriver.common.devtools.v150 import fetch

from src.services.browser import Browser
from src.services.network_policy import UnresolvableDestination, UnsafeDestination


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
    assert "--disable-dev-shm-usage" not in options.arguments
    assert "--no-sandbox" not in options.arguments
    assert options.page_load_strategy == "eager"
    driver.set_page_load_timeout.assert_called_once_with(12)


def test_browser_applies_injected_user_agent() -> None:
    driver_factory = MagicMock(return_value=MagicMock())
    factory = MagicMock(return_value="Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0")

    Browser(driver_factory=driver_factory, user_agent_factory=factory).setup()

    options = driver_factory.call_args.kwargs["options"]
    assert "--user-agent=Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0" in options.arguments
    factory.assert_called_once_with()


def test_browser_builds_realistic_user_agent_by_default() -> None:
    driver_factory = MagicMock(return_value=MagicMock())

    Browser(driver_factory=driver_factory).setup()

    options = driver_factory.call_args.kwargs["options"]
    user_agent_args = [arg for arg in options.arguments if arg.startswith("--user-agent=")]
    assert len(user_agent_args) == 1
    assert "Chrome/" in user_agent_args[0]
    assert "Headless" not in user_agent_args[0]


def test_browser_omits_headless_option_when_visible_mode_is_requested() -> None:
    driver = MagicMock()
    driver_factory = MagicMock(return_value=driver)

    Browser(headless=False, driver_factory=driver_factory).setup()

    options = driver_factory.call_args.kwargs["options"]
    assert "--headless=new" not in options.arguments


def test_browser_context_manager_always_closes_driver() -> None:
    driver = MagicMock()
    browser = Browser(driver_factory=MagicMock(return_value=driver))

    with browser as active_driver:
        assert active_driver is driver

    driver.quit.assert_called_once_with()
    assert browser.driver is None


def test_browser_close_is_safe_before_setup() -> None:
    Browser().close()


def test_browser_request_guard_validates_every_http_request_before_continuing() -> None:
    driver = MagicMock()
    connection = MagicMock()
    driver.start_devtools.return_value = (v150, connection)
    validator = MagicMock()
    browser = Browser(driver_factory=MagicMock(return_value=driver), request_validator=validator)

    browser.setup()

    connection.add_callback.assert_called_once()
    event_type, callback = connection.add_callback.call_args.args
    assert event_type is fetch.RequestPaused
    callback(MagicMock(request=MagicMock(url="https://cdn.example.com/app.js"), request_id="1"))
    validator.assert_called_once_with("https://cdn.example.com/app.js")
    assert browser.blocked_url is None


def test_browser_request_guard_blocks_unsafe_redirect_and_records_destination() -> None:
    driver = MagicMock()
    connection = MagicMock()
    driver.start_devtools.return_value = (v150, connection)
    unsafe_url = "http://127.0.0.1/admin"
    validator = MagicMock(side_effect=UnsafeDestination(unsafe_url, "not public"))
    browser = Browser(driver_factory=MagicMock(return_value=driver), request_validator=validator)
    browser.setup()
    callback = connection.add_callback.call_args.args[1]

    callback(MagicMock(request=MagicMock(url=unsafe_url), request_id="2"))

    assert browser.blocked_url == unsafe_url
    assert connection.execute.call_count == 2


def test_browser_request_guard_preserves_first_blocked_destination() -> None:
    driver = MagicMock()
    connection = MagicMock()
    driver.start_devtools.return_value = (v150, connection)
    first = "http://127.0.0.1/admin"
    second = "http://169.254.169.254/latest/meta-data"
    validator = MagicMock(
        side_effect=[
            UnsafeDestination(first, "not public"),
            UnsafeDestination(second, "not public"),
        ]
    )
    browser = Browser(driver_factory=MagicMock(return_value=driver), request_validator=validator)
    browser.setup()
    callback = connection.add_callback.call_args.args[1]

    callback(MagicMock(request=MagicMock(url=first), request_id="1"))
    callback(MagicMock(request=MagicMock(url=second), request_id="2"))

    assert browser.blocked_url == first


def test_browser_closes_devtools_connection_before_driver() -> None:
    driver = MagicMock()
    connection = MagicMock()
    driver.start_devtools.return_value = (v150, connection)
    browser = Browser(driver_factory=MagicMock(return_value=driver), request_validator=MagicMock())
    browser.setup()

    browser.close()

    connection.close.assert_called_once_with()
    driver.quit.assert_called_once_with()


def test_browser_setup_closes_driver_when_request_guard_setup_fails() -> None:
    driver = MagicMock()
    driver.start_devtools.side_effect = RuntimeError("devtools unavailable")
    browser = Browser(driver_factory=MagicMock(return_value=driver), request_validator=MagicMock())

    with pytest.raises(RuntimeError, match="devtools unavailable"):
        browser.setup()

    driver.quit.assert_called_once_with()
    assert browser.driver is None


def test_browser_close_still_quits_driver_when_devtools_close_fails() -> None:
    driver = MagicMock()
    connection = MagicMock()
    connection.close.side_effect = RuntimeError("devtools close failed")
    driver.start_devtools.return_value = (v150, connection)
    browser = Browser(driver_factory=MagicMock(return_value=driver), request_validator=MagicMock())
    browser.setup()

    with pytest.raises(RuntimeError, match="devtools close failed"):
        browser.close()

    driver.quit.assert_called_once_with()
    assert browser.driver is None


def test_browser_close_resets_driver_when_driver_quit_fails() -> None:
    driver = MagicMock()
    driver.quit.side_effect = RuntimeError("quit failed")
    browser = Browser(driver_factory=MagicMock(return_value=driver))
    browser.setup()

    with pytest.raises(RuntimeError, match="quit failed"):
        browser.close()

    assert browser.driver is None


def _guarded_browser(validator: object) -> tuple[Browser, MagicMock, MagicMock]:
    driver = MagicMock()
    connection = MagicMock()
    driver.start_devtools.return_value = (v150, connection)
    browser = Browser(driver_factory=MagicMock(return_value=driver), request_validator=validator)
    browser.setup()
    return browser, driver, connection


def test_unresolvable_subresource_fails_the_request_without_condemning_the_capture() -> None:
    """A dead tracker host must not turn the whole page capture into a policy block."""
    dead = "https://globo-ab.globo.com/v2/selected-alternatives"
    validator = MagicMock(
        side_effect=UnresolvableDestination(dead, "hostname could not be resolved")
    )
    browser, _driver, connection = _guarded_browser(validator)
    callback = connection.add_callback.call_args.args[1]

    callback(MagicMock(request=MagicMock(url=dead), request_id="1"))

    assert browser.blocked_url is None
    assert browser.unresolved_urls == (dead,)
    assert connection.execute.call_count == 2  # enable + fail_request


def test_private_subresource_still_blocks_the_capture() -> None:
    unsafe = "http://169.254.169.254/latest/meta-data"
    validator = MagicMock(side_effect=UnsafeDestination(unsafe, "not public"))
    browser, _driver, connection = _guarded_browser(validator)
    callback = connection.add_callback.call_args.args[1]

    callback(MagicMock(request=MagicMock(url=unsafe), request_id="2"))

    assert browser.blocked_url == unsafe
    assert browser.unresolved_urls == ()


def test_browser_applies_validators_only_to_main_document_and_captures_metadata() -> None:
    driver = MagicMock()
    connection = MagicMock()
    driver.start_devtools.return_value = (v150, connection)
    browser = Browser(
        driver_factory=MagicMock(return_value=driver),
        request_validator=MagicMock(),
        conditional_url="https://example.com/",
        conditional_headers=(("If-None-Match", '"edition-7"'),),
    )
    browser.setup()
    callback = connection.add_callback.call_args.args[1]

    callback(
        SimpleNamespace(
            request=SimpleNamespace(url="https://example.com/", headers={"Accept": "text/html"}),
            request_id=fetch.RequestId("main-request"),
            response_status_code=None,
        )
    )
    main_command = connection.execute.call_args.args[0]
    main_payload = next(main_command)
    assert {header["name"]: header["value"] for header in main_payload["params"]["headers"]} == {
        "Accept": "text/html",
        "If-None-Match": '"edition-7"',
    }

    callback(
        SimpleNamespace(
            request=SimpleNamespace(url="https://cdn.example.com/app.js", headers={}),
            request_id=fetch.RequestId("asset-request"),
            response_status_code=None,
        )
    )
    asset_payload = next(connection.execute.call_args.args[0])
    assert "headers" not in asset_payload["params"]

    callback(
        SimpleNamespace(
            request=SimpleNamespace(url="https://example.com/", headers={}),
            request_id=fetch.RequestId("main-response"),
            response_status_code=200,
            response_headers=(
                SimpleNamespace(name="ETag", value='W/"edition-7"'),
                SimpleNamespace(name="Last-Modified", value="Wed, 21 Oct 2015 07:28:00 GMT"),
            ),
        )
    )

    assert browser.http_status == 200
    assert browser.etag == 'W/"edition-7"'
    assert browser.last_modified == "Wed, 21 Oct 2015 07:28:00 GMT"


def test_blocked_destination_records_its_reason_for_operators() -> None:
    unsafe = "http://127.0.0.1/admin"
    validator = MagicMock(
        side_effect=UnsafeDestination(unsafe, "must resolve only to public addresses")
    )
    browser, _driver, connection = _guarded_browser(validator)
    callback = connection.add_callback.call_args.args[1]

    callback(MagicMock(request=MagicMock(url=unsafe), request_id="3"))

    assert browser.blocked_reason == "must resolve only to public addresses"


def test_paused_request_after_close_is_dropped_instead_of_raising() -> None:
    """Chrome drains queued RequestPaused events after teardown; the websocket is gone.

    Selenium's connection raises AttributeError ('NoneType' has no attribute 'send')
    once its socket is torn down. The guard must disarm on close so a late callback
    never reaches the dead connection.
    """
    browser, _driver, connection = _guarded_browser(MagicMock())
    callback = connection.add_callback.call_args.args[1]
    browser.close()
    connection.execute.reset_mock()
    connection.execute.side_effect = AttributeError("'NoneType' object has no attribute 'send'")

    callback(MagicMock(request=MagicMock(url="https://example.com/late"), request_id="late"))

    connection.execute.assert_not_called()


def test_paused_unsafe_request_after_close_neither_raises_nor_records() -> None:
    """A late event must not mutate capture state that has already been reported."""
    unsafe = "http://169.254.169.254/latest/meta-data"
    validator = MagicMock(side_effect=UnsafeDestination(unsafe, "not public"))
    browser, _driver, connection = _guarded_browser(validator)
    callback = connection.add_callback.call_args.args[1]
    browser.close()
    connection.execute.side_effect = AttributeError("'NoneType' object has no attribute 'send'")

    callback(MagicMock(request=MagicMock(url=unsafe), request_id="late"))

    assert browser.blocked_url is None


def test_paused_unresolvable_request_after_close_is_not_recorded() -> None:
    dead = "https://tracker.example/beacon"
    validator = MagicMock(side_effect=UnresolvableDestination(dead, "unresolved"))
    browser, _driver, connection = _guarded_browser(validator)
    callback = connection.add_callback.call_args.args[1]
    browser.close()
    connection.execute.side_effect = AttributeError("'NoneType' object has no attribute 'send'")

    callback(MagicMock(request=MagicMock(url=dead), request_id="late"))

    assert browser.unresolved_urls == ()


def test_stale_callback_from_previous_driver_cannot_condemn_the_new_capture() -> None:
    """setup() after close() installs a new connection; the old callback must stay inert.

    A stale event must not write blocked_url, or a retry would inherit the previous
    attempt's verdict and fail a capture that never touched a private address.
    """
    unsafe = "http://169.254.169.254/latest/meta-data"
    driver = MagicMock()
    stale_connection = MagicMock()
    fresh_connection = MagicMock()
    driver.start_devtools.side_effect = [(v150, stale_connection), (v150, fresh_connection)]
    browser = Browser(
        driver_factory=MagicMock(return_value=driver),
        request_validator=MagicMock(side_effect=UnsafeDestination(unsafe, "not public")),
    )
    browser.setup()
    stale_callback = stale_connection.add_callback.call_args.args[1]
    browser.close()
    browser.setup()

    stale_callback(MagicMock(request=MagicMock(url=unsafe), request_id="s"))

    assert browser.blocked_url is None
    stale_connection.execute.assert_called_once()  # only the original fetch.enable


def test_concurrent_callback_drain_during_close_never_raises() -> None:
    """Regression for the production trace: Thread-N drains paused events while close() runs.

    The real failure surfaced as 'Exception in thread Thread-125 (_callback)' —
    AttributeError: 'NoneType' object has no attribute 'send' — because the callback
    outlived the websocket. Any escaping exception kills that thread, after which
    remaining paused requests are never answered at all.
    """
    browser, _driver, connection = _guarded_browser(MagicMock())
    callback = connection.add_callback.call_args.args[1]
    failures: list[BaseException] = []
    started = threading.Event()

    def drain() -> None:
        started.set()
        for index in range(200):
            event = MagicMock(request=MagicMock(url=f"https://example.com/{index}"))
            event.request_id = index
            try:
                callback(event)
            except BaseException as exc:  # noqa: BLE001 - the thread must never die
                failures.append(exc)
                return

    def tear_down() -> None:
        # Mimic Selenium: once the socket is gone every execute() raises.
        connection.execute.side_effect = AttributeError("'NoneType' object has no attribute 'send'")

    connection.close.side_effect = tear_down
    worker = threading.Thread(target=drain)
    worker.start()
    started.wait(timeout=5)
    browser.close()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert failures == []


def test_request_guard_survives_a_transient_continue_failure() -> None:
    """A live-connection execute failure must not kill the callback thread either."""
    browser, _driver, connection = _guarded_browser(MagicMock())
    callback = connection.add_callback.call_args.args[1]
    connection.execute.side_effect = [RuntimeError("cdp hiccup"), None]

    callback(MagicMock(request=MagicMock(url="https://example.com/a"), request_id="a"))
    callback(MagicMock(request=MagicMock(url="https://example.com/b"), request_id="b"))

    assert browser.blocked_url is None


def test_unresolved_urls_are_deduplicated_and_bounded() -> None:
    dead = "https://tracker.example/beacon"
    validator = MagicMock(
        side_effect=lambda url: (_ for _ in ()).throw(
            UnresolvableDestination(url, "hostname could not be resolved")
        )
    )
    browser, _driver, connection = _guarded_browser(validator)
    callback = connection.add_callback.call_args.args[1]

    for index in range(30):
        callback(MagicMock(request=MagicMock(url=dead), request_id=str(index)))
    for index in range(30):
        callback(MagicMock(request=MagicMock(url=f"{dead}/{index}"), request_id=f"u{index}"))

    assert browser.unresolved_urls.count(dead) == 1
    assert len(browser.unresolved_urls) <= 20
    assert browser.blocked_url is None


def test_browser_does_not_advertise_itself_as_automation() -> None:
    """Headless Chrome self-identifies unless told otherwise.

    ``--enable-automation`` sets navigator.webdriver=true and shows the
    "Chrome is being controlled by automated test software" infobar; the
    AutomationControlled blink feature is a second, independent tell. Both are
    signals we emit about ourselves — suppressing them makes the browser report
    what it actually is (a real Chrome), not that a script is driving it.
    """
    driver_factory = MagicMock(return_value=MagicMock())

    Browser(driver_factory=driver_factory).setup()

    options = driver_factory.call_args.kwargs["options"]
    assert "--disable-blink-features=AutomationControlled" in options.arguments
    excluded = options.experimental_options.get("excludeSwitches") or []
    assert "enable-automation" in excluded
    assert options.experimental_options.get("useAutomationExtension") is False


def test_browser_declares_a_language_so_headless_does_not_send_an_empty_accept_language() -> None:
    """Headless Chrome sends no Accept-Language by default, which no real
    browser does. An absent header is itself the anomaly."""
    driver_factory = MagicMock(return_value=MagicMock())

    Browser(driver_factory=driver_factory).setup()

    options = driver_factory.call_args.kwargs["options"]
    assert any(argument.startswith("--lang=") for argument in options.arguments)
