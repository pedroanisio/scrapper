"""Concurrency guards for the PostgreSQL crawl ledger's advisory-lock sections.

``reserve_fetch`` and ``try_acquire_slot`` are read-modify-write: each reads
current state, decides, then writes. Under SQLite they were serialized by
``BEGIN IMMEDIATE``, which locks the whole database. PostgreSQL has no such
database-wide lock, so both take ``pg_advisory_xact_lock`` keyed on the domain.

Every other ledger test drives one caller at a time, which cannot distinguish a
correct lock from a missing one — a single caller never interleaves with itself.
These tests run genuine concurrent callers, each on its own connection (the same
shape as separate worker processes), and assert the invariants that only hold if
the critical section is actually serialized:

* N racing reservations for one domain yield N *distinct* turns, spaced by the
  delay. Without the lock, all N read the same ``last_fetched_at`` and return
  the same turn — the fleet then fires N simultaneous requests at a site it is
  supposed to be pacing.
* N racing acquirers against a limit of K grant exactly K slots. Without the
  lock, all N count the same live-lease total and every one of them inserts.

Both failures are silent: the write succeeds, no error is raised, and the only
symptom is a site being hit harder than the configured policy allows.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pytest

from src.services.crawl_policy import PostgresCrawlLedger

#: Enough concurrency to interleave reliably without making the suite slow.
RACERS = 8


def _run_concurrently(work: Callable[[int], Any], count: int) -> list[Any]:
    """Run ``work`` on ``count`` threads released together, and collect results.

    The barrier matters: without it the threads start staggered and may not
    overlap inside the critical section at all, which would let a missing lock
    pass. Every worker builds its own ledger, so each holds a separate
    connection exactly as separate processes would.
    """
    results: list[Any] = [None] * count
    errors: list[BaseException] = []
    barrier = threading.Barrier(count)

    def target(index: int) -> None:
        try:
            barrier.wait(timeout=30)
            results[index] = work(index)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=target, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not any(t.is_alive() for t in threads), (
        "a ledger worker did not finish; the advisory lock is likely deadlocked"
    )
    if errors:
        raise errors[0]
    return results


def test_racing_reservations_assign_distinct_spaced_turns(
    ledger_connection_factory: Callable[[], Any],
) -> None:
    """Concurrent reservations for one domain must not collide on the same turn."""
    delay = 5.0
    requested_at = 1000.0

    def reserve(_index: int) -> float:
        ledger = PostgresCrawlLedger(ledger_connection_factory)
        return ledger.reserve_fetch("example.com", requested_at=requested_at, delay=delay)

    turns = sorted(_run_concurrently(reserve, RACERS))

    assert len(set(turns)) == RACERS, (
        f"racing reservations returned duplicate turns ({turns}); the read-modify-write "
        "in reserve_fetch interleaved, so several workers would fetch simultaneously"
    )
    # Serialized reservations form an exact ladder: the first caller takes the
    # requested moment and each subsequent one is pushed a further delay out.
    assert turns == [requested_at + delay * step for step in range(RACERS)]


def test_racing_slot_acquisition_never_exceeds_the_limit(
    ledger_connection_factory: Callable[[], Any],
) -> None:
    """Concurrent acquirers must not oversubscribe a domain's slot limit."""
    limit = 3

    def acquire(index: int) -> float | None:
        ledger = PostgresCrawlLedger(ledger_connection_factory)
        return ledger.try_acquire_slot(
            "example.com",
            f"lease-{index}",
            limit=limit,
            now=10.0,
            expires_at=99.0,
        )

    outcomes = _run_concurrently(acquire, RACERS)
    granted = [outcome for outcome in outcomes if outcome is None]

    assert len(granted) == limit, (
        f"{len(granted)} of {RACERS} racing acquirers were granted a slot against a "
        f"limit of {limit}; try_acquire_slot's count-then-insert interleaved"
    )
    # The ledger's own view must agree with what it handed out.
    ledger = PostgresCrawlLedger(ledger_connection_factory)
    assert ledger.active_slot_count("example.com", now=10.0) == limit


def test_the_lock_is_per_domain_not_global(
    ledger_connection_factory: Callable[[], Any],
) -> None:
    """Distinct domains must not serialize against each other.

    A single global lock would also make the assertions above pass while
    throttling the whole fleet to one capture at a time. Each domain here is
    reserved once, so a correct per-domain lock leaves every turn at the
    requested moment; a global lock cannot change that, so this asserts the
    weaker but still meaningful property that concurrent distinct-domain
    reservations neither block nor bleed state into one another.
    """

    def reserve(index: int) -> float:
        ledger = PostgresCrawlLedger(ledger_connection_factory)
        return ledger.reserve_fetch(f"site-{index}.example", requested_at=1000.0, delay=5.0)

    turns = _run_concurrently(reserve, RACERS)

    assert turns == [1000.0] * RACERS, (
        f"reservations for distinct domains influenced one another ({turns}); "
        "the ledger is keying its lock or its rows on the wrong value"
    )


@pytest.mark.parametrize("domain", ["example.com", "sub.example.co.uk", "127.0.0.1"])
def test_advisory_lock_is_released_at_transaction_end(
    ledger_connection_factory: Callable[[], Any], domain: str
) -> None:
    """``pg_advisory_xact_lock`` must not leak past its transaction.

    A leaked lock would not fail the tests above — the first caller succeeds —
    but the next reservation for that domain would block forever. Reserving
    twice in sequence proves the lock was dropped when the transaction ended.
    """
    ledger = PostgresCrawlLedger(ledger_connection_factory)

    first = ledger.reserve_fetch(domain, requested_at=1000.0, delay=5.0)
    second = ledger.reserve_fetch(domain, requested_at=1000.0, delay=5.0)

    assert first == 1000.0
    assert second == 1005.0
