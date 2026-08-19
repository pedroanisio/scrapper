"""PostgreSQL capture ownership under concurrent queue delivery."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from src.db.postgres_db import PostgresDB
from src.domain.capture_job import CaptureRecord, CaptureState


def test_exactly_one_connection_claims_a_queued_capture(
    new_database: Callable[[], PostgresDB],
) -> None:
    """Two deliveries may race, but exactly one may acquire render ownership."""
    first = new_database()
    second = new_database()
    capture = first.create_capture("https://example.com/")
    start = Barrier(2)

    def claim(database: PostgresDB) -> CaptureRecord | None:
        start.wait()
        return database.claim_capture(capture.id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, (first, second)))

    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    winner = winners[0]
    assert winner is not None
    assert winner.state is CaptureState.NAVIGATING
    persisted = first.get_capture(capture.id)
    assert persisted is not None
    assert persisted.state is CaptureState.NAVIGATING
    assert [transition.to_state for transition in first.get_capture_transitions(capture.id)] == [
        CaptureState.QUEUED,
        CaptureState.NAVIGATING,
    ]
