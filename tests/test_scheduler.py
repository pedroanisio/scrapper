"""Tests for the refetch scheduler service and the per-run capture use case."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from src.domain.capture_job import CaptureRecord, CaptureState
from src.domain.schedule import RefetchSchedule, ScheduleRun, ScheduleRunOutcome
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.capture_client import HttpValidators
from src.services.scheduler import RefetchScheduler, refetch_and_store


def at(spec: str) -> datetime:
    return datetime.fromisoformat(spec).replace(tzinfo=UTC)


class FakeDatabase:
    """In-memory stand-in recording the durable calls the scheduler makes."""

    def __init__(
        self,
        *,
        existing_bodies: dict[str, int] | None = None,
        latest_capture: CaptureRecord | None = None,
    ) -> None:
        self.captures: dict[int, CaptureRecord] = {}
        self.next_capture_id = 1
        self.next_content_id = 100
        # sha256 -> content_id for bodies already stored.
        self.bodies = dict(existing_bodies or {})
        self.enqueued: list[int] = []
        self.linked: list[tuple[int, int]] = []
        self.closed = False
        self.latest_capture = latest_capture

    def _record(self, capture_id: int, url: str, state: CaptureState, **kwargs: object) -> None:
        self.captures[capture_id] = CaptureRecord(
            id=capture_id,
            requested_url=url,
            final_url=kwargs.get("final_url"),  # type: ignore[arg-type]
            state=state,
            outcome=kwargs.get("outcome"),  # type: ignore[arg-type]
            title=str(kwargs.get("title", "")),
            elapsed_seconds=float(kwargs.get("elapsed_seconds", 0.0)),  # type: ignore[arg-type]
            content_sha256=kwargs.get("content_sha256"),  # type: ignore[arg-type]
            error_code=kwargs.get("error_code"),  # type: ignore[arg-type]
            message=kwargs.get("message"),  # type: ignore[arg-type]
            scrap_id=kwargs.get("scrap_id"),  # type: ignore[arg-type]
            created_at=at("2026-08-06T00:00:00"),
            updated_at=at("2026-08-06T00:00:00"),
            unresolved_resources=kwargs.get("unresolved_resources", ()),  # type: ignore[arg-type]
            http_status=kwargs.get("http_status"),  # type: ignore[arg-type]
            etag=kwargs.get("etag"),  # type: ignore[arg-type]
            last_modified=kwargs.get("last_modified"),  # type: ignore[arg-type]
        )

    def create_capture(self, requested_url: str) -> CaptureRecord:
        capture_id = self.next_capture_id
        self.next_capture_id += 1
        self._record(capture_id, requested_url, CaptureState.QUEUED)
        return self.captures[capture_id]

    def get_capture(self, capture_id: int) -> CaptureRecord | None:
        return self.captures.get(capture_id)

    def get_latest_capture_for_url(self, requested_url: str) -> CaptureRecord | None:
        if self.latest_capture is None or self.latest_capture.requested_url != requested_url:
            return None
        return self.latest_capture

    def transition_capture(
        self, capture_id: int, state: CaptureState, **kwargs: object
    ) -> CaptureRecord:
        current = self.captures[capture_id]
        self._record(capture_id, current.requested_url, state, scrap_id=current.scrap_id, **kwargs)
        return self.captures[capture_id]

    def find_content_by_hash(self, url: str, content_sha256: str) -> int | None:
        return self.bodies.get(content_sha256)

    def store_scrap(self, url: str, content: str) -> int | None:
        content_id = self.next_content_id
        self.next_content_id += 1
        return content_id

    def attach_capture_content(
        self, capture_id: int, content_id: int, observation: CaptureObservation
    ) -> CaptureRecord:
        self.linked.append((capture_id, content_id))
        current = self.captures[capture_id]
        self._record(
            capture_id,
            current.requested_url,
            CaptureState.CAPTURED,
            outcome=observation.outcome,
            final_url=observation.final_url,
            title=observation.title,
            elapsed_seconds=observation.elapsed_seconds,
            content_sha256=observation.content_sha256,
            scrap_id=content_id,
            unresolved_resources=observation.unresolved_resources,
            http_status=observation.http_status,
            etag=observation.etag,
            last_modified=observation.last_modified,
        )
        return self.captures[capture_id]

    def enqueue_extraction(self, content_id: int) -> int | None:
        self.enqueued.append(content_id)
        return len(self.enqueued)


class FakeGateway:
    """Capture boundary returning scripted observations in order."""

    def __init__(self, *observations: CaptureObservation) -> None:
        self.queue = list(observations)
        self.urls: list[str] = []
        self.validators: list[HttpValidators | None] = []
        self.capture_ids: list[int | None] = []

    def capture(
        self,
        url: str,
        *,
        validators: HttpValidators | None = None,
        capture_id: int | None = None,
    ) -> CaptureObservation:
        self.urls.append(url)
        self.validators.append(validators)
        self.capture_ids.append(capture_id)
        return self.queue.pop(0)


class FakeScheduleRepository:
    """In-memory schedule store recording persisted runs and advances."""

    def __init__(self, *schedules: RefetchSchedule) -> None:
        self.schedules = {s.id: s for s in schedules}
        self.runs: list[ScheduleRun] = []
        self.saved: list[RefetchSchedule] = []
        self.claimed: list[RefetchSchedule] = []

    def list_due(self, now: datetime, limit: int) -> list[RefetchSchedule]:
        due = [s for s in self.schedules.values() if s.is_due(now)]
        return sorted(due, key=lambda s: s.id or 0)[:limit]

    def claim_due(self, now: datetime, limit: int) -> list[RefetchSchedule]:
        claimed = self.list_due(now, limit)
        self.claimed.extend(claimed)
        return claimed

    def record_run(self, run: ScheduleRun) -> ScheduleRun:
        self.runs.append(run)
        return run

    def save(self, schedule: RefetchSchedule) -> RefetchSchedule:
        assert schedule.id is not None
        self.schedules[schedule.id] = schedule
        self.saved.append(schedule)
        return schedule

    def complete_claim(self, schedule: RefetchSchedule) -> RefetchSchedule:
        return self.save(schedule)


def captured(
    url: str,
    content: str,
    sha: str,
    *,
    unresolved_resources: tuple[str, ...] = (),
) -> CaptureObservation:
    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=url,
        final_url=url,
        title="Estadao",
        elapsed_seconds=1.5,
        content_sha256=sha,
        content=content,
        unresolved_resources=unresolved_resources,
    )


URL = "https://www.estadao.com.br"


class TestRefetchAndStore:
    """Every refetch yields its own capture row, changed body or not."""

    def test_new_content_stores_a_body_and_enqueues_extraction(self) -> None:
        database = FakeDatabase()
        gateway = FakeGateway(
            captured(
                URL,
                "<html>a</html>",
                "sha-a",
                unresolved_resources=("https://dead.example/tracker.js",),
            )
        )

        result = refetch_and_store(URL, database=database, gateway=gateway)

        assert result.capture.state is CaptureState.CAPTURED
        assert result.unchanged is False
        assert result.content_id == 100
        assert database.enqueued == [100]
        assert database.linked == [(1, 100)]
        assert gateway.capture_ids == [1]
        assert result.capture.unresolved_resources == ("https://dead.example/tracker.js",)

    def test_unchanged_content_reuses_the_existing_body(self) -> None:
        # The whole point of the design decision: an unchanged refetch is a
        # successful, independent capture that shares the stored HTML.
        database = FakeDatabase(existing_bodies={"sha-a": 7})
        gateway = FakeGateway(captured(URL, "<html>a</html>", "sha-a"))

        result = refetch_and_store(URL, database=database, gateway=gateway)

        assert result.capture.state is CaptureState.CAPTURED
        assert result.unchanged is True
        assert result.content_id == 7
        assert database.linked == [(1, 7)]

    def test_unchanged_content_does_not_re_enqueue_extraction(self) -> None:
        # Text was already extracted for this body; re-extracting is waste.
        database = FakeDatabase(existing_bodies={"sha-a": 7})
        gateway = FakeGateway(captured(URL, "<html>a</html>", "sha-a"))

        refetch_and_store(URL, database=database, gateway=gateway)

        assert database.enqueued == []

    def test_not_modified_reuses_prior_content_and_sends_both_validators(self) -> None:
        prior = CaptureRecord(
            id=41,
            requested_url=URL,
            final_url=URL,
            state=CaptureState.CAPTURED,
            outcome=CaptureOutcome.CAPTURED,
            title="Estadao",
            elapsed_seconds=1.0,
            content_sha256="sha-a",
            error_code=None,
            message=None,
            scrap_id=7,
            created_at=at("2026-08-05T10:00:00"),
            updated_at=at("2026-08-05T10:00:00"),
            http_status=200,
            etag='W/"edition-7"',
            last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
        )
        database = FakeDatabase(latest_capture=prior)
        gateway = FakeGateway(
            CaptureObservation(
                outcome=CaptureOutcome.NOT_MODIFIED,
                requested_url=URL,
                final_url=URL,
                http_status=304,
                etag='W/"edition-7"',
            )
        )

        result = refetch_and_store(URL, database=database, gateway=gateway)

        assert gateway.validators == [
            HttpValidators(
                etag='W/"edition-7"',
                last_modified="Wed, 21 Oct 2015 07:28:00 GMT",
            )
        ]
        assert result.unchanged is True
        assert result.content_id == 7
        assert result.capture.http_status == 304
        assert database.linked == [(1, 7)]
        assert database.enqueued == []

    def test_not_modified_without_prior_content_fails_closed(self) -> None:
        database = FakeDatabase()
        gateway = FakeGateway(
            CaptureObservation(
                outcome=CaptureOutcome.NOT_MODIFIED,
                requested_url=URL,
                http_status=304,
            )
        )

        result = refetch_and_store(URL, database=database, gateway=gateway)

        assert result.capture.state is CaptureState.FAILED
        assert result.capture.error_code == "not_modified_without_prior"
        assert result.content_id is None

    def test_two_refetches_produce_two_independent_captures(self) -> None:
        database = FakeDatabase()
        gateway = FakeGateway(
            captured(URL, "<html>a</html>", "sha-a"),
            captured(URL, "<html>a</html>", "sha-a"),
        )

        first = refetch_and_store(URL, database=database, gateway=gateway)
        database.bodies["sha-a"] = first.content_id or 0
        second = refetch_and_store(URL, database=database, gateway=gateway)

        assert first.capture.id != second.capture.id
        assert first.unchanged is False
        assert second.unchanged is True
        assert second.content_id == first.content_id

    def test_challenge_lands_in_awaiting_human_state(self) -> None:
        database = FakeDatabase()
        gateway = FakeGateway(
            CaptureObservation(
                outcome=CaptureOutcome.CHALLENGE_DETECTED,
                requested_url=URL,
                error_code="challenge_detected",
                message="Just a moment",
                unresolved_resources=("https://dead.example/challenge.js",),
            )
        )

        result = refetch_and_store(URL, database=database, gateway=gateway)

        assert result.capture.state is CaptureState.AWAITING_HUMAN
        assert result.content_id is None
        assert result.capture.unresolved_resources == ("https://dead.example/challenge.js",)

    def test_navigation_failure_lands_in_failed_state(self) -> None:
        database = FakeDatabase()
        gateway = FakeGateway(
            CaptureObservation(
                outcome=CaptureOutcome.NAVIGATION_FAILED,
                requested_url=URL,
                error_code="navigation_failed",
                message="timeout",
            )
        )

        result = refetch_and_store(URL, database=database, gateway=gateway)

        assert result.capture.state is CaptureState.FAILED
        assert result.content_id is None

    def test_store_race_falls_back_to_the_winning_body(self) -> None:
        # A concurrent writer inserted the same body between our lookup and
        # insert; the capture must still succeed against the winner's row.
        class RacingDatabase(FakeDatabase):
            def store_scrap(self, url: str, content: str) -> int | None:
                return None

        database = RacingDatabase()
        database.bodies = {}
        gateway = FakeGateway(captured(URL, "<html>a</html>", "sha-a"))

        calls = {"n": 0}
        original = database.find_content_by_hash

        def find(url: str, sha: str) -> int | None:
            calls["n"] += 1
            return 55 if calls["n"] > 1 else original(url, sha)

        database.find_content_by_hash = find  # type: ignore[method-assign]

        result = refetch_and_store(URL, database=database, gateway=gateway)

        assert result.content_id == 55
        assert result.unchanged is True

    def test_unstorable_body_fails_the_capture(self) -> None:
        class BrokenDatabase(FakeDatabase):
            def store_scrap(self, url: str, content: str) -> int | None:
                return None

        database = BrokenDatabase()
        gateway = FakeGateway(captured(URL, "<html>a</html>", "sha-a"))

        result = refetch_and_store(URL, database=database, gateway=gateway)

        assert result.capture.state is CaptureState.FAILED
        assert result.capture.error_code == "content_unavailable"

    def test_hashes_the_body_when_the_engine_reports_no_digest(self) -> None:
        # Not every engine fills content_sha256; dedup must still work, so the
        # digest is computed locally from the body.
        import hashlib

        body = "<html>a</html>"
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        database = FakeDatabase(existing_bodies={digest: 31})
        gateway = FakeGateway(
            CaptureObservation(
                outcome=CaptureOutcome.CAPTURED,
                requested_url=URL,
                final_url=URL,
                title="Estadao",
                elapsed_seconds=1.0,
                content_sha256=None,
                content=body,
            )
        )

        result = refetch_and_store(URL, database=database, gateway=gateway)

        assert result.unchanged is True
        assert result.content_id == 31


class TestRefetchScheduler:
    """The scheduler fires due schedules and always advances them."""

    def make(self, cron: str = "0 */2 * * *", schedule_id: int = 1) -> RefetchSchedule:
        base = RefetchSchedule.create(url=URL, cron=cron, now=at("2026-08-06T09:15:00"))
        return RefetchSchedule(
            url=base.url,
            cron=base.cron,
            next_run_at=base.next_run_at,
            enabled=True,
            id=schedule_id,
        )

    def test_runs_a_due_schedule_and_records_the_run(self) -> None:
        repository = FakeScheduleRepository(self.make())
        database = FakeDatabase()
        gateway = FakeGateway(captured(URL, "<html>a</html>", "sha-a"))
        scheduler = RefetchScheduler(repository, database=database, gateway=gateway)

        fired = scheduler.run_due(now=at("2026-08-06T10:00:00"))

        assert fired == 1
        assert gateway.urls == [URL]
        assert len(repository.runs) == 1
        assert repository.runs[0].outcome is ScheduleRunOutcome.CAPTURED
        assert repository.runs[0].schedule_id == 1
        assert [schedule.id for schedule in repository.claimed] == [1]

    def test_skips_schedules_that_are_not_due(self) -> None:
        repository = FakeScheduleRepository(self.make())
        database = FakeDatabase()
        gateway = FakeGateway()
        scheduler = RefetchScheduler(repository, database=database, gateway=gateway)

        assert scheduler.run_due(now=at("2026-08-06T09:30:00")) == 0
        assert repository.runs == []

    def test_advances_next_run_after_firing(self) -> None:
        repository = FakeScheduleRepository(self.make())
        database = FakeDatabase()
        gateway = FakeGateway(captured(URL, "<html>a</html>", "sha-a"))
        scheduler = RefetchScheduler(repository, database=database, gateway=gateway)

        scheduler.run_due(now=at("2026-08-06T10:00:00"))

        assert repository.schedules[1].next_run_at == at("2026-08-06T12:00:00")
        assert repository.schedules[1].last_run_at == at("2026-08-06T10:00:00")

    def test_records_an_unchanged_run(self) -> None:
        repository = FakeScheduleRepository(self.make())
        database = FakeDatabase(existing_bodies={"sha-a": 7})
        gateway = FakeGateway(captured(URL, "<html>a</html>", "sha-a"))
        scheduler = RefetchScheduler(repository, database=database, gateway=gateway)

        scheduler.run_due(now=at("2026-08-06T10:00:00"))

        assert repository.runs[0].unchanged is True
        assert repository.runs[0].content_id == 7

    def test_records_a_failed_run_and_still_advances(self) -> None:
        # A failing site must not wedge the schedule; the cadence continues.
        repository = FakeScheduleRepository(self.make())
        database = FakeDatabase()
        gateway = FakeGateway(
            CaptureObservation(
                outcome=CaptureOutcome.NAVIGATION_FAILED,
                requested_url=URL,
                error_code="navigation_failed",
            )
        )
        scheduler = RefetchScheduler(repository, database=database, gateway=gateway)

        fired = scheduler.run_due(now=at("2026-08-06T10:00:00"))

        assert fired == 1
        assert repository.runs[0].outcome is ScheduleRunOutcome.FAILED
        assert repository.schedules[1].next_run_at == at("2026-08-06T12:00:00")

    def test_capture_crash_is_contained_and_schedule_advances(self) -> None:
        # An unexpected exception must not abort the whole sweep.
        class ExplodingGateway:
            def capture(
                self,
                url: str,
                *,
                validators: HttpValidators | None = None,
                capture_id: int | None = None,
            ) -> CaptureObservation:
                raise RuntimeError("boom")

        repository = FakeScheduleRepository(self.make())
        database = FakeDatabase()
        scheduler = RefetchScheduler(repository, database=database, gateway=ExplodingGateway())

        fired = scheduler.run_due(now=at("2026-08-06T10:00:00"))

        assert fired == 1
        assert repository.runs[0].outcome is ScheduleRunOutcome.FAILED
        assert repository.runs[0].error_code == "RuntimeError"
        assert repository.schedules[1].next_run_at == at("2026-08-06T12:00:00")

    def test_one_slow_schedule_does_not_block_the_others(self) -> None:
        repository = FakeScheduleRepository(self.make(schedule_id=1), self.make(schedule_id=2))
        database = FakeDatabase()

        class PartlyFailingGateway:
            def __init__(self) -> None:
                self.calls = 0

            def capture(
                self,
                url: str,
                *,
                validators: HttpValidators | None = None,
                capture_id: int | None = None,
            ) -> CaptureObservation:
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("boom")
                return captured(URL, "<html>b</html>", "sha-b")

        scheduler = RefetchScheduler(repository, database=database, gateway=PartlyFailingGateway())

        fired = scheduler.run_due(now=at("2026-08-06T10:00:00"))

        assert fired == 2
        assert [r.outcome for r in repository.runs] == [
            ScheduleRunOutcome.FAILED,
            ScheduleRunOutcome.CAPTURED,
        ]

    def test_respects_the_batch_limit(self) -> None:
        repository = FakeScheduleRepository(
            self.make(schedule_id=1), self.make(schedule_id=2), self.make(schedule_id=3)
        )
        database = FakeDatabase()
        gateway = FakeGateway(
            captured(URL, "<html>a</html>", "sha-a"),
            captured(URL, "<html>b</html>", "sha-b"),
        )
        scheduler = RefetchScheduler(repository, database=database, gateway=gateway)

        fired = scheduler.run_due(now=at("2026-08-06T10:00:00"), limit=2)

        assert fired == 2

    def test_schedule_without_id_is_rejected(self) -> None:
        unsaved = RefetchSchedule.create(url=URL, cron="0 */2 * * *", now=at("2026-08-06T09:00:00"))
        repository = FakeScheduleRepository(unsaved)
        database = FakeDatabase()
        scheduler = RefetchScheduler(repository, database=database, gateway=FakeGateway())

        with pytest.raises(ValueError, match="persisted"):
            scheduler.run_due(now=at("2026-08-06T10:00:00"))

    def test_scheduled_refetch_uses_the_same_domain_gates_as_queued_capture(self) -> None:
        repository = FakeScheduleRepository(self.make())
        database = FakeDatabase()
        events: list[str] = []

        class Policy:
            def wait_for_turn(self, url: str) -> float:
                events.append(f"delay:{url}")
                return 0.0

        class Limiter:
            @contextmanager
            def slot(self, url: str) -> Iterator[None]:
                events.append(f"acquire:{url}")
                try:
                    yield
                finally:
                    events.append(f"release:{url}")

        class Gateway(FakeGateway):
            def capture(
                self,
                url: str,
                *,
                validators: HttpValidators | None = None,
                capture_id: int | None = None,
            ) -> CaptureObservation:
                events.append(f"render:{url}")
                return super().capture(url, validators=validators, capture_id=capture_id)

        scheduler = RefetchScheduler(
            repository,
            database=database,
            gateway=Gateway(captured(URL, "<html>a</html>", "sha-a")),
            crawl_policy=Policy(),
            limiter=Limiter(),
        )

        assert scheduler.run_due(now=at("2026-08-06T10:00:00")) == 1
        assert events == [
            f"acquire:{URL}",
            f"delay:{URL}",
            f"render:{URL}",
            f"release:{URL}",
        ]
