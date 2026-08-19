"""Truthful, bounded browser capture orchestration."""

from __future__ import annotations

import logging
import multiprocessing
import os
import shutil
import signal
import time
from collections.abc import Callable
from dataclasses import replace
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, Protocol, cast

from src.services.browser import Browser
from src.services.capture_models import (
    _MAX_SCREENSHOT_BYTES as _MAX_SCREENSHOT_BYTES,
)
from src.services.capture_models import (
    CaptureConfig as CaptureConfig,
)
from src.services.capture_models import (
    CaptureObservation as CaptureObservation,
)
from src.services.capture_models import (
    CaptureOutcome as CaptureOutcome,
)
from src.services.capture_models import (
    classify_rendered_page as classify_rendered_page,
)
from src.services.capture_models import (
    grab_screenshot as grab_screenshot,
)
from src.services.content_extractor import ContentExtractor

# Redundant alias = an explicit re-export under strict mypy. This module was
# ``describe_exception``'s home until the Selenium navigator needed it too, and
# ``capture`` imports ``navigation`` — so the helper had to move somewhere
# neither imports. Existing callers keep importing it from here.
from src.services.error_detail import describe_exception as describe_exception
from src.services.navigation import Navigator
from src.services.network_policy import PublicNetworkPolicy, UnsafeDestination

logger = logging.getLogger(__name__)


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
