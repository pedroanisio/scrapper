"""Dual-track engine selection, ordering, and fallback semantics."""

from collections.abc import Sequence

from src.services.capture import CaptureConfig, CaptureObservation, CaptureOutcome
from src.services.capture_engines import (
    CaptureEngine,
    EngineAttempt,
    capture_with_fallback,
    resolve_engine_order,
)


def _observation(
    outcome: CaptureOutcome,
    *,
    url: str = "https://example.com/",
    error_code: str | None = None,
    content: str | None = None,
) -> CaptureObservation:
    return CaptureObservation(
        outcome=outcome,
        requested_url=url,
        final_url=url,
        title="Example",
        elapsed_seconds=0.25,
        content=content,
        error_code=error_code,
    )


def _worker(
    outcome: CaptureOutcome,
    *,
    calls: list[str],
    name: str,
    content: str | None = None,
    error_code: str | None = None,
):
    def worker(url: str, _config: CaptureConfig) -> CaptureObservation:
        calls.append(name)
        return _observation(outcome, url=url, content=content, error_code=error_code)

    return worker


def test_resolve_engine_order_defaults_to_selenium_then_playwright() -> None:
    assert resolve_engine_order("selenium") == (CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT)


def test_resolve_engine_order_inverts_when_playwright_is_primary() -> None:
    assert resolve_engine_order("playwright") == (CaptureEngine.PLAYWRIGHT, CaptureEngine.SELENIUM)


def test_resolve_engine_order_supports_single_engine_tracks() -> None:
    assert resolve_engine_order("selenium_only") == (CaptureEngine.SELENIUM,)
    assert resolve_engine_order("playwright_only") == (CaptureEngine.PLAYWRIGHT,)


def test_successful_primary_never_starts_the_fallback_engine() -> None:
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.CAPTURED, calls=calls, name="selenium", content="<main>ok</main>"
        ),
        CaptureEngine.PLAYWRIGHT: _worker(CaptureOutcome.CAPTURED, calls=calls, name="playwright"),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.engine == CaptureEngine.SELENIUM
    assert calls == ["selenium"]


def test_failed_primary_is_retried_on_the_second_engine() -> None:
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.NAVIGATION_FAILED,
            calls=calls,
            name="selenium",
            error_code="navigation_failed",
        ),
        CaptureEngine.PLAYWRIGHT: _worker(
            CaptureOutcome.CAPTURED, calls=calls, name="playwright", content="<main>ok</main>"
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.engine == CaptureEngine.PLAYWRIGHT
    assert observation.content == "<main>ok</main>"
    assert calls == ["selenium", "playwright"]


def test_fallback_records_the_full_attempt_trail_for_auditability() -> None:
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.CAPTURE_FAILED,
            calls=calls,
            name="selenium",
            error_code="capture_failed",
        ),
        CaptureEngine.PLAYWRIGHT: _worker(
            CaptureOutcome.CAPTURED, calls=calls, name="playwright", content="<main>ok</main>"
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.attempts == (
        EngineAttempt(
            engine=CaptureEngine.SELENIUM,
            outcome=CaptureOutcome.CAPTURE_FAILED,
            error_code="capture_failed",
            elapsed_seconds=0.25,
        ),
        EngineAttempt(
            engine=CaptureEngine.PLAYWRIGHT,
            outcome=CaptureOutcome.CAPTURED,
            error_code=None,
            elapsed_seconds=0.25,
        ),
    )


def test_policy_block_is_terminal_and_must_not_be_retried_on_another_engine() -> None:
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.BLOCKED_BY_POLICY,
            calls=calls,
            name="selenium",
            error_code="unsafe_destination",
        ),
        CaptureEngine.PLAYWRIGHT: _worker(CaptureOutcome.CAPTURED, calls=calls, name="playwright"),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.BLOCKED_BY_POLICY
    assert calls == ["selenium"], "an SSRF block must never be re-attempted by a second engine"


def test_not_modified_is_terminal_and_must_not_start_a_fallback_browser() -> None:
    """A conclusive conditional response must not issue a duplicate navigation."""
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.NOT_MODIFIED,
            calls=calls,
            name="selenium",
        ),
        CaptureEngine.PLAYWRIGHT: _worker(
            CaptureOutcome.CAPTURED,
            calls=calls,
            name="playwright",
            content="<main>stale fallback</main>",
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.NOT_MODIFIED
    assert observation.engine == CaptureEngine.SELENIUM
    assert calls == ["selenium"]


def test_challenge_is_retried_because_engines_present_different_fingerprints() -> None:
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.CHALLENGE_DETECTED,
            calls=calls,
            name="selenium",
            error_code="challenge_detected",
        ),
        CaptureEngine.PLAYWRIGHT: _worker(
            CaptureOutcome.CAPTURED, calls=calls, name="playwright", content="<main>ok</main>"
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert calls == ["selenium", "playwright"]


def test_all_engines_failing_returns_the_last_failure_with_the_whole_trail() -> None:
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.NAVIGATION_FAILED,
            calls=calls,
            name="selenium",
            error_code="navigation_failed",
        ),
        CaptureEngine.PLAYWRIGHT: _worker(
            CaptureOutcome.DEADLINE_EXCEEDED,
            calls=calls,
            name="playwright",
            error_code="capture_deadline_exceeded",
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.DEADLINE_EXCEEDED
    assert observation.engine == CaptureEngine.PLAYWRIGHT
    assert len(observation.attempts) == 2
    assert calls == ["selenium", "playwright"]


def test_deadline_is_split_across_engines_so_the_pair_stays_within_budget() -> None:
    budgets: list[float] = []

    def runner(
        url: str, config: CaptureConfig, *, deadline_seconds: float, worker
    ) -> CaptureObservation:
        budgets.append(deadline_seconds)
        return worker(url, config)

    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.NAVIGATION_FAILED,
            calls=calls,
            name="selenium",
            error_code="navigation_failed",
        ),
        CaptureEngine.PLAYWRIGHT: _worker(
            CaptureOutcome.NAVIGATION_FAILED,
            calls=calls,
            name="playwright",
            error_code="navigation_failed",
        ),
    }

    capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=90,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers=workers,
        runner=runner,
    )

    assert sum(budgets) <= 90
    assert all(budget > 0 for budget in budgets)


def test_engine_whose_worker_raises_at_import_is_skipped() -> None:
    calls: list[str] = []

    def missing_engine(_url: str, _config: CaptureConfig) -> CaptureObservation:
        raise ImportError("playwright is not installed")

    workers = {
        CaptureEngine.PLAYWRIGHT: missing_engine,
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.CAPTURED, calls=calls, name="selenium", content="<main>ok</main>"
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.PLAYWRIGHT, CaptureEngine.SELENIUM),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.engine == CaptureEngine.SELENIUM
    assert observation.attempts[0].error_code == "engine_unavailable"


def test_engine_absent_from_the_worker_registry_is_skipped() -> None:
    """A track naming an engine the deployment does not register must still capture."""
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.CAPTURED, calls=calls, name="selenium", content="<main>ok</main>"
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.PLAYWRIGHT, CaptureEngine.SELENIUM),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.engine == CaptureEngine.SELENIUM
    assert observation.attempts[0] == EngineAttempt(
        engine=CaptureEngine.PLAYWRIGHT,
        outcome=CaptureOutcome.CAPTURE_FAILED,
        error_code="engine_unavailable",
        elapsed_seconds=0.0,
    )
    assert calls == ["selenium"]


def test_runner_crash_is_recorded_and_the_next_engine_still_runs() -> None:
    """A broken engine runtime must not consume the whole capture."""
    calls: list[str] = []

    def runner(url: str, config: CaptureConfig, *, deadline_seconds: float, worker):
        if worker is workers[CaptureEngine.PLAYWRIGHT]:
            raise ImportError("playwright runtime missing")
        return worker(url, config)

    workers = {
        CaptureEngine.PLAYWRIGHT: _worker(CaptureOutcome.CAPTURED, calls=calls, name="playwright"),
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.CAPTURED, calls=calls, name="selenium", content="<main>ok</main>"
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.PLAYWRIGHT, CaptureEngine.SELENIUM),
        workers=workers,
        runner=runner,
    )

    assert observation.outcome is CaptureOutcome.CAPTURED
    assert observation.engine == CaptureEngine.SELENIUM
    assert observation.attempts[0].error_code == "engine_unavailable"
    assert calls == ["selenium"]


def test_every_engine_crashing_reports_no_usable_engine() -> None:
    def runner(_url: str, _config: CaptureConfig, *, deadline_seconds: float, worker):
        raise ImportError("no browser runtime available")

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
        workers=dict.fromkeys(
            (CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
            _worker(CaptureOutcome.CAPTURED, calls=[], name="unused"),
        ),
        runner=runner,
    )

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.error_code == "no_capture_engine_configured"
    assert len(observation.attempts) == 2


def test_single_engine_track_reports_its_own_failure_unchanged() -> None:
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.NAVIGATION_FAILED,
            calls=calls,
            name="selenium",
            error_code="navigation_failed",
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM,),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.NAVIGATION_FAILED
    assert observation.error_code == "navigation_failed"
    assert len(observation.attempts) == 1


def test_engine_provenance_survives_a_no_engine_configuration() -> None:
    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(),
        workers={},
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert observation.outcome is CaptureOutcome.CAPTURE_FAILED
    assert observation.error_code == "no_capture_engine_configured"


def test_attempt_trail_is_a_sequence_of_immutable_records() -> None:
    calls: list[str] = []
    workers = {
        CaptureEngine.SELENIUM: _worker(
            CaptureOutcome.CAPTURED, calls=calls, name="selenium", content="<main>ok</main>"
        ),
    }

    observation = capture_with_fallback(
        "https://example.com/",
        CaptureConfig(),
        deadline_seconds=10,
        engines=(CaptureEngine.SELENIUM,),
        workers=workers,
        runner=lambda url, config, *, deadline_seconds, worker: worker(url, config),
    )

    assert isinstance(observation.attempts, Sequence)
    attempt = observation.attempts[0]
    try:
        attempt.engine = CaptureEngine.PLAYWRIGHT  # type: ignore[misc]
    except Exception:
        return
    raise AssertionError("EngineAttempt must be immutable")
