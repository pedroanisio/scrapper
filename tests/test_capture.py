import hashlib
import multiprocessing
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.services.capture import (
    CaptureConfig,
    CaptureObservation,
    CaptureOutcome,
    _capture_child,
    _terminate_process_tree,
    capture_page,
    capture_with_deadline,
    classify_rendered_page,
)
from src.services.network_policy import PublicNetworkPolicy


def _successful_worker(url: str, _config: CaptureConfig) -> CaptureObservation:
    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=url,
        final_url=url,
        title="Example",
        elapsed_seconds=0.01,
        content_sha256=hashlib.sha256(b"<main>ok</main>").hexdigest(),
        content="<main>ok</main>",
    )


def _slow_worker(url: str, _config: CaptureConfig) -> CaptureObservation:
    time.sleep(5)
    return CaptureObservation(outcome=CaptureOutcome.CAPTURED, requested_url=url)


def _failing_worker(_url: str, _config: CaptureConfig) -> CaptureObservation:
    raise RuntimeError("worker exploded: password=sensitive-detail")


def _process_tree_worker(directory: str, _config: CaptureConfig) -> CaptureObservation:
    marker = Path(directory) / "grandchild-survived"
    ready = Path(directory) / "grandchild-started"
    subprocess.Popen(  # noqa: S603 - fixed interpreter and test-only script
        [
            sys.executable,
            "-c",
            (
                "import pathlib,time; "
                "time.sleep(0.8); "
                f"pathlib.Path({str(marker)!r}).write_text('alive')"
            ),
        ]
    )
    ready.write_text("ready")
    time.sleep(5)
    return CaptureObservation(outcome=CaptureOutcome.CAPTURED, requested_url=directory)


def _public_policy() -> PublicNetworkPolicy:
    return PublicNetworkPolicy(
        resolver=lambda *_args, **_kwargs: [(2, 1, 6, "", ("93.184.216.34", 0))]
    )


def _browser_factory(
    driver: MagicMock,
    *,
    blocked_url: str | None = None,
    blocked_on_exit: str | None = None,
    blocked_reason: str | None = None,
    unresolved_urls: tuple[str, ...] = (),
    http_status: int | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
) -> Callable[..., object]:
    class FakeBrowser:
        def __init__(self, **_kwargs: object) -> None:
            self.blocked_url = blocked_url
            self.blocked_reason = blocked_reason
            self.unresolved_urls = unresolved_urls
            self.http_status = http_status
            self.etag = etag
            self.last_modified = last_modified

        def __enter__(self) -> MagicMock:
            return driver

        def __exit__(self, *_error: object) -> None:
            if blocked_on_exit is not None:
                self.blocked_url = blocked_on_exit
            return None

    return FakeBrowser


def test_capture_page_returns_not_modified_without_reading_a_body() -> None:
    driver = MagicMock(current_url="https://example.com/", title="")
    driver.page_source = "must not be read"

    observation = capture_page(
        "https://example.com/",
        CaptureConfig(
            navigation_retries=1,
            conditional_headers=(("If-None-Match", '"edition-7"'),),
        ),
        browser_factory=_browser_factory(
            driver,
            http_status=304,
            etag='"edition-7"',
            last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
        ),
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.NOT_MODIFIED
    assert observation.content is None
    assert observation.http_status == 304
    assert observation.etag == '"edition-7"'


def test_classify_rendered_page_retains_success_provenance_and_content() -> None:
    html = "<main>Rendered article</main>"

    observation = classify_rendered_page(
        requested_url="https://example.com/article",
        final_url="https://www.example.com/article",
        title="Article",
        content=html,
        elapsed_seconds=1.25,
    )

    assert observation == CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/article",
        final_url="https://www.example.com/article",
        title="Article",
        elapsed_seconds=1.25,
        content_sha256=hashlib.sha256(html.encode()).hexdigest(),
        content=html,
    )


def test_classify_rendered_page_detects_challenge_without_retaining_body() -> None:
    html = '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1"></script>'

    observation = classify_rendered_page(
        requested_url="https://example.com/article",
        final_url="https://example.com/article",
        title="Just a moment...",
        content=html,
        elapsed_seconds=0.4,
    )

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
    assert observation.content is None
    assert observation.content_sha256 == hashlib.sha256(html.encode()).hexdigest()
    assert observation.error_code == "challenge_detected"


def test_classify_rendered_page_does_not_reject_benign_human_verification_text() -> None:
    html = "<main>An editor must verify human-submitted research before publication.</main>"

    observation = classify_rendered_page(
        requested_url="https://example.com/policy",
        final_url="https://example.com/policy",
        title="Editorial policy",
        content=html,
        elapsed_seconds=0.2,
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.content == html


def test_classify_rendered_page_detects_full_page_hcaptcha_gate() -> None:
    html = '<main>Verify you are human<div class="h-captcha"></div></main>'

    observation = classify_rendered_page(
        requested_url="https://example.com/article",
        final_url="https://example.com/article",
        title="Security verification",
        content=html,
        elapsed_seconds=0.2,
    )

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
    assert observation.content is None


def test_capture_page_stops_challenge_before_it_can_be_persisted() -> None:
    driver = MagicMock()
    driver.execute_script.return_value = "complete"
    driver.find_elements.return_value = []
    driver.current_url = "https://example.com/article"
    driver.title = "Just a moment..."
    driver.page_source = (
        "<html><body>Verify you are human<script>window._cf_chl_opt={}</script></body></html>"
    )

    observation = capture_page(
        "https://example.com/article",
        CaptureConfig(page_load_timeout=2, navigation_retries=3, retry_delay=0),
        browser_factory=_browser_factory(driver),
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
    assert observation.content is None
    driver.get.assert_called_once_with("https://example.com/article")


def test_capture_page_reports_request_guard_block_without_retrying() -> None:
    driver = MagicMock()
    driver.get.side_effect = RuntimeError("blocked by guard")
    blocked = "http://127.0.0.1/admin"

    observation = capture_page(
        "https://example.com/redirect",
        CaptureConfig(page_load_timeout=2, navigation_retries=3, retry_delay=0),
        browser_factory=_browser_factory(driver, blocked_url=blocked),
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.final_url == blocked
    assert observation.error_code == "unsafe_redirect"
    driver.get.assert_called_once()


def test_capture_page_rejects_unsafe_initial_url_before_browser_start() -> None:
    browser_factory = MagicMock()
    private_policy = PublicNetworkPolicy(
        resolver=lambda *_args, **_kwargs: [(2, 1, 6, "", ("127.0.0.1", 0))]
    )

    observation = capture_page(
        "http://localhost/internal",
        CaptureConfig(),
        browser_factory=browser_factory,
        policy=private_policy,
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.error_code == "unsafe_destination"
    browser_factory.assert_not_called()


def test_capture_page_rejects_unsafe_final_url_even_if_request_guard_missed_it() -> None:
    driver = MagicMock()
    driver.execute_script.return_value = "complete"
    driver.find_elements.return_value = []
    driver.current_url = "http://127.0.0.1/admin"

    calls = 0

    def policy_resolver(*_args: object, **_kwargs: object) -> list[tuple]:
        nonlocal calls
        calls += 1
        address = "93.184.216.34" if calls == 1 else "127.0.0.1"
        return [(2, 1, 6, "", (address, 0))]

    observation = capture_page(
        "https://example.com/redirect",
        CaptureConfig(page_load_timeout=2, navigation_retries=1, retry_delay=0),
        browser_factory=_browser_factory(driver),
        policy=PublicNetworkPolicy(resolver=policy_resolver),
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.final_url == "http://127.0.0.1/admin"
    assert observation.error_code == "unsafe_redirect"
    assert driver.page_source.call_count == 0


def test_capture_page_rejects_request_block_observed_during_browser_teardown() -> None:
    driver = MagicMock()
    driver.execute_script.return_value = "complete"
    driver.find_elements.return_value = []
    driver.current_url = "https://example.com/article"
    driver.title = "Article"
    driver.page_source = "<main>Rendered article</main>"
    blocked = "http://169.254.169.254/latest/meta-data"

    observation = capture_page(
        "https://example.com/article",
        CaptureConfig(page_load_timeout=2, navigation_retries=1, retry_delay=0),
        browser_factory=_browser_factory(driver, blocked_on_exit=blocked),
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.final_url == blocked
    assert observation.content is None


def test_capture_page_reports_exhausted_navigation_without_extracting() -> None:
    driver = MagicMock()
    driver.execute_script.return_value = "loading"

    observation = capture_page(
        "https://example.com/unavailable",
        CaptureConfig(page_load_timeout=1, navigation_retries=1, retry_delay=0),
        browser_factory=_browser_factory(driver),
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.NAVIGATION_FAILED
    assert observation.error_code == "navigation_failed"
    assert driver.page_source.call_count == 0


def test_capture_page_reports_empty_rendered_document() -> None:
    driver = MagicMock()
    driver.execute_script.return_value = "complete"
    driver.find_elements.return_value = []
    driver.current_url = "https://example.com/empty"
    driver.page_source = ""

    observation = capture_page(
        "https://example.com/empty",
        CaptureConfig(page_load_timeout=1, navigation_retries=1, retry_delay=0),
        browser_factory=_browser_factory(driver),
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.NAVIGATION_FAILED
    assert observation.error_code == "empty_rendered_page"


def test_capture_page_sanitizes_unexpected_browser_failure() -> None:
    driver = MagicMock()
    driver.get.side_effect = RuntimeError("credential=do-not-return")

    observation = capture_page(
        "https://example.com/failure",
        CaptureConfig(page_load_timeout=1, navigation_retries=1, retry_delay=0),
        browser_factory=_browser_factory(driver),
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.error_code == "capture_failed"
    # The type is retained for diagnosis and the secret is redacted: the
    # message must name the failure without echoing the credential.
    assert observation.message is not None
    assert observation.message.startswith("Capture process failed: RuntimeError")
    assert "do-not-return" not in observation.message
    assert "[redacted]" in observation.message


def test_capture_with_deadline_returns_successful_child_observation() -> None:
    observation = capture_with_deadline(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=2,
        worker=_successful_worker,
        process_context=multiprocessing.get_context("spawn"),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.content == "<main>ok</main>"


def test_capture_with_deadline_sanitizes_worker_failure() -> None:
    observation = capture_with_deadline(
        "https://example.com/failure",
        CaptureConfig(),
        deadline_seconds=2,
        worker=_failing_worker,
    )

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.message is not None
    assert observation.message.startswith("Capture child failed: RuntimeError")
    assert "sensitive" not in observation.message
    assert "[redacted]" in observation.message


def test_capture_with_deadline_terminates_slow_child_and_returns_typed_timeout() -> None:
    started = time.monotonic()

    observation = capture_with_deadline(
        "https://example.com/slow",
        CaptureConfig(),
        deadline_seconds=0.15,
        worker=_slow_worker,
        process_context=multiprocessing.get_context("spawn"),
    )

    assert time.monotonic() - started < 2
    assert observation.outcome is CaptureOutcome.DEADLINE_EXCEEDED
    assert observation.error_code == "capture_deadline_exceeded"
    assert observation.content is None


def test_capture_with_deadline_terminates_descendant_processes(tmp_path: Path) -> None:
    observation = capture_with_deadline(
        str(tmp_path),
        CaptureConfig(),
        deadline_seconds=0.25,
        worker=_process_tree_worker,
        process_context=multiprocessing.get_context("spawn"),
    )

    assert observation.outcome is CaptureOutcome.DEADLINE_EXCEEDED
    assert (tmp_path / "grandchild-started").is_file()
    time.sleep(1)
    assert not (tmp_path / "grandchild-survived").exists()


def test_capture_child_reports_process_group_setup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = MagicMock()
    worker = MagicMock()

    def fail_setsid() -> None:
        raise OSError("operation denied")

    monkeypatch.setattr("src.services.capture.os.setsid", fail_setsid)

    _capture_child(connection, worker, "https://example.com/", CaptureConfig())

    observation = connection.send.call_args.args[0]
    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.message is not None
    assert observation.message.startswith("Capture child failed: OSError")
    assert "operation denied" in observation.message, (
        "a non-secret cause must survive so the operator can act on it"
    )
    worker.assert_not_called()
    connection.close.assert_called_once_with()


def test_capture_child_closes_connection_after_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = MagicMock()
    monkeypatch.setattr("src.services.capture.os.setsid", MagicMock())

    _capture_child(connection, _successful_worker, "https://example.com/", CaptureConfig())

    assert connection.send.call_args.args[0].outcome is CaptureOutcome.CAPTURED
    connection.close.assert_called_once_with()


def test_capture_child_runs_on_platform_without_setsid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = MagicMock()
    monkeypatch.delattr("src.services.capture.os.setsid")

    _capture_child(connection, _successful_worker, "https://example.com/", CaptureConfig())

    assert connection.send.call_args.args[0].outcome is CaptureOutcome.CAPTURED


def test_terminate_process_tree_escalates_to_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = MagicMock(pid=4321)
    process.pid = 4321
    process.is_alive.return_value = True
    kill_group = MagicMock()
    monkeypatch.setattr("src.services.capture.os.killpg", kill_group)

    _terminate_process_tree(process)

    assert kill_group.call_args_list == [
        ((4321, signal.SIGTERM),),
        ((4321, signal.SIGKILL),),
    ]
    assert process.join.call_count == 2


def test_terminate_process_tree_is_safe_before_process_start() -> None:
    process = MagicMock(pid=None)
    process.pid = None

    _terminate_process_tree(process)

    process.terminate.assert_not_called()
    process.join.assert_not_called()


def test_terminate_process_tree_falls_back_when_process_group_disappears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = MagicMock(pid=4321)
    process.pid = 4321
    process.is_alive.return_value = True
    kill_group = MagicMock(side_effect=[None, ProcessLookupError])
    monkeypatch.setattr("src.services.capture.os.killpg", kill_group)

    _terminate_process_tree(process)

    process.kill.assert_called_once_with()


def test_capture_with_deadline_reports_child_eof() -> None:
    receive_connection = MagicMock()
    receive_connection.poll.return_value = True
    receive_connection.recv.side_effect = EOFError
    send_connection = MagicMock()
    process = MagicMock()
    process.is_alive.return_value = False
    context = MagicMock()
    context.Pipe.return_value = (receive_connection, send_connection)
    context.Process.return_value = process

    observation = capture_with_deadline(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=2,
        process_context=context,
    )

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.error_code == "capture_child_exited"
    receive_connection.close.assert_called_once_with()


def test_capture_with_deadline_rejects_invalid_child_observation() -> None:
    receive_connection = MagicMock()
    receive_connection.poll.return_value = True
    receive_connection.recv.return_value = {"content": "not a typed observation"}
    process = MagicMock()
    process.is_alive.return_value = False
    context = MagicMock()
    context.Pipe.return_value = (receive_connection, MagicMock())
    context.Process.return_value = process

    observation = capture_with_deadline(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=2,
        process_context=context,
    )

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.error_code == "capture_child_invalid_observation"


def test_capture_with_deadline_terminates_child_that_sends_before_exiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = _successful_worker("https://example.com/", CaptureConfig())
    receive_connection = MagicMock()
    receive_connection.poll.return_value = True
    receive_connection.recv.return_value = observation
    process = MagicMock()
    process.is_alive.return_value = True
    context = MagicMock()
    context.Pipe.return_value = (receive_connection, MagicMock())
    context.Process.return_value = process
    terminate = MagicMock()
    monkeypatch.setattr("src.services.capture._terminate_process_tree", terminate)

    result = capture_with_deadline(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=2,
        process_context=context,
    )

    assert result is observation
    terminate.assert_called_once_with(process)


def test_blocked_capture_message_names_the_host_and_reason() -> None:
    """Operators must see WHICH request was blocked and why, not a bare verdict."""
    driver = MagicMock()
    blocked = "http://169.254.169.254/latest/meta-data"
    observation = capture_page(
        "https://example.com/",
        CaptureConfig(),
        browser_factory=_browser_factory(
            driver,
            blocked_url=blocked,
            blocked_reason="hostname must resolve only to public addresses",
        ),
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert observation.error_code == "unsafe_redirect"
    assert "169.254.169.254" in observation.message
    assert "public addresses" in observation.message


def test_unresolved_subresources_are_reported_without_failing_the_capture() -> None:
    driver = MagicMock()
    driver.execute_script.return_value = "complete"
    driver.find_elements.return_value = []
    driver.current_url = "https://example.com/"
    driver.page_source = "<html><body><main>Article body</main></body></html>"
    driver.title = "Article"
    dead = ("https://globo-ab.globo.com/v2/selected-alternatives",)

    observation = capture_page(
        "https://example.com/",
        CaptureConfig(page_load_timeout=2, navigation_retries=1, retry_delay=0),
        browser_factory=_browser_factory(driver, unresolved_urls=dead),
        policy=_public_policy(),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.unresolved_resources == dead


# The exact interstitial arstechnica.com served on 2026-08-07: an AWS WAF
# challenge with an EMPTY <title>, so title markers cannot catch it, and no
# Cloudflare token anywhere in the body.
_AWS_WAF_CHALLENGE = """<html lang="en"><head>
    <meta charset="utf-8"><title></title>
    <script type="text/javascript">
    window.awsWafCookieDomainList = [];
    window.gokuProps = {"key":"AQIDAHjcYu","iv":"CgAFyzTBXAAAA2","context":"41bI3s8qxjt"};
    </script>
    <script src="https://8eb60cfff851.d9a656b7.us-east-2.token.awswaf.com/challenge.js"></script>
</head><body>
    <div id="challenge-container"></div>
    <script>AwsWafIntegration.saveReferrer();</script>
    <noscript><h1>JavaScript is disabled</h1>
    In order to continue, we need to verify that you're not a robot.</noscript>
</body></html>"""


def test_classify_rendered_page_detects_an_aws_waf_challenge() -> None:
    """A non-Cloudflare interstitial must not be stored as a successful capture.

    Storing it drives the capture to ready with a body that has no links, which
    silently strands any crawl expanding from it.
    """
    observation = classify_rendered_page(
        requested_url="https://arstechnica.com/",
        final_url="https://arstechnica.com/",
        title="",
        content=_AWS_WAF_CHALLENGE,
        elapsed_seconds=1.2,
    )

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
    assert observation.content is None
    assert observation.error_code == "challenge_detected"


def test_classify_rendered_page_detects_a_generic_js_required_interstitial() -> None:
    html = (
        "<html><head><title></title></head><body>"
        "<noscript>Please enable JavaScript and reload the page to continue.</noscript>"
        '<div id="challenge-container"></div></body></html>'
    )

    observation = classify_rendered_page(
        requested_url="https://example.com/",
        final_url="https://example.com/",
        title="",
        content=html,
        elapsed_seconds=0.3,
    )

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED


def test_classify_rendered_page_does_not_flag_an_article_that_mentions_aws_waf() -> None:
    """Prose about the technology is not the technology blocking us."""
    html = (
        "<article><h1>How AWS WAF works</h1>"
        "<p>AwsWafIntegration is the client-side hook the service injects. "
        "Sites use it to verify that you're not a robot.</p></article>"
    )

    observation = classify_rendered_page(
        requested_url="https://example.com/blog/aws-waf",
        final_url="https://example.com/blog/aws-waf",
        title="How AWS WAF works",
        content=html,
        elapsed_seconds=0.5,
    )

    assert observation.outcome is CaptureOutcome.CAPTURED


def test_challenge_observation_retains_a_screenshot_as_evidence() -> None:
    """A discarded challenge body leaves nothing to look at.

    classify_rendered_page drops the HTML of an interstitial (correctly — it is
    not the document), but that also destroys the only evidence of what blocked
    us. A screenshot is the evidence that survives the body being dropped.
    """
    shot = b"\x89PNG\r\n\x1a\n" + b"fake"

    observation = classify_rendered_page(
        requested_url="https://arstechnica.com/",
        final_url="https://arstechnica.com/",
        title="",
        content=_AWS_WAF_CHALLENGE,
        elapsed_seconds=1.2,
        screenshot=shot,
    )

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
    assert observation.content is None, "challenge body must still be discarded"
    assert observation.screenshot == shot, "evidence of the block was thrown away"


def test_successful_observation_does_not_retain_a_screenshot_by_default() -> None:
    """Screenshots are failure evidence, not a per-capture cost on the happy
    path — a successful capture already has its HTML."""
    observation = classify_rendered_page(
        requested_url="https://example.com/",
        final_url="https://example.com/",
        title="Fine",
        content="<html><body><h1>Fine</h1></body></html>",
        elapsed_seconds=0.2,
        screenshot=b"\x89PNG\r\n\x1a\nfake",
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.screenshot is None


def test_grab_screenshot_never_lets_evidence_collection_break_a_capture() -> None:
    """A driver that cannot screenshot must still produce a capture.

    Evidence is a diagnostic aid; if collecting it could raise, a transient
    driver quirk would turn a successful capture into a failure.
    """
    from src.services.capture import grab_screenshot

    exploding = SimpleNamespace(get_screenshot_as_png=MagicMock(side_effect=RuntimeError("boom")))

    assert grab_screenshot(exploding) is None
    assert grab_screenshot(None) is None
    assert grab_screenshot(SimpleNamespace()) is None


def test_grab_screenshot_drops_an_implausibly_large_image() -> None:
    from src.services.capture import _MAX_SCREENSHOT_BYTES, grab_screenshot

    huge = SimpleNamespace(
        get_screenshot_as_png=MagicMock(return_value=b"x" * (_MAX_SCREENSHOT_BYTES + 1))
    )
    fine = SimpleNamespace(get_screenshot_as_png=MagicMock(return_value=b"\x89PNG\r\n\x1a\n"))

    assert grab_screenshot(huge) is None
    assert grab_screenshot(fine) == b"\x89PNG\r\n\x1a\n"


def test_stale_chromium_profile_dirs_are_swept_after_a_capture(tmp_path: Path) -> None:
    """Chromium's scoped_dir survives a SIGKILLed capture and fills /tmp.

    The whole-capture deadline kills the process group, so Chrome never runs its
    own cleanup. Each launch leaks ~10MB; at 100 leaks the 512MB tmpfs is full
    and every subsequent launch dies with "tab crashed". Observed in production:
    100 orphaned dirs, 383MB, zero Chrome processes alive.
    """
    from src.services.capture import sweep_stale_browser_profiles

    live = tmp_path / "org.chromium.Chromium.scoped_dir.LIVE"
    stale = tmp_path / "org.chromium.Chromium.scoped_dir.OLD"
    unrelated = tmp_path / "something-else"
    for directory in (live, stale, unrelated):
        directory.mkdir()
        (directory / "payload").write_text("x")

    # Only the directory whose owning process is gone may be removed.
    removed = sweep_stale_browser_profiles(root=tmp_path, is_active=lambda p: p == live)

    assert removed == 1
    assert live.exists(), "swept a profile that a running capture still owns"
    assert not stale.exists(), "stale profile was left behind"
    assert unrelated.exists(), "swept a directory Chromium did not create"


def test_profile_sweep_never_raises_when_the_directory_is_unreadable(tmp_path: Path) -> None:
    """Cleanup is best-effort: it must never turn a capture into a failure."""
    from src.services.capture import sweep_stale_browser_profiles

    assert sweep_stale_browser_profiles(root=tmp_path / "does-not-exist") == 0
