"""Politeness gate: per-domain crawl delay (#1) and concurrency limit (#3).

The corpus recommendation this implements is behavioural, not cosmetic: pace
requests to one domain and cap how many run at once, so a capture fleet cannot
overwhelm a small site. Spacing alone is insufficient — N workers that each
wait the delay and then fire together still produce a burst — so the two
controls are one policy.
"""

import threading
from collections.abc import Callable
from typing import Any

import pytest

from src.services.crawl_policy import (
    CrawlPolicy,
    DomainConcurrencyLimiter,
    PostgresCrawlLedger,
    registrable_domain,
)
from src.services.telemetry import metrics


class FakeClock:
    """Monotonic clock the test advances explicitly."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def ledger(ledger_connection_factory: Callable[[], Any]) -> PostgresCrawlLedger:
    return PostgresCrawlLedger(ledger_connection_factory)


# -- domain identity ---------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://valor.globo.com/carreira/noticia/x.ghtml", "globo.com"),
        ("https://www.estadao.com.br/a", "estadao.com.br"),
        ("http://estadao.com.br/b", "estadao.com.br"),
        ("https://sub.deep.example.org/c", "example.org"),
        ("https://example.org:8443/d", "example.org"),
    ],
)
def test_registrable_domain_groups_subdomains_under_one_site(url: str, expected: str) -> None:
    """Pacing must be per site, not per hostname: subdomains share infrastructure."""
    assert registrable_domain(url) == expected


def test_registrable_domain_handles_hosts_without_a_public_suffix() -> None:
    assert registrable_domain("http://localhost/x") == "localhost"
    assert registrable_domain("http://192.168.1.1/x") == "192.168.1.1"


# -- #1 crawl delay ----------------------------------------------------------


def test_first_request_to_a_domain_is_not_delayed(
    ledger: PostgresCrawlLedger, clock: FakeClock
) -> None:
    policy = CrawlPolicy(ledger=ledger, default_delay=5.0, clock=clock.time, sleeper=clock.sleep)

    waited = policy.wait_for_turn("https://example.org/first")

    assert waited == 0.0
    assert clock.slept == []


def test_second_request_to_the_same_domain_waits_the_remaining_delay(
    ledger: PostgresCrawlLedger, clock: FakeClock
) -> None:
    policy = CrawlPolicy(ledger=ledger, default_delay=5.0, clock=clock.time, sleeper=clock.sleep)
    policy.wait_for_turn("https://example.org/first")
    clock.now += 2.0  # only part of the delay has elapsed

    waited = policy.wait_for_turn("https://example.org/second")

    assert waited == pytest.approx(3.0)
    assert clock.slept == [pytest.approx(3.0)]


def test_nonzero_crawl_wait_is_recorded_as_a_metric(
    ledger: PostgresCrawlLedger, clock: FakeClock
) -> None:
    metrics.reset()
    try:
        policy = CrawlPolicy(
            ledger=ledger,
            default_delay=5.0,
            clock=clock.time,
            sleeper=clock.sleep,
        )
        policy.wait_for_turn("https://example.org/first")

        policy.wait_for_turn("https://example.org/second")

        assert "crawl_delay_wait_seconds_sum 5.0" in metrics.render_prometheus()
    finally:
        metrics.reset()


def test_no_wait_once_the_delay_has_already_elapsed(
    ledger: PostgresCrawlLedger, clock: FakeClock
) -> None:
    policy = CrawlPolicy(ledger=ledger, default_delay=5.0, clock=clock.time, sleeper=clock.sleep)
    policy.wait_for_turn("https://example.org/first")
    clock.now += 9.0

    assert policy.wait_for_turn("https://example.org/second") == 0.0
    assert clock.slept == []


def test_different_domains_do_not_delay_each_other(
    ledger: PostgresCrawlLedger, clock: FakeClock
) -> None:
    policy = CrawlPolicy(ledger=ledger, default_delay=5.0, clock=clock.time, sleeper=clock.sleep)
    policy.wait_for_turn("https://example.org/a")

    assert policy.wait_for_turn("https://other.test/a") == 0.0
    assert clock.slept == []


def test_subdomains_of_one_site_share_the_delay(
    ledger: PostgresCrawlLedger, clock: FakeClock
) -> None:
    policy = CrawlPolicy(ledger=ledger, default_delay=5.0, clock=clock.time, sleeper=clock.sleep)
    policy.wait_for_turn("https://valor.globo.com/a")
    clock.now += 1.0

    assert policy.wait_for_turn("https://g1.globo.com/b") == pytest.approx(4.0)


def test_a_zero_delay_disables_pacing(ledger: PostgresCrawlLedger, clock: FakeClock) -> None:
    policy = CrawlPolicy(ledger=ledger, default_delay=0.0, clock=clock.time, sleeper=clock.sleep)
    policy.wait_for_turn("https://example.org/a")

    assert policy.wait_for_turn("https://example.org/b") == 0.0
    assert clock.slept == []


def test_a_site_specific_delay_overrides_the_default(
    ledger: PostgresCrawlLedger, clock: FakeClock
) -> None:
    """Leaves room for a robots.txt Crawl-delay to be supplied later (#2)."""
    policy = CrawlPolicy(
        ledger=ledger,
        default_delay=5.0,
        clock=clock.time,
        sleeper=clock.sleep,
        delay_for_domain=lambda domain: 20.0 if domain == "slow.test" else None,
    )
    policy.wait_for_turn("https://slow.test/a")
    clock.now += 1.0

    assert policy.wait_for_turn("https://slow.test/b") == pytest.approx(19.0)


# -- the ledger is shared across processes -----------------------------------


def test_the_ledger_persists_across_policy_instances(
    ledger: PostgresCrawlLedger,
    ledger_connection_factory: Callable[[], Any],
    clock: FakeClock,
) -> None:
    """Workers are separate processes; an in-memory timer would not pace them."""
    first = CrawlPolicy(ledger=ledger, default_delay=5.0, clock=clock.time, sleeper=clock.sleep)
    first.wait_for_turn("https://example.org/a")
    clock.now += 1.0

    reopened = PostgresCrawlLedger(ledger_connection_factory)
    second = CrawlPolicy(ledger=reopened, default_delay=5.0, clock=clock.time, sleeper=clock.sleep)

    assert second.wait_for_turn("https://example.org/b") == pytest.approx(4.0)


def test_the_ledger_records_the_time_the_turn_was_taken_not_requested(
    ledger: PostgresCrawlLedger, clock: FakeClock
) -> None:
    """After waiting, the next turn is measured from the end of the wait."""
    policy = CrawlPolicy(ledger=ledger, default_delay=5.0, clock=clock.time, sleeper=clock.sleep)
    policy.wait_for_turn("https://example.org/a")
    policy.wait_for_turn("https://example.org/b")  # sleeps 5.0, clock now 1005

    assert policy.wait_for_turn("https://example.org/c") == pytest.approx(5.0)


def test_atomic_reservations_assign_distinct_turns_across_policy_instances(
    ledger_connection_factory: Callable[[], Any], clock: FakeClock
) -> None:
    """Two processes racing at one timestamp must not reserve the same turn."""
    first = PostgresCrawlLedger(ledger_connection_factory)
    second = PostgresCrawlLedger(ledger_connection_factory)

    first_turn = first.reserve_fetch("example.org", requested_at=clock.time(), delay=5.0)
    second_turn = second.reserve_fetch("example.org", requested_at=clock.time(), delay=5.0)

    assert first_turn == pytest.approx(1000.0)
    assert second_turn == pytest.approx(1005.0)


# -- robots Crawl-delay directive channel ------------------------------------


def test_crawl_delay_directive_absent_by_default(ledger: PostgresCrawlLedger) -> None:
    assert ledger.get_crawl_delay("example.com") is None


def test_crawl_delay_directive_roundtrips_and_upserts(ledger: PostgresCrawlLedger) -> None:
    ledger.set_crawl_delay("example.com", 7.0)
    assert ledger.get_crawl_delay("example.com") == pytest.approx(7.0)
    ledger.set_crawl_delay("example.com", 3.0)
    assert ledger.get_crawl_delay("example.com") == pytest.approx(3.0)


def test_crawl_delay_directive_is_shared_across_ledger_instances(
    ledger_connection_factory: Callable[[], Any],
) -> None:
    PostgresCrawlLedger(ledger_connection_factory).set_crawl_delay("example.com", 4.0)
    assert PostgresCrawlLedger(ledger_connection_factory).get_crawl_delay(
        "example.com"
    ) == pytest.approx(4.0)


def test_capture_worker_policy_honors_the_stricter_of_default_and_robots_delay(
    ledger_connection_factory: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The capture worker slows a domain to its robots Crawl-delay, never below."""
    from src.workers import capture_worker

    monkeypatch.setattr(
        capture_worker,
        "build_crawl_ledger",
        lambda _settings: PostgresCrawlLedger(ledger_connection_factory),
    )
    monkeypatch.setattr(capture_worker.settings, "crawl_delay_seconds", 5.0)
    capture_worker.get_crawl_ledger.cache_clear()
    capture_worker.get_crawl_policy.cache_clear()
    try:
        capture_worker.get_crawl_ledger().set_crawl_delay("slow.org", 30.0)
        capture_worker.get_crawl_ledger().set_crawl_delay("fast.org", 1.0)
        policy = capture_worker.get_crawl_policy()
        assert policy.delay_for("slow.org") == pytest.approx(30.0)  # robots is stricter
        assert policy.delay_for("fast.org") == pytest.approx(5.0)  # our floor is stricter
        assert policy.delay_for("unknown.org") == pytest.approx(5.0)  # no directive
    finally:
        capture_worker.get_crawl_ledger.cache_clear()
        capture_worker.get_crawl_policy.cache_clear()


# -- #3 concurrency limit ----------------------------------------------------


def test_concurrency_limiter_admits_up_to_the_limit(ledger: PostgresCrawlLedger) -> None:
    limiter = DomainConcurrencyLimiter(max_per_domain=2)

    with limiter.slot("https://example.org/a"), limiter.slot("https://example.org/b"):
        assert limiter.in_flight("example.org") == 2


def test_concurrency_limiter_blocks_the_request_over_the_limit(
    ledger: PostgresCrawlLedger,
) -> None:
    limiter = DomainConcurrencyLimiter(max_per_domain=1)
    admitted = threading.Event()
    released = threading.Event()
    third_entered = threading.Event()

    def hold() -> None:
        with limiter.slot("https://example.org/a"):
            admitted.set()
            released.wait(timeout=2)

    def contend() -> None:
        with limiter.slot("https://example.org/b"):
            third_entered.set()

    holder = threading.Thread(target=hold)
    holder.start()
    assert admitted.wait(timeout=2)

    contender = threading.Thread(target=contend)
    contender.start()
    # The second caller must not get in while the first holds the only slot.
    assert not third_entered.wait(timeout=0.3)

    released.set()
    contender.join(timeout=2)
    holder.join(timeout=2)
    assert third_entered.is_set()


def test_concurrency_limiter_scopes_slots_per_domain(ledger: PostgresCrawlLedger) -> None:
    limiter = DomainConcurrencyLimiter(max_per_domain=1)

    with limiter.slot("https://example.org/a"), limiter.slot("https://other.test/a"):
        assert limiter.in_flight("example.org") == 1
        assert limiter.in_flight("other.test") == 1


def test_concurrency_slot_is_released_even_when_the_capture_raises(
    ledger: PostgresCrawlLedger,
) -> None:
    limiter = DomainConcurrencyLimiter(max_per_domain=1)

    with (
        pytest.raises(RuntimeError, match="capture exploded"),
        limiter.slot("https://example.org/a"),
    ):
        raise RuntimeError("capture exploded")

    assert limiter.in_flight("example.org") == 0
    with limiter.slot("https://example.org/b"):
        assert limiter.in_flight("example.org") == 1


def test_a_zero_or_negative_limit_means_unlimited(ledger: PostgresCrawlLedger) -> None:
    limiter = DomainConcurrencyLimiter(max_per_domain=0)

    with limiter.slot("https://example.org/a"), limiter.slot("https://example.org/b"):
        assert limiter.in_flight("example.org") == 2


def test_shared_ledger_serializes_slots_across_limiter_instances(
    ledger: PostgresCrawlLedger,
) -> None:
    first = DomainConcurrencyLimiter(max_per_domain=1, ledger=ledger, lease_ttl=5.0)
    second = DomainConcurrencyLimiter(max_per_domain=1, ledger=ledger, lease_ttl=5.0)
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()

    def hold_first() -> None:
        with first.slot("https://www.example.org/a"):
            first_entered.set()
            release_first.wait(timeout=2)

    def contend() -> None:
        with second.slot("https://api.example.org/b"):
            second_entered.set()

    owner = threading.Thread(target=hold_first)
    contender = threading.Thread(target=contend)
    owner.start()
    assert first_entered.wait(timeout=2)
    contender.start()
    assert not second_entered.wait(timeout=0.3)

    release_first.set()
    owner.join(timeout=2)
    contender.join(timeout=2)
    assert second_entered.is_set()


def test_expired_shared_slot_is_recovered_after_worker_crash(
    ledger: PostgresCrawlLedger, clock: FakeClock
) -> None:
    assert (
        ledger.try_acquire_slot(
            "example.org", "dead-worker", limit=1, now=clock.time(), expires_at=1005.0
        )
        is None
    )
    sleeps: list[float] = []

    def advance(seconds: float) -> None:
        sleeps.append(seconds)
        clock.sleep(seconds)

    limiter = DomainConcurrencyLimiter(
        max_per_domain=1,
        ledger=ledger,
        lease_ttl=5.0,
        clock=clock.time,
        sleeper=advance,
        lease_id_factory=lambda: "replacement-worker",
    )

    with limiter.slot("https://example.org/recovered"):
        assert ledger.active_slot_count("example.org", now=clock.time()) == 1

    assert sum(sleeps) == pytest.approx(5.0)
    assert ledger.active_slot_count("example.org", now=clock.time()) == 0
