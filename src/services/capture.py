"""Truthful, bounded browser capture orchestration."""

from __future__ import annotations

import hashlib
import logging
import multiprocessing
import os
import re
import shutil
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, Protocol, cast

from src.services.browser import Browser
from src.services.content_extractor import ContentExtractor
from src.services.navigation import Navigator
from src.services.network_policy import PublicNetworkPolicy, UnsafeDestination


class CaptureOutcome(StrEnum):
    """Terminal classification for one bounded capture attempt."""

    CAPTURED = "captured"
    NOT_MODIFIED = "not_modified"
    CHALLENGE_DETECTED = "challenge_detected"
    BLOCKED_BY_POLICY = "blocked_by_policy"
    NAVIGATION_FAILED = "navigation_failed"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    CAPTURE_FAILED = "capture_failed"


@dataclass(frozen=True)
class CaptureConfig:
    """Pickle-safe browser configuration passed into the capture child."""

    headless: bool = True
    page_load_timeout: int = 20
    navigation_retries: int = 3
    retry_delay: float = 1.0
    conditional_headers: tuple[tuple[str, str], ...] = ()
    # Retain a screenshot of a successfully captured page, not only a failed
    # one. Travels with the config because the capture child is a separate
    # process with no access to the caller's settings.
    screenshot_on_success: bool = False


@dataclass(frozen=True)
class CaptureObservation:
    """Bounded evidence retained from one terminal capture outcome.

    ``engine`` and ``attempts`` carry dual-track provenance: which rendering
    engine produced this observation, and what every earlier engine returned.
    Both default to empty so single-engine callers are unaffected.
    """

    outcome: CaptureOutcome
    requested_url: str
    final_url: str | None = None
    title: str = ""
    elapsed_seconds: float = 0.0
    content_sha256: str | None = None
    content: str | None = None
    error_code: str | None = None
    message: str | None = None
    engine: str | None = None
    attempts: tuple[Any, ...] = ()
    unresolved_resources: tuple[str, ...] = ()
    http_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    # Capture evidence. Always retained for a non-success outcome: a challenge
    # or error body is discarded because it is not the document we wanted, which
    # also destroys the only record of what blocked us, and the screenshot is
    # what survives that discard. On a successful capture it is retained only
    # when the operator enabled ``screenshot_on_success``, since that page
    # already stores its HTML.
    screenshot: bytes | None = None


_CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "security verification",
)
_CHALLENGE_BODY_MARKERS = (
    # Cloudflare
    "_cf_chl_opt",
    "cf-chl-",
    "/cdn-cgi/challenge-platform/",
    "challenge-platform",
    # AWS WAF. Every marker is an identifier the interstitial defines or a host
    # it loads from — never ordinary prose about the product, so an article
    # discussing AWS WAF is not misclassified as one.
    "awswafcookiedomainlist",
    "window.gokuprops",
    ".token.awswaf.com",
    "awswafintegration.",
    # Vendor-neutral: the interstitial's own container element.
    'id="challenge-container"',
    "id='challenge-container'",
)

# A body this small cannot be a real document; combined with a "turn on
# JavaScript to continue" notice it is an interstitial regardless of vendor.
# The size bound is what keeps a real article about bot-blocking from matching.
_INTERSTITIAL_MAX_CHARS = 8192
_JS_REQUIRED_MARKERS = (
    "javascript is disabled",
    "enable javascript and then reload",
    "enable javascript and reload",
)


def classify_rendered_page(
    *,
    requested_url: str,
    final_url: str,
    title: str,
    content: str,
    elapsed_seconds: float,
    http_status: int | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    screenshot: bytes | None = None,
    keep_on_success: bool = False,
) -> CaptureObservation:
    """Classify rendered evidence and discard challenge bodies.

    ``screenshot`` is always retained on a non-success outcome: it is the
    evidence that outlives the discarded body.

    On a successful capture it is retained only when ``keep_on_success`` is set.
    That page already stores its HTML, so the image is a pure addition paid on
    every captured page — worth it when an operator wants to see what a page
    looked like, but not something to spend by default across a whole crawl.
    """
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    lowered_title = title.lower()
    lowered_content = content.lower()
    challenged = (
        any(marker in lowered_title for marker in _CHALLENGE_TITLE_MARKERS)
        or any(marker in lowered_content for marker in _CHALLENGE_BODY_MARKERS)
        or (
            len(content) <= _INTERSTITIAL_MAX_CHARS
            and any(marker in lowered_content for marker in _JS_REQUIRED_MARKERS)
        )
    )
    if challenged:
        return CaptureObservation(
            outcome=CaptureOutcome.CHALLENGE_DETECTED,
            requested_url=requested_url,
            final_url=final_url,
            title=title[:200],
            elapsed_seconds=elapsed_seconds,
            content_sha256=digest,
            error_code="challenge_detected",
            message="An anti-bot challenge blocked capture.",
            http_status=http_status,
            etag=etag,
            last_modified=last_modified,
            screenshot=screenshot,
        )
    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=requested_url,
        final_url=final_url,
        title=title[:200],
        elapsed_seconds=elapsed_seconds,
        content_sha256=digest,
        content=content,
        http_status=http_status,
        etag=etag,
        last_modified=last_modified,
        screenshot=screenshot if keep_on_success else None,
    )


logger = logging.getLogger(__name__)

#: Upper bound on a retained screenshot. Evidence is only useful if storing it
#: stays cheap; a viewport PNG is far below this, so exceeding it means
#: something unexpected and the evidence is dropped rather than allowed to
#: dominate a failure row.
_MAX_SCREENSHOT_BYTES = 3 * 1024 * 1024

#: Upper bound on a rendered exception description. The value is persisted on
#: every failed capture row, so an unbounded driver traceback must not become
#: the dominant cost of storing a failure.
_MAX_EXCEPTION_DETAIL = 512

#: ``scheme://user:password@host`` — userinfo in any URL the exception echoed.
_URL_CREDENTIALS = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s:@]+(?::[^/\s@]*)?@")

#: ``key=value`` / ``key: value`` for keys that name a secret. Bounded to the
#: rest of the token so redaction removes the value without eating the sentence.
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?P<key>\b(?:credential|credentials|password|passwd|pwd|secret|token|api[_-]?key"
    r"|access[_-]?key|authorization|auth|bearer|cookie|session)\b)"
    r"(?P<sep>\s*[:=]\s*|\s+)"
    r"(?P<value>(?:Bearer\s+)?\S+)",
    re.IGNORECASE,
)

_REDACTED = "[redacted]"


def _redact_secrets(text: str) -> str:
    """Strip credentials from free-form text before it is stored or displayed.

    Exception strings from browser drivers routinely echo the URL that failed,
    which may carry userinfo, and driver errors can quote request headers. This
    keeps the diagnostic shape of the message while removing the secret itself.
    """
    redacted = _URL_CREDENTIALS.sub(lambda match: f"{match.group('scheme')}{_REDACTED}@", text)
    return _CREDENTIAL_ASSIGNMENT.sub(
        lambda match: f"{match.group('key')}{match.group('sep')}{_REDACTED}", redacted
    )


def describe_exception(error: BaseException) -> str:
    """Render an exception as ``Type: message``, retaining diagnosable detail.

    The type name alone is not diagnosable. In production, 51 captures failed
    with the identical string ``"Capture process failed: Exception."`` while the
    actual cause — ``BlockingIOError: [Errno 11] Resource temporarily
    unavailable``, container PID exhaustion — was visible nowhere. Keeping
    ``str(error)`` is what makes a stored failure actionable.

    Detail is retained **only** in redacted form. Browser exceptions echo the
    failing URL and can quote headers, so userinfo and secret-bearing
    ``key=value`` pairs are masked by :func:`_redact_secrets` before the message
    reaches the database or the admin UI. The result is truncated to
    :data:`_MAX_EXCEPTION_DETAIL` because it is stored once per failed capture.
    """
    name = type(error).__name__
    detail = _redact_secrets(str(error).strip())
    rendered = f"{name}: {detail}" if detail else name
    if len(rendered) <= _MAX_EXCEPTION_DETAIL:
        return rendered
    return rendered[: _MAX_EXCEPTION_DETAIL - 1].rstrip() + "…"


def grab_screenshot(source: Any) -> bytes | None:
    """Return a PNG of the current viewport, or None if one cannot be taken.

    Evidence collection must never turn a capture into a failure, so every
    error here is swallowed: a missing screenshot is a worse diagnosis, not a
    worse outcome. Accepts any object exposing Selenium's
    ``get_screenshot_as_png`` or Playwright's ``screenshot``.
    """
    if source is None:
        return None
    try:
        grab = getattr(source, "get_screenshot_as_png", None) or getattr(source, "screenshot", None)
        if grab is None:
            return None
        shot = grab()
    except Exception:
        logger.debug("Screenshot capture failed; continuing without evidence", exc_info=True)
        return None
    if not isinstance(shot, bytes | bytearray) or not shot:
        return None
    if len(shot) > _MAX_SCREENSHOT_BYTES:
        logger.debug("Screenshot exceeded %d bytes; dropping", _MAX_SCREENSHOT_BYTES)
        return None
    return bytes(shot)


def _failure(
    outcome: CaptureOutcome,
    requested_url: str,
    *,
    started: float,
    clock: Callable[[], float],
    final_url: str | None = None,
    error_code: str,
    message: str,
) -> CaptureObservation:
    return CaptureObservation(
        outcome=outcome,
        requested_url=requested_url,
        final_url=final_url,
        elapsed_seconds=max(0.0, clock() - started),
        error_code=error_code,
        message=message,
    )


def _blocked_message(browser: Any) -> str:
    """Name the destination that was blocked and why, for operators."""
    reason = getattr(browser, "blocked_reason", None)
    target = getattr(browser, "blocked_url", None)
    detail = f" ({reason})" if reason else ""
    return f"Navigation attempted a non-public destination: {target}{detail}."


def capture_page(
    url: str,
    config: CaptureConfig,
    *,
    browser_factory: Callable[..., Any] = Browser,
    policy: PublicNetworkPolicy | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> CaptureObservation:
    """Capture one URL inside the child process and return typed evidence."""
    started = clock()
    network_policy = policy or PublicNetworkPolicy()
    try:
        network_policy.validate(url)
    except UnsafeDestination as exc:
        return _failure(
            CaptureOutcome.BLOCKED_BY_POLICY,
            url,
            started=started,
            clock=clock,
            final_url=exc.url,
            error_code="unsafe_destination",
            message="Requested URL is not a permitted public HTTP(S) destination.",
        )

    browser = browser_factory(
        headless=config.headless,
        page_load_timeout=config.page_load_timeout,
        request_validator=network_policy.validate,
        conditional_url=url,
        conditional_headers=config.conditional_headers,
    )
    accepted_observation: CaptureObservation | None = None
    try:
        with browser as driver:
            navigator = Navigator(
                driver,
                url,
                max_retries=config.navigation_retries,
                retry_delay=config.retry_delay,
                page_load_timeout=config.page_load_timeout,
                abort_reason=lambda: browser.blocked_url,
            )
            try:
                navigated = navigator.navigate()
            except Exception:
                if browser.blocked_url is None:
                    raise
                navigated = False
            if browser.blocked_url is not None:
                return _failure(
                    CaptureOutcome.BLOCKED_BY_POLICY,
                    url,
                    started=started,
                    clock=clock,
                    final_url=browser.blocked_url,
                    error_code="unsafe_redirect",
                    message=_blocked_message(browser),
                )
            http_status = getattr(browser, "http_status", None)
            etag = getattr(browser, "etag", None)
            last_modified = getattr(browser, "last_modified", None)
            if http_status == 304:
                return CaptureObservation(
                    outcome=CaptureOutcome.NOT_MODIFIED,
                    requested_url=url,
                    final_url=str(driver.current_url or url),
                    elapsed_seconds=max(0.0, clock() - started),
                    http_status=http_status,
                    etag=etag,
                    last_modified=last_modified,
                )
            if not navigated:
                return _failure(
                    CaptureOutcome.NAVIGATION_FAILED,
                    url,
                    started=started,
                    clock=clock,
                    error_code="navigation_failed",
                    message="Page navigation did not reach a rendered document.",
                )

            final_url = str(driver.current_url or url)
            try:
                network_policy.validate(final_url)
            except UnsafeDestination as exc:
                return _failure(
                    CaptureOutcome.BLOCKED_BY_POLICY,
                    url,
                    started=started,
                    clock=clock,
                    final_url=exc.url,
                    error_code="unsafe_redirect",
                    message="Navigation ended at a non-public destination.",
                )
            content = ContentExtractor(driver).get_content()
            if not content:
                return _failure(
                    CaptureOutcome.NAVIGATION_FAILED,
                    url,
                    started=started,
                    clock=clock,
                    final_url=final_url,
                    error_code="empty_rendered_page",
                    message="The rendered page was empty.",
                )
            accepted_observation = classify_rendered_page(
                requested_url=url,
                final_url=final_url,
                title=str(driver.title or ""),
                screenshot=grab_screenshot(driver),
                keep_on_success=config.screenshot_on_success,
                content=content,
                elapsed_seconds=max(0.0, clock() - started),
                http_status=http_status,
                etag=etag,
                last_modified=last_modified,
            )
        if browser.blocked_url is not None:
            return _failure(
                CaptureOutcome.BLOCKED_BY_POLICY,
                url,
                started=started,
                clock=clock,
                final_url=browser.blocked_url,
                error_code="unsafe_redirect",
                message=_blocked_message(browser),
            )
        assert accepted_observation is not None
        unresolved = tuple(getattr(browser, "unresolved_urls", ()) or ())
        if unresolved:
            accepted_observation = replace(accepted_observation, unresolved_resources=unresolved)
        return accepted_observation
    except Exception as exc:
        return _failure(
            CaptureOutcome.CAPTURE_FAILED,
            url,
            started=started,
            clock=clock,
            error_code="capture_failed",
            message=f"Capture process failed: {describe_exception(exc)}",
        )


type CaptureWorker = Callable[[str, CaptureConfig], CaptureObservation]


class ProcessContext(Protocol):
    """Typed subset of a multiprocessing context used by the deadline boundary."""

    def Pipe(self, duplex: bool = ...) -> tuple[Connection, Connection]: ...  # noqa: N802

    def Process(  # noqa: N802
        self,
        *,
        target: Callable[..., None],
        args: tuple[Any, ...],
        daemon: bool,
    ) -> multiprocessing.Process: ...


def _capture_child(
    connection: Connection,
    worker: CaptureWorker,
    url: str,
    config: CaptureConfig,
) -> None:
    try:
        if hasattr(os, "setsid"):
            os.setsid()
        observation = worker(url, config)
    except BaseException as exc:
        observation = CaptureObservation(
            outcome=CaptureOutcome.CAPTURE_FAILED,
            requested_url=url,
            error_code="capture_failed",
            message=f"Capture child failed: {describe_exception(exc)}",
        )
    try:
        connection.send(observation)
    finally:
        connection.close()


#: Chromium names its per-launch profile directory with this prefix. The suffix
#: is random, so the prefix is the only stable handle on what it leaves behind.
_BROWSER_PROFILE_PREFIX = "org.chromium.Chromium.scoped_dir"


def _profile_is_active(path: Path) -> bool:
    """Report whether any live process still holds this profile directory.

    Chromium keeps its singleton lock inside the profile, so a directory with no
    owning process is finished work regardless of how the capture ended.
    """
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                if str(path) in (entry / "cmdline").read_bytes().decode("utf-8", "replace"):
                    return True
            except OSError:
                continue  # process exited between listing and reading
    except OSError:
        # No /proc (non-Linux, or a restricted mount): assume active and keep
        # the directory. Leaking disk is recoverable; deleting a live profile
        # crashes a capture in flight.
        return True
    return False


def sweep_stale_browser_profiles(
    *,
    root: Path | str = "/tmp",  # noqa: S108 - Chromium's own hardcoded profile root
    is_active: Callable[[Path], bool] = _profile_is_active,
) -> int:
    """Delete Chromium profile directories no live process still owns.

    The whole-capture deadline kills the process group, so Chrome never runs its
    own cleanup and each launch leaves roughly 10MB behind. On a 512MB tmpfs that
    reaches capacity after ~100 captures, after which every launch fails with
    "tab crashed" — a disk-exhaustion failure that reads like a browser bug.

    Best-effort by construction: every error is swallowed, because a capture must
    never fail on account of housekeeping. Returns the number removed.
    """
    removed = 0
    try:
        entries = sorted(Path(root).glob(f"{_BROWSER_PROFILE_PREFIX}*"))
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_dir() or is_active(entry):
                continue
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    if removed:
        logger.info("Swept %d stale Chromium profile director(ies) from %s", removed, root)
    return removed


def _terminate_process_tree(process: multiprocessing.Process) -> None:
    if process.pid is None:
        return
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            process.terminate()
    else:  # pragma: no cover - exercised on Windows runners
        process.terminate()
    process.join(timeout=0.5)
    if process.is_alive():
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                process.kill()
        else:  # pragma: no cover - exercised on Windows runners
            process.kill()
        process.join(timeout=0.5)


def capture_with_deadline(
    url: str,
    config: CaptureConfig,
    *,
    deadline_seconds: float,
    worker: CaptureWorker = capture_page,
    process_context: ProcessContext | None = None,
) -> CaptureObservation:
    """Run capture in a process group and kill the entire group at the deadline."""
    context = process_context or cast(ProcessContext, multiprocessing.get_context("spawn"))
    receive_connection, send_connection = context.Pipe(duplex=False)
    process = context.Process(
        target=_capture_child,
        args=(send_connection, worker, url, config),
        daemon=False,
    )
    started = time.monotonic()
    process.start()
    send_connection.close()
    try:
        if receive_connection.poll(deadline_seconds):
            try:
                received = receive_connection.recv()
            except EOFError:
                observation = CaptureObservation(
                    outcome=CaptureOutcome.CAPTURE_FAILED,
                    requested_url=url,
                    error_code="capture_child_exited",
                    message="Capture child exited without an observation.",
                )
            else:
                observation = (
                    received
                    if isinstance(received, CaptureObservation)
                    else CaptureObservation(
                        outcome=CaptureOutcome.CAPTURE_FAILED,
                        requested_url=url,
                        error_code="capture_child_invalid_observation",
                        message="Capture child returned an invalid observation.",
                    )
                )
            process.join(timeout=0.5)
            if process.is_alive():
                _terminate_process_tree(process)
            return observation

        _terminate_process_tree(process)
        return CaptureObservation(
            outcome=CaptureOutcome.DEADLINE_EXCEEDED,
            requested_url=url,
            elapsed_seconds=max(0.0, time.monotonic() - started),
            error_code="capture_deadline_exceeded",
            message=f"Capture exceeded the {deadline_seconds:g}-second hard deadline.",
        )
    finally:
        receive_connection.close()
        # Runs on every exit path, including the deadline kill above. SIGKILL on
        # the process group denies Chrome its own cleanup, so this is the only
        # place the profile it left behind is ever reclaimed.
        sweep_stale_browser_profiles()
