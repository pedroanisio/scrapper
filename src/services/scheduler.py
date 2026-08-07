"""Refetch scheduling: fire due schedules and record one row per attempt.

Why this does not reuse ``src.application.capture_use_cases.capture_and_store``
-----------------------------------------------------------------------------
That use case is built for *first* captures, where identical HTML means the
caller asked for something already held, so it maps a duplicate body to
``CaptureState.FAILED`` with ``error_code="duplicate_content"``. A refetch
scheduler inverts that judgement: revisiting a news homepage every two hours
will usually return byte-identical HTML, and that is a **successful
observation** ("nothing changed at 12:00"), not a failure.

So ``refetch_and_store`` keeps the same durable state machine but treats an
unchanged body as content-addressed reuse: a new ``capture_jobs`` row is always
created and always linked, while the HTML is stored once and shared. Callers get
one independent record per fetch without paying for duplicate bodies.
"""

from __future__ import annotations

import hashlib
import logging
import time
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from src.domain.capture_job import CaptureRecord, CaptureState
from src.domain.schedule import RefetchSchedule, ScheduleRun
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.capture_client import HttpValidators
from src.services.telemetry import capture_context, metrics

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 10


class CapturePort(Protocol):  # pragma: no cover - structural typing contract
    """The capture boundary: render one URL and return typed evidence."""

    def capture(
        self,
        url: str,
        *,
        validators: HttpValidators | None = None,
        capture_id: int | None = None,
    ) -> CaptureObservation: ...


class CrawlGate(Protocol):  # pragma: no cover - structural typing contract
    def wait_for_turn(self, url: str) -> float: ...


class ConcurrencyGate(Protocol):  # pragma: no cover - structural typing contract
    def slot(self, url: str) -> AbstractContextManager[None]: ...


class RefetchDatabase(Protocol):  # pragma: no cover - structural typing contract
    """Durable operations one scheduled refetch needs."""

    def create_capture(self, requested_url: str) -> CaptureRecord: ...
    def get_capture(self, capture_id: int) -> CaptureRecord | None: ...
    def get_latest_capture_for_url(self, requested_url: str) -> CaptureRecord | None: ...
    def transition_capture(
        self,
        capture_id: int,
        state: CaptureState,
        *,
        outcome: CaptureOutcome | None = ...,
        final_url: str | None = ...,
        title: str | None = ...,
        elapsed_seconds: float | None = ...,
        content_sha256: str | None = ...,
        unresolved_resources: tuple[str, ...] | None = ...,
        http_status: int | None = ...,
        etag: str | None = ...,
        last_modified: str | None = ...,
        error_code: str | None = ...,
        message: str | None = ...,
    ) -> CaptureRecord: ...
    def find_content_by_hash(self, url: str, content_sha256: str) -> int | None: ...
    def store_scrap(self, url: str, content: str) -> int | None: ...
    def attach_capture_content(
        self, capture_id: int, content_id: int, observation: CaptureObservation
    ) -> CaptureRecord: ...
    def enqueue_extraction(self, content_id: int) -> int | None: ...


class ScheduleRepository(Protocol):  # pragma: no cover - structural typing contract
    """Durable schedule state and append-only run history."""

    def list_due(self, now: datetime, limit: int) -> list[RefetchSchedule]: ...
    def claim_due(self, now: datetime, limit: int) -> list[RefetchSchedule]: ...
    def complete_claim(self, schedule: RefetchSchedule) -> RefetchSchedule: ...
    def record_run(self, run: ScheduleRun) -> ScheduleRun: ...
    def save(self, schedule: RefetchSchedule) -> RefetchSchedule: ...


@dataclass(frozen=True)
class RefetchResult:
    """Terminal outcome of one scheduled fetch."""

    capture: CaptureRecord
    observation: CaptureObservation
    content_id: int | None = None
    unchanged: bool = False


def _content_hash(observation: CaptureObservation) -> str:
    """Prefer the engine-reported digest, else hash the body locally."""
    if observation.content_sha256:
        return observation.content_sha256
    assert observation.content is not None
    return hashlib.sha256(observation.content.encode("utf-8")).hexdigest()


def refetch_and_store(
    url: str, *, database: RefetchDatabase, gateway: CapturePort
) -> RefetchResult:
    """Capture ``url`` as an independent record, reusing an unchanged body."""
    prior = database.get_latest_capture_for_url(url)
    capture = database.create_capture(url)
    with capture_context(capture.id):
        database.transition_capture(capture.id, CaptureState.NAVIGATING)
        validators = None
        if prior is not None and (prior.etag or prior.last_modified):
            validators = HttpValidators(etag=prior.etag, last_modified=prior.last_modified)
        observation = gateway.capture(url, validators=validators, capture_id=capture.id)
        metrics.observe(
            "capture_render_seconds",
            observation.elapsed_seconds,
            outcome=observation.outcome.value,
        )

    if observation.outcome is CaptureOutcome.NOT_MODIFIED:
        if prior is None or prior.scrap_id is None:
            capture = database.transition_capture(
                capture.id,
                CaptureState.FAILED,
                outcome=observation.outcome,
                final_url=observation.final_url,
                elapsed_seconds=observation.elapsed_seconds,
                http_status=observation.http_status,
                etag=observation.etag,
                last_modified=observation.last_modified,
                error_code="not_modified_without_prior",
                message="The origin returned 304 without reusable prior content.",
            )
            return RefetchResult(capture=capture, observation=observation)
        revalidated = replace(
            observation,
            final_url=observation.final_url or prior.final_url,
            title=prior.title,
            content_sha256=prior.content_sha256,
            etag=observation.etag or prior.etag,
            last_modified=observation.last_modified or prior.last_modified,
        )
        capture = database.attach_capture_content(
            capture.id,
            prior.scrap_id,
            revalidated,
        )
        return RefetchResult(
            capture=capture,
            observation=revalidated,
            content_id=prior.scrap_id,
            unchanged=True,
        )

    if observation.outcome is not CaptureOutcome.CAPTURED:
        terminal_state = (
            CaptureState.AWAITING_HUMAN
            if observation.outcome is CaptureOutcome.CHALLENGE_DETECTED
            else CaptureState.FAILED
        )
        capture = database.transition_capture(
            capture.id,
            terminal_state,
            outcome=observation.outcome,
            final_url=observation.final_url,
            title=observation.title,
            elapsed_seconds=observation.elapsed_seconds,
            content_sha256=observation.content_sha256,
            unresolved_resources=observation.unresolved_resources,
            http_status=observation.http_status,
            etag=observation.etag,
            last_modified=observation.last_modified,
            error_code=observation.error_code,
            message=observation.message,
        )
        return RefetchResult(capture=capture, observation=observation)

    digest = _content_hash(observation)
    existing_id = database.find_content_by_hash(observation.requested_url, digest)

    if existing_id is not None:
        capture = database.attach_capture_content(capture.id, existing_id, observation)
        return RefetchResult(
            capture=capture,
            observation=observation,
            content_id=existing_id,
            unchanged=True,
        )

    assert observation.content is not None
    content_id = database.store_scrap(observation.requested_url, observation.content)
    unchanged = False

    if content_id is None:
        # A concurrent writer stored this exact body between our lookup and
        # insert. Re-resolve so this capture still links to real content.
        content_id = database.find_content_by_hash(observation.requested_url, digest)
        unchanged = content_id is not None

    if content_id is None:
        capture = database.transition_capture(
            capture.id,
            CaptureState.FAILED,
            outcome=observation.outcome,
            final_url=observation.final_url,
            title=observation.title,
            elapsed_seconds=observation.elapsed_seconds,
            content_sha256=digest,
            unresolved_resources=observation.unresolved_resources,
            http_status=observation.http_status,
            etag=observation.etag,
            last_modified=observation.last_modified,
            error_code="content_unavailable",
            message="Captured HTML could not be persisted.",
        )
        return RefetchResult(capture=capture, observation=observation)

    capture = database.attach_capture_content(capture.id, content_id, observation)
    if not unchanged:
        # Only fresh bodies need text extraction; a reused body already has it.
        database.enqueue_extraction(content_id)

    return RefetchResult(
        capture=capture,
        observation=observation,
        content_id=content_id,
        unchanged=unchanged,
    )


class RefetchScheduler:
    """Fire every due schedule once, recording an independent run for each."""

    def __init__(
        self,
        repository: ScheduleRepository,
        *,
        database: RefetchDatabase,
        gateway: CapturePort,
        crawl_policy: CrawlGate | None = None,
        limiter: ConcurrencyGate | None = None,
    ) -> None:
        self.repository = repository
        self.database = database
        self.gateway = gateway
        self.crawl_policy = crawl_policy
        self.limiter = limiter

    def run_due(self, *, now: datetime | None = None, limit: int = DEFAULT_BATCH_SIZE) -> int:
        """Run one bounded sweep; return how many schedules fired."""
        moment = datetime.now(UTC) if now is None else now
        fired = 0

        while fired < limit:
            claimed = self.repository.claim_due(moment, 1)
            if not claimed:
                break
            schedule = claimed[0]
            if schedule.id is None:
                raise ValueError("Cannot run a schedule that has not been persisted")
            self._fire(schedule, moment)
            fired += 1

        return fired

    def _fire(self, schedule: RefetchSchedule, now: datetime) -> None:
        """Fetch one schedule, record the run, and always advance the cadence."""
        assert schedule.id is not None
        try:
            with ExitStack() as stack:
                if self.limiter is not None:
                    slot_started = time.monotonic()
                    stack.enter_context(self.limiter.slot(schedule.url))
                    metrics.observe(
                        "concurrency_slot_wait_seconds",
                        time.monotonic() - slot_started,
                    )
                if self.crawl_policy is not None:
                    waited = self.crawl_policy.wait_for_turn(schedule.url)
                    if waited > 0:
                        logger.info(
                            "Waited %.2fs for scheduled crawl turn on %s",
                            waited,
                            schedule.url,
                        )
                result = refetch_and_store(
                    schedule.url, database=self.database, gateway=self.gateway
                )
        except Exception as exc:  # noqa: BLE001 - one bad site must not stop the sweep
            error_code = type(exc).__name__
            logger.warning(
                "Scheduled refetch of %s raised %s", schedule.url, error_code, exc_info=exc
            )
            self.repository.record_run(
                ScheduleRun.failed(
                    schedule_id=schedule.id,
                    capture_id=None,
                    started_at=now,
                    error_code=error_code,
                    message=str(exc),
                )
            )
        else:
            self.repository.record_run(self._run_from(schedule.id, result, now))

        # The cadence advances whatever happened, so a persistently failing
        # site is retried on its next slot instead of wedging the scheduler.
        self.repository.complete_claim(schedule.mark_run(now))

    @staticmethod
    def _run_from(schedule_id: int, result: RefetchResult, now: datetime) -> ScheduleRun:
        if result.content_id is not None:
            return ScheduleRun.captured(
                schedule_id=schedule_id,
                capture_id=result.capture.id,
                content_id=result.content_id,
                started_at=now,
                unchanged=result.unchanged,
            )
        return ScheduleRun.failed(
            schedule_id=schedule_id,
            capture_id=result.capture.id,
            started_at=now,
            error_code=result.capture.error_code or str(result.observation.outcome),
            message=result.capture.message,
        )
