"""Evidence retention and diagnosability across the dual-track capture path.

Three defects observed in production on 2026-08-06/07 are specified here as
executable acceptance criteria.

**1. Acquired evidence must never be discarded** (``capture_engines.py``).
When an earlier engine returns a real, non-terminal observation and a later
engine's runtime is merely unavailable, the orchestrator replaced the real
observation with a synthetic ``no_capture_engine_configured`` failure. That
error code is a false statement about the system — an engine *was* configured,
ran, and classified the page — and it reached the admin UI as a 502. The
observation with the most diagnostic value must survive instead.

**2. Failure messages must name the cause** (``capture.py``,
``playwright_capture.py``). Both engines rendered exceptions as
``f"Capture process failed: {type(exc).__name__}."``, discarding ``str(exc)``.
In production this produced 51 identical ``"Capture process failed:
Exception."`` rows whose real cause — ``BlockingIOError: [Errno 11] Resource
temporarily unavailable``, a container PID-limit exhaustion — was invisible
until a browser was launched by hand. The exception's message must be retained.

**3. Browser-hosting containers must reap orphaned children**
(``docker-compose.yml``). Chromium leaks ~2 unreaped zombies per launch when
PID 1 is ``uvicorn``, which does not reap. At ``pids_limit: 256`` the service
stops being able to fork, and every subsequent capture fails. Verified by
controlled A/B on the same image: without ``--init`` zombies grew 2, 4, 6; with
``--init`` they stayed at 0.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest

from src.db.postgres_db import PostgresDB
from src.services.capture import (
    CaptureConfig,
    CaptureObservation,
    CaptureOutcome,
    CaptureWorker,
    _failure,
    describe_exception,
)
from src.services.capture_engines import (
    CaptureEngine,
    DeadlineRunner,
    capture_with_fallback,
)

COMPOSE = Path("docker-compose.yml")

#: Services that launch real browsers and therefore must reap orphaned
#: Chromium/chromedriver children.
BROWSER_SERVICES = ("capture", "interaction")


def _runner_that_raises_for(*unavailable: CaptureEngine) -> DeadlineRunner:
    """Build a runner whose named engines raise, as a missing runtime does."""

    def runner(
        url: str,
        config: CaptureConfig,
        *,
        deadline_seconds: float,
        worker: CaptureWorker,
    ) -> CaptureObservation:
        engine = getattr(worker, "engine_name", None)
        if engine in {str(item) for item in unavailable}:
            raise ImportError(f"{engine} runtime missing")
        return worker(url, config)

    return runner


def _worker_returning(observation: CaptureObservation, *, engine: CaptureEngine) -> CaptureWorker:
    def worker(_url: str, _config: CaptureConfig) -> CaptureObservation:
        return observation

    worker.engine_name = str(engine)  # type: ignore[attr-defined]
    return worker


def _unused_worker(engine: CaptureEngine) -> CaptureWorker:
    def worker(_url: str, _config: CaptureConfig) -> CaptureObservation:  # pragma: no cover
        raise AssertionError("this engine's worker must never run")

    worker.engine_name = str(engine)  # type: ignore[attr-defined]
    return worker


# ---------------------------------------------------------------------------
# 1. Evidence retention
# ---------------------------------------------------------------------------

CHALLENGE_EVIDENCE = CaptureObservation(
    outcome=CaptureOutcome.CHALLENGE_DETECTED,
    requested_url="https://example.com/",
    final_url="https://example.com/cdn-cgi/challenge",
    title="Just a moment...",
    elapsed_seconds=4.0,
    content_sha256="deadbeef",
    error_code="challenge_detected",
    message="An anti-bot challenge blocked capture.",
)


def test_real_observation_survives_a_later_engine_being_unavailable() -> None:
    """The production defect: Selenium's evidence must not be erased.

    Selenium reaches the site and classifies a challenge; Playwright's runtime is
    absent. The caller must receive Selenium's classification, not a synthetic
    "no capture engine was available" failure.
    """
    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=30,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers={
            CaptureEngine.SELENIUM: _worker_returning(
                CHALLENGE_EVIDENCE, engine=CaptureEngine.SELENIUM
            ),
            CaptureEngine.PLAYWRIGHT: _unused_worker(CaptureEngine.PLAYWRIGHT),
        },
        runner=_runner_that_raises_for(CaptureEngine.PLAYWRIGHT),
    )

    assert observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
    assert observation.error_code == "challenge_detected"
    assert observation.final_url == "https://example.com/cdn-cgi/challenge"
    assert observation.content_sha256 == "deadbeef"
    assert observation.error_code != "no_capture_engine_configured"


def test_surviving_observation_is_attributed_to_the_engine_that_produced_it() -> None:
    """``engine`` must name the engine that actually produced the observation."""
    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=30,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers={
            CaptureEngine.SELENIUM: _worker_returning(
                CHALLENGE_EVIDENCE, engine=CaptureEngine.SELENIUM
            ),
            CaptureEngine.PLAYWRIGHT: _unused_worker(CaptureEngine.PLAYWRIGHT),
        },
        runner=_runner_that_raises_for(CaptureEngine.PLAYWRIGHT),
    )

    assert observation.engine == CaptureEngine.SELENIUM


def test_unavailable_engine_is_still_recorded_in_the_attempt_trail() -> None:
    """Retaining evidence must not hide that the other engine failed to start."""
    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=30,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers={
            CaptureEngine.SELENIUM: _worker_returning(
                CHALLENGE_EVIDENCE, engine=CaptureEngine.SELENIUM
            ),
            CaptureEngine.PLAYWRIGHT: _unused_worker(CaptureEngine.PLAYWRIGHT),
        },
        runner=_runner_that_raises_for(CaptureEngine.PLAYWRIGHT),
    )

    trail = {str(attempt.engine): attempt.error_code for attempt in observation.attempts}
    assert trail[str(CaptureEngine.SELENIUM)] == "challenge_detected"
    assert trail[str(CaptureEngine.PLAYWRIGHT)] == "engine_unavailable"


def test_no_engine_configured_is_reported_only_when_nothing_ran() -> None:
    """The synthetic failure remains correct when no engine produced anything."""
    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=30,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers={
            CaptureEngine.SELENIUM: _unused_worker(CaptureEngine.SELENIUM),
            CaptureEngine.PLAYWRIGHT: _unused_worker(CaptureEngine.PLAYWRIGHT),
        },
        runner=_runner_that_raises_for(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
    )

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.error_code == "no_capture_engine_configured"
    assert len(observation.attempts) == 2


def test_the_richer_of_two_non_terminal_observations_is_returned() -> None:
    """With several real failures, the last engine's observation is still returned.

    Retention must not reorder normal fallback semantics: when every engine
    actually ran, the final engine's observation remains authoritative.
    """
    first = CaptureObservation(
        outcome=CaptureOutcome.NAVIGATION_FAILED,
        requested_url="https://example.com/",
        error_code="navigation_failed",
        elapsed_seconds=1.0,
    )
    second = CaptureObservation(
        outcome=CaptureOutcome.DEADLINE_EXCEEDED,
        requested_url="https://example.com/",
        error_code="capture_deadline_exceeded",
        elapsed_seconds=2.0,
    )

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=30,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers={
            CaptureEngine.SELENIUM: _worker_returning(first, engine=CaptureEngine.SELENIUM),
            CaptureEngine.PLAYWRIGHT: _worker_returning(second, engine=CaptureEngine.PLAYWRIGHT),
        },
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.DEADLINE_EXCEEDED
    assert observation.engine == CaptureEngine.PLAYWRIGHT


def test_evidence_retention_prefers_a_capture_over_a_later_unavailability() -> None:
    """A successful capture is terminal and returns immediately, unchanged."""
    captured = CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url="https://example.com/",
        final_url="https://example.com/",
        content="<main>ok</main>",
        content_sha256="cafe",
        elapsed_seconds=1.5,
    )
    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=30,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers={
            CaptureEngine.SELENIUM: _worker_returning(captured, engine=CaptureEngine.SELENIUM),
            CaptureEngine.PLAYWRIGHT: _unused_worker(CaptureEngine.PLAYWRIGHT),
        },
        runner=_runner_that_raises_for(CaptureEngine.PLAYWRIGHT),
    )
    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.content == "<main>ok</main>"
    assert observation.engine == CaptureEngine.SELENIUM


# ---------------------------------------------------------------------------
# 2. Diagnosable failure messages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exception", "expected_type", "expected_detail"),
    [
        (BlockingIOError(11, "Resource temporarily unavailable"), "BlockingIOError", "Errno 11"),
        (ImportError("No module named 'playwright'"), "ImportError", "playwright"),
        (RuntimeError("Connection closed while reading from the driver"), "RuntimeError", "driver"),
    ],
)
def test_describe_exception_retains_type_and_message(
    exception: BaseException, expected_type: str, expected_detail: str
) -> None:
    """The exception type alone is not diagnosable; the message must survive."""
    described = describe_exception(exception)
    assert expected_type in described
    assert expected_detail in described


@pytest.mark.parametrize(
    "secret_bearing",
    [
        "https://user:s3cret@example.com/page failed to load",
        "auth failed for https://admin:hunter2@internal.example.com/",
    ],
)
def test_describe_exception_redacts_embedded_credentials(secret_bearing: str) -> None:
    """Diagnostic detail must never carry credentials into the database or UI.

    The pre-existing design withheld ``str(exc)`` entirely to guarantee this.
    Retaining the detail is only acceptable if secrets are stripped from it, so
    userinfo in any URL the exception echoes must not survive.
    """
    described = describe_exception(RuntimeError(secret_bearing))
    assert "s3cret" not in described
    assert "hunter2" not in described
    assert "example.com" in described, "redaction must not destroy the whole message"


@pytest.mark.parametrize(
    "credential_text",
    [
        "credential=do-not-return",
        "password=hunter2",
        "authorization: Bearer abc.def.ghi",
        "api_key=sk-live-0123456789",
        "token=ghp_abcdefghijklmnop",
        "secret: topsecretvalue",
    ],
)
def test_describe_exception_redacts_credential_bearing_keys(credential_text: str) -> None:
    """Key-value secrets in free-form exception text must be masked."""
    described = describe_exception(RuntimeError(credential_text))
    for leaked in (
        "do-not-return",
        "hunter2",
        "abc.def.ghi",
        "sk-live-0123456789",
        "ghp_abcdefghijklmnop",
        "topsecretvalue",
    ):
        assert leaked not in described, f"{leaked!r} leaked via {credential_text!r}"


def test_describe_exception_keeps_the_type_when_everything_is_redacted() -> None:
    """Even a fully redacted message must still identify the exception type."""
    described = describe_exception(RuntimeError("password=hunter2"))
    assert "RuntimeError" in described


def test_describe_exception_handles_an_empty_message() -> None:
    """An exception with no message must still yield its type, with no dangling colon."""
    described = describe_exception(RuntimeError())
    assert "RuntimeError" in described
    assert not described.rstrip(".").endswith(":")


def test_describe_exception_bounds_a_pathological_message() -> None:
    """A huge message must be truncated: this string is persisted per capture row."""
    described = describe_exception(RuntimeError("x" * 10_000))
    assert len(described) <= 512


def test_failure_message_names_the_blocking_io_cause() -> None:
    """The production case: PID exhaustion must be legible in the stored message."""
    observation = _failure(
        CaptureOutcome.CAPTURE_FAILED,
        "https://example.com/",
        started=0.0,
        clock=lambda: 1.0,
        error_code="capture_failed",
        message=f"Capture process failed: "
        f"{describe_exception(BlockingIOError(11, 'Resource temporarily unavailable'))}",
    )
    assert observation.message is not None
    assert "BlockingIOError" in observation.message
    assert "Errno 11" in observation.message


# ---------------------------------------------------------------------------
# 3. Container child-process reaping
# ---------------------------------------------------------------------------


def _compose_service_block(service: str) -> str:
    """Return the raw YAML block for one top-level compose service."""
    text = COMPOSE.read_text(encoding="utf-8")
    match = re.search(
        rf"^  {re.escape(service)}:\n(.*?)(?=^  \S|\Z)", text, re.MULTILINE | re.DOTALL
    )
    assert match, f"service {service!r} not found in {COMPOSE}"
    return match.group(1)


def test_compose_declares_the_browser_services() -> None:
    """Guard the guard: a renamed service would make the checks below vacuous."""
    for service in BROWSER_SERVICES:
        assert _compose_service_block(service).strip(), f"{service} block is empty"


@pytest.mark.parametrize("service", BROWSER_SERVICES)
def test_browser_service_reaps_orphaned_children(service: str) -> None:
    """Every browser-hosting service must run an init process as PID 1.

    Without it, ``uvicorn`` is PID 1 and does not reap orphaned Chromium
    children. They accumulate as zombies (~2 per launch) until ``pids_limit`` is
    exhausted, after which every capture fails to fork.
    """
    block = _compose_service_block(service)
    assert re.search(r"^\s+init:\s*true\s*$", block, re.MULTILINE), (
        f"service {service!r} launches browsers but does not set `init: true`, so "
        "orphaned Chromium children are never reaped and will exhaust pids_limit."
    )


@pytest.mark.parametrize("service", BROWSER_SERVICES)
def test_browser_service_keeps_a_pid_ceiling(service: str) -> None:
    """``init: true`` fixes the leak; ``pids_limit`` remains the safety ceiling."""
    block = _compose_service_block(service)
    # Accept either a literal or a ${VAR:-default} substitution: the capture
    # service sizes its ceiling from CAPTURE_MAX_CONCURRENCY (pids_limit counts
    # threads, ~100 per concurrent render), so the effective value is the
    # default in the substitution. What must not regress is the ceiling itself.
    match = re.search(r"^\s+pids_limit:\s*(?:\$\{[A-Z_]+:-(\d+)\}|(\d+))\s*$", block, re.MULTILINE)
    assert match, f"service {service!r} must keep an explicit pids_limit"
    effective = int(match.group(1) or match.group(2))
    assert effective >= 64, f"service {service!r} pids_limit={effective} is too low for a browser"


# ---------------------------------------------------------------------------
# 4. Integration paths — the retained evidence must reach every consumer
# ---------------------------------------------------------------------------


def test_retained_evidence_reaches_the_capture_service_response() -> None:
    """The HTTP surface must report the real outcome, not the synthetic failure.

    This is the end-to-end form of the production bug: the admin UI rendered
    ``[502] No capture engine was available`` for a page an engine had actually
    classified. The response must now carry the real classification plus the
    full attempt trail.
    """
    from src.capture_app import CaptureServiceResponse

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=30,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers={
            CaptureEngine.SELENIUM: _worker_returning(
                CHALLENGE_EVIDENCE, engine=CaptureEngine.SELENIUM
            ),
            CaptureEngine.PLAYWRIGHT: _unused_worker(CaptureEngine.PLAYWRIGHT),
        },
        runner=_runner_that_raises_for(CaptureEngine.PLAYWRIGHT),
    )

    payload = CaptureServiceResponse.from_observation(observation).model_dump(mode="json")

    assert payload["outcome"] == CaptureOutcome.CHALLENGE_DETECTED.value
    assert payload["error_code"] == "challenge_detected"
    assert payload["engine"] == CaptureEngine.SELENIUM.value
    assert [attempt["engine"] for attempt in payload["attempts"]] == ["selenium", "playwright"]
    assert payload["attempts"][1]["error_code"] == "engine_unavailable"


def test_retained_challenge_body_is_still_discarded() -> None:
    """Retention must not resurrect a challenge body into persistence.

    ``classify_rendered_page`` deliberately drops the body for a challenge.
    Keeping the observation alive must not smuggle that content downstream.
    """
    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=30,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers={
            CaptureEngine.SELENIUM: _worker_returning(
                CHALLENGE_EVIDENCE, engine=CaptureEngine.SELENIUM
            ),
            CaptureEngine.PLAYWRIGHT: _unused_worker(CaptureEngine.PLAYWRIGHT),
        },
        runner=_runner_that_raises_for(CaptureEngine.PLAYWRIGHT),
    )
    assert observation.content is None
    assert observation.content_sha256 == "deadbeef", "the digest is still evidence"


def test_browser_construction_failure_is_reported_with_its_cause() -> None:
    """The exact production path: PID exhaustion while constructing the browser.

    ``browser_factory`` is invoked outside ``capture_page``'s ``try`` block, so a
    construction failure propagates to the ``_capture_child`` boundary. That
    boundary must render it as a typed observation naming the real cause — this
    is where the 51 opaque rows were produced.
    """
    from src.services.capture import _capture_child

    class _Connection:
        def __init__(self) -> None:
            self.sent: CaptureObservation | None = None

        def send(self, value: object) -> None:
            self.sent = value  # type: ignore[assignment]

        def close(self) -> None:
            return None

    def worker(_url: str, _config: CaptureConfig) -> CaptureObservation:
        raise BlockingIOError(11, "Resource temporarily unavailable")

    connection = _Connection()
    _capture_child(connection, worker, "https://example.com/", CaptureConfig())  # type: ignore[arg-type]

    observation = connection.sent
    assert observation is not None
    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.message is not None
    assert "BlockingIOError" in observation.message
    assert "Errno 11" in observation.message


def test_rest_and_mcp_expose_the_same_diagnosable_failure_fields() -> None:
    """REST and MCP must report failures through the same fields.

    An operator debugging via the API and an agent debugging via MCP must see
    the same ``error_code``/``message`` pair, or one surface silently loses the
    cause the other can act on.
    """
    from src.api.schemas import CaptureMetadataResponse
    from src.mcp_server.server import _capture_payload

    rest_fields = set(CaptureMetadataResponse.model_fields)
    for field in ("error_code", "message"):
        assert field in rest_fields, f"REST capture metadata is missing {field!r}"

    # The MCP payload is a plain dict; assert on a constructed record instead.
    from datetime import UTC, datetime

    from src.domain.capture_job import CaptureRecord, CaptureState

    record = CaptureRecord(
        id=1,
        requested_url="https://example.com/",
        final_url=None,
        state=CaptureState.FAILED,
        outcome=CaptureOutcome.CAPTURE_FAILED,
        title="",
        elapsed_seconds=0.5,
        content_sha256=None,
        error_code="capture_failed",
        message="Capture process failed: BlockingIOError: "
        "[Errno 11] Resource temporarily unavailable",
        scrap_id=None,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    payload = _capture_payload(record)
    assert payload["error_code"] == "capture_failed"
    assert "BlockingIOError" in payload["message"]
    assert "Errno 11" in payload["message"]


def test_diagnosable_message_survives_database_persistence(
    new_database: Callable[[], PostgresDB], tmp_path: Path
) -> None:
    """A redacted, diagnosable failure message must round-trip through the store.

    The message is only useful if an operator can read it back from the capture
    row, which is where the 51 opaque ``"Exception."`` rows were observed.
    """
    from src.domain.capture_job import CaptureState

    database = new_database()
    try:
        capture, _event_id = database.enqueue_capture("https://example.com/")
        assert capture.id is not None
        detail = describe_exception(BlockingIOError(11, "Resource temporarily unavailable"))
        # QUEUED -> NAVIGATING -> FAILED is the legal path; a capture can only
        # fail after it has been dispatched.
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        database.transition_capture(
            capture.id,
            CaptureState.FAILED,
            outcome=CaptureOutcome.CAPTURE_FAILED,
            error_code="capture_failed",
            message=f"Capture process failed: {detail}",
        )
        stored = database.get_capture(capture.id)
        assert stored is not None
        assert stored.message is not None
        assert "BlockingIOError" in stored.message
        assert "Errno 11" in stored.message
    finally:
        database.close()
