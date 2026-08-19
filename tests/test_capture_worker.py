"""Capture worker: renders queued jobs off the request path."""

import asyncio
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.domain.capture_job import (
    CAPTURE_QUEUE_TOPIC,
    CaptureRecord,
    CaptureState,
    StoredCapture,
    capture_job_payload,
    parse_capture_job,
)
from src.services.capture import CaptureObservation, CaptureOutcome
from src.services.telemetry import current_capture_id, metrics
from src.workers.capture_worker import process_capture_job, process_message, run_worker


class FakeDatabase:
    """Minimal capture store tracking the transitions a job walks through."""

    def __init__(self, state: CaptureState = CaptureState.QUEUED) -> None:
        self.capture: CaptureRecord | None = CaptureRecord(
            id=3,
            requested_url="https://example.com/",
            final_url=None,
            state=state,
            outcome=None,
            title="",
            elapsed_seconds=0,
            content_sha256=None,
            error_code=None,
            message=None,
            scrap_id=None,
            created_at="2026-08-06T12:00:00+00:00",
            updated_at="2026-08-06T12:00:00+00:00",
        )
        self.transitions: list[CaptureState] = []
        self.stored: list[tuple[str, str]] = []
        self.created: list[str] = []
        self.store_result: int | None = 7
        self.closed = False

    def create_capture(self, requested_url: str) -> CaptureRecord:
        self.created.append(requested_url)
        assert self.capture is not None
        return self.capture

    def get_capture(self, capture_id: int) -> CaptureRecord | None:
        if self.capture is not None and self.capture.id == capture_id:
            return self.capture
        return None

    def claim_capture(self, capture_id: int) -> CaptureRecord | None:
        """Claim the fake queued row with the same one-winner contract as PostgreSQL."""
        capture = self.get_capture(capture_id)
        if capture is None or capture.state is not CaptureState.QUEUED:
            return None
        return self.transition_capture(capture_id, CaptureState.NAVIGATING)

    def transition_capture(
        self, capture_id: int, state: CaptureState, **fields: object
    ) -> CaptureRecord:
        assert self.capture is not None
        values = {key: value for key, value in fields.items() if value is not None}
        self.capture = replace(self.capture, state=state, **values)
        self.transitions.append(state)
        return self.capture

    def complete_capture(
        self,
        capture_id: int,
        observation: CaptureObservation,
        *,
        screenshot_key: str | None = None,
    ) -> StoredCapture | None:
        assert self.capture is not None
        assert observation.content is not None
        self.stored.append((observation.requested_url, observation.content))
        if self.store_result is None:
            return None
        self.capture = replace(
            self.capture, state=CaptureState.CAPTURED, scrap_id=self.store_result
        )
        self.transitions.append(CaptureState.CAPTURED)
        return StoredCapture(content_id=self.store_result, outbox_event_id=11)

    def close(self) -> None:
        self.closed = True


def captured_observation(url: str = "https://example.com/") -> CaptureObservation:
    content = "<p>Hello</p>"
    return CaptureObservation(
        outcome=CaptureOutcome.CAPTURED,
        requested_url=url,
        final_url=url,
        title="Example",
        elapsed_seconds=0.25,
        content_sha256=hashlib.sha256(content.encode()).hexdigest(),
        content=content,
    )


def make_gateway(observation: CaptureObservation | None = None) -> MagicMock:
    gateway = MagicMock()
    gateway.capture.side_effect = lambda url, **_kwargs: observation or captured_observation(url)
    return gateway


def test_worker_renders_a_queued_job_to_captured() -> None:
    database = FakeDatabase()
    gateway = make_gateway()

    process_capture_job(3, "https://example.com/", database, gateway)

    assert database.transitions == [CaptureState.NAVIGATING, CaptureState.CAPTURED]
    assert database.stored == [("https://example.com/", "<p>Hello</p>")]


def test_worker_scopes_rendering_to_capture_id_and_passes_it_to_gateway() -> None:
    observed: list[int | None] = []
    gateway = MagicMock()

    def capture(url: str, **kwargs: object) -> CaptureObservation:
        observed.append(current_capture_id())
        assert kwargs["capture_id"] == 3
        return captured_observation(url)

    gateway.capture.side_effect = capture

    process_capture_job(3, "https://example.com/", FakeDatabase(), gateway)

    assert observed == [3]


def test_worker_reuses_the_queued_record_instead_of_creating_a_second() -> None:
    """POST /scrape already committed the row; a second would orphan the first."""
    database = FakeDatabase()

    process_capture_job(3, "https://example.com/", database, make_gateway())

    assert database.created == []


@pytest.mark.parametrize(
    ("outcome", "expected_state"),
    [
        (CaptureOutcome.CHALLENGE_DETECTED, CaptureState.AWAITING_HUMAN),
        (CaptureOutcome.DEADLINE_EXCEEDED, CaptureState.FAILED),
        (CaptureOutcome.NAVIGATION_FAILED, CaptureState.FAILED),
        (CaptureOutcome.CAPTURE_FAILED, CaptureState.FAILED),
        (CaptureOutcome.BLOCKED_BY_POLICY, CaptureState.FAILED),
    ],
)
def test_worker_records_typed_failures_without_storing_content(
    outcome: CaptureOutcome, expected_state: CaptureState
) -> None:
    database = FakeDatabase()
    observation = CaptureObservation(
        outcome=outcome,
        requested_url="https://example.com/",
        final_url=None,
        elapsed_seconds=1.5,
        error_code=outcome.value,
        message="Capture did not produce an accepted page.",
    )

    process_capture_job(3, "https://example.com/", database, make_gateway(observation))

    assert database.transitions == [CaptureState.NAVIGATING, expected_state]
    assert database.stored == []
    assert database.capture is not None
    assert database.capture.error_code == outcome.value


def test_worker_marks_duplicate_content_as_failed() -> None:
    database = FakeDatabase()
    database.store_result = None

    process_capture_job(3, "https://example.com/", database, make_gateway())

    assert database.capture is not None
    assert database.capture.state is CaptureState.FAILED
    assert database.capture.error_code == "duplicate_content"


def test_worker_never_strands_a_job_in_navigating_when_rendering_raises() -> None:
    """An unexpected crash must still leave a terminal, visible state."""
    database = FakeDatabase()
    gateway = MagicMock()
    gateway.capture.side_effect = RuntimeError("browser died")

    with pytest.raises(RuntimeError):
        process_capture_job(3, "https://example.com/", database, gateway)

    assert database.capture is not None
    assert database.capture.state is CaptureState.FAILED
    assert database.capture.error_code == "RuntimeError"


def test_worker_skips_a_redelivered_job_that_already_reached_a_terminal_state() -> None:
    """At-least-once delivery must not re-render an already-finished capture."""
    database = FakeDatabase(state=CaptureState.CAPTURED)
    gateway = make_gateway()

    process_capture_job(3, "https://example.com/", database, gateway)

    gateway.capture.assert_not_called()
    assert database.transitions == []


def test_worker_drops_a_job_whose_capture_was_deleted() -> None:
    database = FakeDatabase()
    database.capture = None
    gateway = make_gateway()

    process_capture_job(3, "https://example.com/", database, gateway)

    gateway.capture.assert_not_called()


def test_capture_envelope_round_trips() -> None:
    payload = capture_job_payload(event_id=11, capture_id=3, requested_url="https://example.com/")

    job = parse_capture_job(payload.encode())

    assert (job.event_id, job.capture_id) == (11, 3)
    assert job.requested_url == "https://example.com/"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"7",
        b"not json",
        b"\xff\xfe",
        b'{"version":2,"event_id":1,"capture_id":1,"requested_url":"https://a.test/"}',
        b'{"version":1,"event_id":0,"capture_id":1,"requested_url":"https://a.test/"}',
        b'{"version":1,"event_id":1,"capture_id":0,"requested_url":"https://a.test/"}',
        b'{"version":1,"event_id":1,"capture_id":1,"requested_url":""}',
        b'{"version":1,"event_id":1,"capture_id":1}',
    ],
)
def test_malformed_capture_envelopes_are_rejected(body: bytes) -> None:
    with pytest.raises(ValueError, match="Invalid capture dispatch envelope"):
        parse_capture_job(body)


class FakeMessage:
    """One delivery whose ``process`` context mirrors aio_pika's acknowledgement."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.requeue: bool | None = None

    def process(self, requeue: bool = True) -> "FakeMessage":
        self.requeue = requeue
        return self

    async def __aenter__(self) -> "FakeMessage":
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class _NoopDomainLimiter:
    """Stand-in for DomainConcurrencyLimiter that grants every slot immediately."""

    def slot(self, url: str):  # type: ignore[no-untyped-def]
        from contextlib import nullcontext

        return nullcontext()


class _NoopCrawlPolicy:
    """Stand-in for CrawlPolicy that neither waits nor touches the database."""

    def wait_for_turn(self, url: str) -> float:
        return 0.0

    def slot(self, url: str):  # type: ignore[no-untyped-def]
        from contextlib import nullcontext

        return nullcontext()


def run_message(
    monkeypatch: pytest.MonkeyPatch, database: FakeDatabase, gateway: MagicMock, body: bytes
) -> FakeMessage:
    monkeypatch.setattr("src.workers.capture_worker.get_database", lambda: database)
    monkeypatch.setattr("src.workers.capture_worker.get_capture_gateway", lambda: gateway)
    # The crawl policy opens its own PostgreSQL connections; this worker test is
    # about message handling, so neutralize the pacing rather than pace for real.
    monkeypatch.setattr("src.workers.capture_worker.get_crawl_policy", lambda: _NoopCrawlPolicy())
    monkeypatch.setattr(
        "src.workers.capture_worker.get_domain_limiter", lambda: _NoopDomainLimiter()
    )
    message = FakeMessage(body)
    asyncio.run(process_message(message))  # type: ignore[arg-type]
    return message


def test_process_message_renders_the_job_and_closes_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = FakeDatabase()
    payload = capture_job_payload(event_id=11, capture_id=3, requested_url="https://example.com/")

    message = run_message(monkeypatch, database, make_gateway(), payload.encode())

    assert database.transitions == [CaptureState.NAVIGATING, CaptureState.CAPTURED]
    assert database.closed is True
    # A failed render must not be requeued forever; it is recorded as terminal.
    assert message.requeue is False


def test_process_message_closes_the_connection_when_rendering_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = FakeDatabase()
    gateway = MagicMock()
    gateway.capture.side_effect = RuntimeError("browser died")
    payload = capture_job_payload(event_id=11, capture_id=3, requested_url="https://example.com/")

    with pytest.raises(RuntimeError):
        run_message(monkeypatch, database, gateway, payload.encode())

    assert database.closed is True


def test_process_message_applies_configured_shared_politeness_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = FakeDatabase()
    policy = RecordingPolicy()
    limiter = RecordingLimiter()
    monkeypatch.setattr("src.workers.capture_worker.get_database", lambda: database)
    monkeypatch.setattr("src.workers.capture_worker.get_capture_gateway", lambda: make_gateway())
    monkeypatch.setattr("src.workers.capture_worker.get_crawl_policy", lambda: policy)
    monkeypatch.setattr("src.workers.capture_worker.get_domain_limiter", lambda: limiter)
    payload = capture_job_payload(event_id=11, capture_id=3, requested_url="https://example.com/")

    asyncio.run(process_message(FakeMessage(payload.encode())))  # type: ignore[arg-type]

    assert policy.waited_for == ["https://example.com/"]
    assert limiter.events == [
        "acquire:https://example.com/",
        "release:https://example.com/",
    ]


def test_run_worker_consumes_the_capture_topic_with_single_prefetch() -> None:
    """Browsers are heavy: prefetching would stall jobs behind one slow page."""
    channel = MagicMock()
    queue = MagicMock()

    async def declare_queue(name: str, **kwargs: Any) -> MagicMock:
        queue.name = name
        queue.declared_durable = kwargs.get("durable")
        return queue

    async def set_qos(**kwargs: Any) -> None:
        channel.qos = kwargs

    async def consume(callback: Any) -> None:
        queue.callback = callback

    async def make_channel() -> MagicMock:
        return channel

    async def close() -> None:
        connection.closed = True

    channel.declare_queue = declare_queue
    channel.set_qos = set_qos
    queue.consume = consume
    connection = MagicMock()
    connection.channel = make_channel
    connection.close = close

    async def stop() -> None:
        return None

    asyncio.run(run_worker(connection, stop=stop()))

    assert queue.name == CAPTURE_QUEUE_TOPIC
    assert queue.declared_durable is True
    assert channel.qos == {"prefetch_count": 1}
    assert connection.closed is True


# -- politeness: crawl delay (#1) and per-domain concurrency (#3) -------------


class RecordingPolicy:
    """Stands in for CrawlPolicy, recording the order of gate calls."""

    def __init__(self) -> None:
        self.waited_for: list[str] = []

    def wait_for_turn(self, url: str) -> float:
        self.waited_for.append(url)
        return 0.0


class RecordingLimiter:
    """Stands in for DomainConcurrencyLimiter, recording slot lifetimes."""

    def __init__(self) -> None:
        self.events: list[str] = []

    @contextmanager
    def slot(self, url: str) -> Iterator[None]:
        self.events.append(f"acquire:{url}")
        try:
            yield
        finally:
            self.events.append(f"release:{url}")


def test_worker_waits_for_its_crawl_turn_before_rendering() -> None:
    """The delay must be taken before the browser touches the site."""
    database = FakeDatabase()
    gateway = make_gateway()
    policy = RecordingPolicy()

    process_capture_job(3, "https://example.com/", database, gateway, crawl_policy=policy)

    assert policy.waited_for == ["https://example.com/"]
    assert database.transitions == [CaptureState.NAVIGATING, CaptureState.CAPTURED]


def test_worker_holds_a_domain_slot_for_the_whole_render() -> None:
    database = FakeDatabase()
    limiter = RecordingLimiter()
    order: list[str] = []

    def capturing(url: str, **_kwargs: object) -> CaptureObservation:
        order.append("render")
        return captured_observation(url)

    gateway = MagicMock()
    gateway.capture.side_effect = capturing

    process_capture_job(3, "https://example.com/", database, gateway, limiter=limiter)

    assert limiter.events == [
        "acquire:https://example.com/",
        "release:https://example.com/",
    ]
    assert order == ["render"]


def test_worker_releases_the_domain_slot_when_rendering_raises() -> None:
    """A crash must not leak a slot and starve the domain permanently."""
    database = FakeDatabase()
    limiter = RecordingLimiter()
    gateway = MagicMock()
    gateway.capture.side_effect = RuntimeError("render exploded")

    with pytest.raises(RuntimeError, match="render exploded"):
        process_capture_job(3, "https://example.com/", database, gateway, limiter=limiter)

    assert limiter.events[-1] == "release:https://example.com/"


def test_worker_does_not_consume_a_crawl_turn_for_a_job_it_skips() -> None:
    """A redelivered terminal job never touches the network, so it must not pace."""
    database = FakeDatabase(state=CaptureState.READY)
    policy = RecordingPolicy()
    limiter = RecordingLimiter()

    process_capture_job(
        3, "https://example.com/", database, make_gateway(), crawl_policy=policy, limiter=limiter
    )

    assert policy.waited_for == []
    assert limiter.events == []


def test_worker_records_nonzero_crawl_wait_and_capture_duration() -> None:
    class WaitingPolicy(RecordingPolicy):
        def wait_for_turn(self, url: str) -> float:
            super().wait_for_turn(url)
            return 2.5

    metrics.reset()
    try:
        process_capture_job(
            3,
            "https://example.com/",
            FakeDatabase(),
            make_gateway(),
            crawl_policy=WaitingPolicy(),
        )

        rendered = metrics.render_prometheus()
        assert 'capture_render_seconds_count{outcome="captured"} 1' in rendered
    finally:
        metrics.reset()


def test_worker_does_not_consume_a_crawl_turn_for_a_deleted_capture() -> None:
    database = FakeDatabase()
    database.capture = None
    policy = RecordingPolicy()

    process_capture_job(3, "https://example.com/", database, make_gateway(), crawl_policy=policy)

    assert policy.waited_for == []


def test_worker_runs_without_politeness_controls_when_none_are_supplied() -> None:
    """Both gates are optional so existing callers keep working."""
    database = FakeDatabase()

    process_capture_job(3, "https://example.com/", database, make_gateway())

    assert database.transitions == [CaptureState.NAVIGATING, CaptureState.CAPTURED]
