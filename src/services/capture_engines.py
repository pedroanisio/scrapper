"""Dual-track capture: independent rendering engines with ordered fallback.

Two browser stacks fail for different reasons — a driver crash, a protocol
mismatch, or an engine-specific fingerprint check will stop one and not the
other. Attempting a second engine after the first returns a non-terminal
failure therefore raises the probability of acquiring the page, at the cost of
one extra browser launch on the failure path only.

Terminal outcomes are never re-attempted. A network-policy block is a decision
about the *destination*, not about the engine that discovered it: retrying it on
a second engine would issue a second request to an address the policy already
refused, converting a containment guarantee into a retry loop.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from src.services.capture import (
    CaptureConfig,
    CaptureObservation,
    CaptureOutcome,
    capture_page,
    capture_with_deadline,
)
from src.services.error_detail import describe_exception
from src.services.playwright_capture import capture_page_playwright

logger = logging.getLogger(__name__)


class CaptureEngine(StrEnum):
    """Rendering engine that produced a capture attempt."""

    SELENIUM = "selenium"
    PLAYWRIGHT = "playwright"


@dataclass(frozen=True)
class EngineAttempt:
    """One engine's terminal result, retained so fallbacks stay auditable."""

    engine: CaptureEngine
    outcome: CaptureOutcome
    error_code: str | None
    elapsed_seconds: float


#: Outcomes that must not be retried on another engine. A policy block is a
#: property of the destination; re-attempting it would re-issue the request. A
#: 304 is already a conclusive answer to the conditional navigation, so a
#: fallback would issue a duplicate request and could overwrite that evidence.
TERMINAL_OUTCOMES = frozenset(
    {
        CaptureOutcome.CAPTURED,
        CaptureOutcome.BLOCKED_BY_POLICY,
        CaptureOutcome.NOT_MODIFIED,
    }
)

#: Engine order per configured track. The first entry is the primary.
_ENGINE_TRACKS: Mapping[str, tuple[CaptureEngine, ...]] = {
    "selenium": (CaptureEngine.SELENIUM, CaptureEngine.PLAYWRIGHT),
    "playwright": (CaptureEngine.PLAYWRIGHT, CaptureEngine.SELENIUM),
    "selenium_only": (CaptureEngine.SELENIUM,),
    "playwright_only": (CaptureEngine.PLAYWRIGHT,),
}

DEFAULT_WORKERS: Mapping[CaptureEngine, Callable[[str, CaptureConfig], CaptureObservation]] = {
    CaptureEngine.SELENIUM: capture_page,
    CaptureEngine.PLAYWRIGHT: capture_page_playwright,
}

type DeadlineRunner = Callable[..., CaptureObservation]


def resolve_engine_order(track: str) -> tuple[CaptureEngine, ...]:
    """Return the ordered engines for a configured capture track."""
    return _ENGINE_TRACKS[track]


def _engine_budget(remaining_engines: int, remaining_seconds: float, fair_share: float) -> float:
    """Bound one engine's deadline so the whole track stays inside one budget.

    Each engine gets at most an equal share of the original deadline, and never
    more than what is actually left. Without both bounds a two-engine fallback
    could take twice the configured hard deadline, silently doubling the
    worst-case latency the API promises.
    """
    return max(0.0, min(fair_share, remaining_seconds / max(1, remaining_engines)))


def capture_with_fallback(
    url: str,
    config: CaptureConfig,
    *,
    deadline_seconds: float,
    engines: Sequence[CaptureEngine],
    workers: Mapping[CaptureEngine, Callable[[str, CaptureConfig], CaptureObservation]] = (
        DEFAULT_WORKERS
    ),
    runner: DeadlineRunner = capture_with_deadline,
) -> CaptureObservation:
    """Attempt each engine in order until one succeeds or a terminal outcome lands."""
    attempts: list[EngineAttempt] = []
    # The most recent observation an engine actually produced, paired with the
    # engine that produced it. Kept separately from the loop so an engine whose
    # runtime is merely unavailable cannot erase acquired evidence: reporting
    # "no capture engine was available" after an engine ran and classified the
    # page is a false statement about the system.
    acquired: tuple[CaptureEngine, CaptureObservation] | None = None
    remaining = deadline_seconds
    fair_share = deadline_seconds / max(1, len(engines))

    for index, engine in enumerate(engines):
        worker = workers.get(engine)
        budget = _engine_budget(len(engines) - index, remaining, fair_share)
        if worker is None:
            attempts.append(
                EngineAttempt(
                    engine=engine,
                    outcome=CaptureOutcome.CAPTURE_FAILED,
                    error_code="engine_unavailable",
                    elapsed_seconds=0.0,
                )
            )
            continue

        try:
            observation = runner(url, config, deadline_seconds=budget, worker=worker)
        except Exception as exc:
            # An engine whose runtime is absent or broken must not fail the
            # capture while another engine remains untried — and must not
            # discard what an earlier engine already established.
            logger.warning("Capture engine %s unavailable: %s", engine, describe_exception(exc))
            attempts.append(
                EngineAttempt(
                    engine=engine,
                    outcome=CaptureOutcome.CAPTURE_FAILED,
                    error_code="engine_unavailable",
                    elapsed_seconds=0.0,
                )
            )
            continue

        attempts.append(
            EngineAttempt(
                engine=engine,
                outcome=observation.outcome,
                error_code=observation.error_code,
                elapsed_seconds=observation.elapsed_seconds,
            )
        )
        remaining = max(0.0, remaining - observation.elapsed_seconds)
        acquired = (engine, observation)

        if observation.outcome in TERMINAL_OUTCOMES:
            return replace(observation, engine=engine, attempts=tuple(attempts))
        logger.info(
            "Capture engine %s returned %s for %s; trying the next engine",
            engine,
            observation.outcome,
            url,
        )

    if acquired is None:
        # Only reachable when no engine produced an observation at all.
        return CaptureObservation(
            outcome=CaptureOutcome.CAPTURE_FAILED,
            requested_url=url,
            error_code="no_capture_engine_configured",
            message="No capture engine was available to attempt this URL.",
            attempts=tuple(attempts),
        )
    producing_engine, retained = acquired
    return replace(retained, engine=producing_engine, attempts=tuple(attempts))
