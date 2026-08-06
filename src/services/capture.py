"""Truthful, bounded browser capture orchestration."""

from __future__ import annotations

import hashlib
import multiprocessing
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from multiprocessing.connection import Connection
from typing import Any, Protocol, cast

from src.services.browser import Browser
from src.services.content_extractor import ContentExtractor
from src.services.navigation import Navigator
from src.services.network_policy import PublicNetworkPolicy, UnsafeDestination


class CaptureOutcome(StrEnum):
    """Terminal classification for one bounded capture attempt."""

    CAPTURED = "captured"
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


_CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "security verification",
)
_CHALLENGE_BODY_MARKERS = (
    "_cf_chl_opt",
    "cf-chl-",
    "/cdn-cgi/challenge-platform/",
    "challenge-platform",
)


def classify_rendered_page(
    *,
    requested_url: str,
    final_url: str,
    title: str,
    content: str,
    elapsed_seconds: float,
) -> CaptureObservation:
    """Classify rendered evidence and discard challenge bodies."""
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    lowered_title = title.lower()
    lowered_content = content.lower()
    challenged = any(marker in lowered_title for marker in _CHALLENGE_TITLE_MARKERS) or any(
        marker in lowered_content for marker in _CHALLENGE_BODY_MARKERS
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
        )
    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=requested_url,
        final_url=final_url,
        title=title[:200],
        elapsed_seconds=elapsed_seconds,
        content_sha256=digest,
        content=content,
    )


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
                content=content,
                elapsed_seconds=max(0.0, clock() - started),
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
            accepted_observation = replace(
                accepted_observation, unresolved_resources=unresolved
            )
        return accepted_observation
    except Exception as exc:
        return _failure(
            CaptureOutcome.CAPTURE_FAILED,
            url,
            started=started,
            clock=clock,
            error_code="capture_failed",
            message=f"Capture process failed: {type(exc).__name__}.",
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
            message=f"Capture child failed: {type(exc).__name__}.",
        )
    try:
        connection.send(observation)
    finally:
        connection.close()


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
