"""Politeness controls for outbound capture traffic.

Two behavioural limits, applied together because either alone is insufficient:

* **Crawl delay** — minimum spacing between consecutive captures of one site.
* **Concurrency limit** — maximum captures of one site running at once.
  Spacing without a concurrency cap still permits a burst, because N workers
  can each wait the delay independently and then fire simultaneously.

Both are keyed by registrable domain rather than hostname: ``valor.globo.com``
and ``g1.globo.com`` are served by shared infrastructure, so pacing them
separately would multiply the load a site actually sees.

The delay ledger is persisted in SQLite because capture workers are separate
processes. An in-memory timestamp would pace one worker while the fleet as a
whole ignored the limit entirely.
"""

import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from src.services.telemetry import metrics

# Suffixes whose final two labels are still a public suffix, so the
# registrable domain needs the third label ("estadao.com.br", not "com.br").
_MULTI_LABEL_SUFFIXES = frozenset(
    {
        "com.br",
        "com.au",
        "co.uk",
        "org.uk",
        "gov.uk",
        "ac.uk",
        "co.jp",
        "or.jp",
        "co.nz",
        "co.za",
        "com.ar",
        "com.mx",
        "gov.br",
        "org.br",
        "net.br",
        "edu.br",
    }
)

type Clock = Callable[[], float]
type Sleeper = Callable[[float], None]
type DomainDelay = Callable[[str], float | None]


def registrable_domain(url: str) -> str:
    """Return the site key a URL belongs to, collapsing subdomains."""
    host = (urlsplit(url).hostname or "").lower().strip(".")
    if not host:
        return ""
    labels = host.split(".")
    if len(labels) < 3:
        return host
    # An IP literal has no registrable domain; pace it by the literal itself.
    if all(label.isdigit() for label in labels):
        return host
    if ".".join(labels[-2:]) in _MULTI_LABEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


class SqliteCrawlLedger:
    """Cross-process record of when each domain was last fetched."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS crawl_ledger ("
                "domain TEXT PRIMARY KEY, last_fetched_at REAL NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS crawl_leases ("
                "domain TEXT NOT NULL, lease_id TEXT NOT NULL, "
                "expires_at REAL NOT NULL, PRIMARY KEY (domain, lease_id))"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS ix_crawl_leases_expiry "
                "ON crawl_leases(domain, expires_at)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS domain_directives ("
                "domain TEXT PRIMARY KEY, crawl_delay REAL, updated_at REAL NOT NULL)"
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level="IMMEDIATE")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def last_fetched_at(self, domain: str) -> float | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT last_fetched_at FROM crawl_ledger WHERE domain = ?", (domain,)
            ).fetchone()
        return float(row[0]) if row else None

    def record_fetch(self, domain: str, at: float) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO crawl_ledger (domain, last_fetched_at) VALUES (?, ?) "
                "ON CONFLICT(domain) DO UPDATE SET last_fetched_at = excluded.last_fetched_at",
                (domain, at),
            )

    def reserve_fetch(self, domain: str, *, requested_at: float, delay: float) -> float:
        """Atomically reserve and persist this process's earliest fetch time."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT last_fetched_at FROM crawl_ledger WHERE domain = ?", (domain,)
            ).fetchone()
            previous = float(row[0]) if row else None
            reserved_at = (
                requested_at if previous is None else max(requested_at, previous + max(0.0, delay))
            )
            connection.execute(
                "INSERT INTO crawl_ledger (domain, last_fetched_at) VALUES (?, ?) "
                "ON CONFLICT(domain) DO UPDATE SET last_fetched_at = excluded.last_fetched_at",
                (domain, reserved_at),
            )
        return reserved_at

    def set_crawl_delay(self, domain: str, delay: float) -> None:
        """Persist a domain's robots.txt Crawl-delay for the capture worker.

        The extraction worker discovers the directive while expanding a page;
        the capture worker reads it back through ``get_crawl_delay`` to pace
        that domain. Sharing it through the ledger is what carries the value
        across the two processes.
        """
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO domain_directives (domain, crawl_delay, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(domain) DO UPDATE SET "
                "crawl_delay = excluded.crawl_delay, updated_at = excluded.updated_at",
                (domain, delay, time.time()),
            )

    def get_crawl_delay(self, domain: str) -> float | None:
        """Return a domain's recorded robots.txt Crawl-delay, if any."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT crawl_delay FROM domain_directives WHERE domain = ?", (domain,)
            ).fetchone()
        return None if row is None or row[0] is None else float(row[0])

    def try_acquire_slot(
        self,
        domain: str,
        lease_id: str,
        *,
        limit: int,
        now: float,
        expires_at: float,
    ) -> float | None:
        """Acquire one shared slot, or return the earliest current expiry."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM crawl_leases WHERE domain = ? AND expires_at <= ?",
                (domain, now),
            )
            row = connection.execute(
                "SELECT COUNT(*), MIN(expires_at) FROM crawl_leases WHERE domain = ?",
                (domain,),
            ).fetchone()
            assert row is not None
            if int(row[0]) >= limit:
                return float(row[1])
            connection.execute(
                "INSERT INTO crawl_leases (domain, lease_id, expires_at) VALUES (?, ?, ?)",
                (domain, lease_id, expires_at),
            )
        return None

    def release_slot(self, domain: str, lease_id: str) -> None:
        """Release one shared slot; safe after lease expiry or repeated cleanup."""
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM crawl_leases WHERE domain = ? AND lease_id = ?",
                (domain, lease_id),
            )

    def active_slot_count(self, domain: str, *, now: float) -> int:
        """Return non-expired shared leases for diagnostics and tests."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM crawl_leases WHERE domain = ? AND expires_at <= ?",
                (domain, now),
            )
            row = connection.execute(
                "SELECT COUNT(*) FROM crawl_leases WHERE domain = ?", (domain,)
            ).fetchone()
        assert row is not None
        return int(row[0])


class CrawlPolicy:
    """Space consecutive captures of one site by at least the crawl delay."""

    def __init__(
        self,
        *,
        ledger: SqliteCrawlLedger,
        default_delay: float,
        clock: Clock = time.time,
        sleeper: Sleeper = time.sleep,
        delay_for_domain: DomainDelay | None = None,
    ) -> None:
        self._ledger = ledger
        self._default_delay = max(0.0, default_delay)
        self._clock = clock
        self._sleeper = sleeper
        self._delay_for_domain = delay_for_domain
        self._local_lock = threading.Lock()

    def delay_for(self, domain: str) -> float:
        """Return the delay this domain is subject to, site override first."""
        if self._delay_for_domain is not None:
            override = self._delay_for_domain(domain)
            if override is not None:
                return max(0.0, override)
        return self._default_delay

    def wait_for_turn(self, url: str) -> float:
        """Block until this URL's domain may be fetched; return seconds waited."""
        domain = registrable_domain(url)
        if not domain:
            return 0.0
        with self._local_lock:
            delay = self.delay_for(domain)
            requested_at = self._clock()
            reserved_at = self._ledger.reserve_fetch(domain, requested_at=requested_at, delay=delay)
            waited = max(0.0, reserved_at - requested_at)
            metrics.observe("crawl_delay_wait_seconds", waited)
            if waited > 0:
                self._sleeper(waited)
            return waited


class DomainConcurrencyLimiter:
    """Cap simultaneous in-flight captures per registrable domain."""

    def __init__(
        self,
        *,
        max_per_domain: int,
        ledger: SqliteCrawlLedger | None = None,
        lease_ttl: float = 120.0,
        clock: Clock = time.time,
        sleeper: Sleeper = time.sleep,
        lease_id_factory: Callable[[], str] = lambda: secrets.token_urlsafe(24),
    ) -> None:
        self._max = max_per_domain
        self._ledger = ledger
        self._lease_ttl = max(1.0, lease_ttl)
        self._clock = clock
        self._sleeper = sleeper
        self._lease_id_factory = lease_id_factory
        self._guard = threading.Lock()
        self._semaphores: dict[str, threading.Semaphore] = {}
        self._counts: dict[str, int] = {}

    def _semaphore(self, domain: str) -> threading.Semaphore:
        with self._guard:
            if domain not in self._semaphores:
                self._semaphores[domain] = threading.Semaphore(self._max)
            return self._semaphores[domain]

    def in_flight(self, domain: str) -> int:
        with self._guard:
            return self._counts.get(domain, 0)

    @contextmanager
    def slot(self, url: str) -> Iterator[None]:
        """Hold one slot for this URL's domain, releasing it on any exit path."""
        domain = registrable_domain(url)
        unlimited = self._max <= 0 or not domain
        shared = not unlimited and self._ledger is not None
        semaphore = None if unlimited or shared else self._semaphore(domain)
        lease_id = self._lease_id_factory() if shared else None
        if semaphore is not None:
            semaphore.acquire()
        if shared:
            assert self._ledger is not None and lease_id is not None
            while True:
                now = self._clock()
                wait_until = self._ledger.try_acquire_slot(
                    domain,
                    lease_id,
                    limit=self._max,
                    now=now,
                    expires_at=now + self._lease_ttl,
                )
                if wait_until is None:
                    break
                self._sleeper(max(0.01, min(0.25, wait_until - now)))
        with self._guard:
            self._counts[domain] = self._counts.get(domain, 0) + 1
        try:
            yield
        finally:
            with self._guard:
                self._counts[domain] = max(0, self._counts.get(domain, 0) - 1)
            if shared:
                assert self._ledger is not None and lease_id is not None
                self._ledger.release_slot(domain, lease_id)
            if semaphore is not None:
                semaphore.release()
