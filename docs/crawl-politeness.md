---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Fable 5 via Claude Code"
  date: "2026-08-06"
---

# Crawl Politeness

Two behavioural limits on outbound capture traffic: a **per-domain crawl
delay** and a **per-domain concurrency cap**. Together they stop a capture
fleet from overwhelming a site — which is both the courteous posture and, per
the sources below, the most effective way to avoid being blocked.

[← back to root README](../README.md)

## Why behaviour, not disguise

These controls came out of a review of the project's reference corpus on web
scraping and bot detection. The corpus's dominant recommendation is pacing,
not evasion:

> *"I cannot emphasize how important it is to set a reasonable time between
> fetches even when no crawl delay is explicitly specified through
> robots.txt."*

> *"Almost all crawlers discussed in this book can easily bring down a small
> website if you don't set a crawl delay parameter."*

A companion source puts a figure on it: limit a robot to *"a few requests per
minute maximum,"* ensuring *"a few seconds between each request."*

By contrast, the same corpus treats user-agent spoofing as a courtesy for
low-volume work rather than a detection defeat. Browser cosmetics — user
agent, viewport — are handled elsewhere (see [Network
policy](./network-policy.md) and the `UserAgentProvider`); this document
covers request *behaviour*, which is what actually drives blocking.

**These are not evasion controls.** They reduce load and make traffic
well-behaved. They will not defeat a determined anti-bot system, and this
project deliberately does not attempt to — challenges are detected and their
HTML is refused. An authorized operator may use the separate bounded noVNC
flow; no automated solver is involved.

## What is enforced

### Crawl delay (per registrable domain)

`CrawlPolicy.wait_for_turn(url)` blocks until the URL's domain may be fetched
again, then records the turn. The first request to a domain never waits; a
subsequent one waits only the *remaining* portion of the delay.

The turn is stamped when it is **taken**, not when it was requested, so the
next caller measures its wait from the end of the previous one rather than
letting queued callers stack up behind a single old timestamp.

### Concurrency cap (per registrable domain)

`DomainConcurrencyLimiter.slot(url)` is a context manager holding one slot for
the duration of a render. Delay alone is insufficient: N workers can each wait
the full delay independently and then fire simultaneously, producing exactly
the burst the delay was meant to prevent. The cap closes that hole. Slots are
released on every exit path, including exceptions — a crashed render must not
leak a slot and starve the domain permanently.

### Domain identity

Both controls key on the **registrable domain**, not the hostname:
`valor.globo.com` and `g1.globo.com` both resolve to `globo.com`. Subdomains
share infrastructure, so pacing them separately would multiply the load a site
actually sees. Multi-label public suffixes (`estadao.com.br` →
`estadao.com.br`, not `com.br`) are handled explicitly; hosts without a public
suffix (`localhost`, IP literals) key on themselves.

## Where they are applied

Queue-driven work takes both gates in `process_capture_job`
(`src/workers/capture_worker.py`). REST `POST /api/scrape` and MCP
`scrape_url` commit jobs through that queue. The scheduler renders directly so
it can record unchanged-content semantics and run history; `RefetchScheduler`
takes the same gates around its capture call. Both executors use one shared
ledger, so neither path bypasses the limits.

Gates are taken **after** the job is confirmed renderable. A redelivered job
that already reached a terminal state, or one whose capture row was deleted,
never touches the network and therefore never consumes a crawl turn.

```text
REST ─┐
MCP  ─┴─► capture queue ─► capture worker ─┐
                                           ├─► [shared slot] ─► [shared turn] ─► render
cron ─────► scheduler worker ──────────────┘
```

## The ledger is shared, deliberately

`PostgresCrawlLedger` persists `last_fetched_at` per domain in PostgreSQL. Capture
workers are separate processes; an in-memory timestamp would pace one worker
while the fleet as a whole ignored the limit. The ledger is opened per
operation with `IMMEDIATE` isolation so concurrent workers serialise on it.

The same PostgreSQL ledger also stores expiring per-domain slot leases. Slot
acquisition uses an immediate transaction, so separate capture and scheduler
processes cannot admit more than the configured domain limit. A worker crash
cannot strand capacity forever: its lease is reclaimed after the configured
TTL. Compose mounts one `crawl_policy_data` volume into both processes.

## Usage

```python
from src.services.crawl_policy import (
    CrawlPolicy,
    DomainConcurrencyLimiter,
    build_crawl_ledger,
)

from src.config import settings

ledger = build_crawl_ledger(settings)
policy = CrawlPolicy(
    ledger=ledger,
    default_delay=5.0,
)
limiter = DomainConcurrencyLimiter(
    max_per_domain=2,
    ledger=ledger,
    lease_ttl=120.0,
)

# In the capture worker:
process_capture_job(
    capture_id, url, database, gateway,
    crawl_policy=policy,
    limiter=limiter,
)
```

Both parameters are optional; omitting them disables the corresponding gate,
which keeps existing callers working unchanged. A `default_delay` of `0` or a
`max_per_domain` of `0` also disables the respective control.

### Site-specific delays

`CrawlPolicy` accepts a `delay_for_domain` callback that overrides the default
per domain. This is the seam a `robots.txt` `Crawl-delay` directive will plug
into when issue #2 (robots.txt handling) is implemented — the corpus treats
robots.txt as the source that *supplies* the crawl delay, so the two features
are designed to compose.

```python
policy = CrawlPolicy(
    ledger=ledger,
    default_delay=5.0,
    delay_for_domain=lambda domain: 20.0 if domain == "slow.example" else None,
)
```

## Configuration

Both the capture worker and scheduler worker construct the policy in their
production entrypoints and share the Compose ledger volume.

| Variable | Default | Meaning |
| --- | --- | --- |
| `CRAWL_DELAY_SECONDS` | `5.0` | Minimum spacing between reserved turns for one registrable domain; zero disables delay |
| `MAX_CONCURRENT_PER_DOMAIN` | `1` | Cross-process live slot limit per registrable domain; zero disables the cap |
| — | — | Turns and expiring slot leases live in the configured PostgreSQL database; there is no separate ledger setting |
| `CRAWL_SLOT_LEASE_SECONDS` | `120.0` | Crash-recovery lifetime for a slot lease |

The named volume path is created for the non-root `app` user in the runtime
image. Horizontally scaled workers must mount the same volume on the same host;
a multi-host fleet would require a distributed ledger instead of SQLite.

## Testing

- `tests/test_crawl_policy.py` — domain identity, atomic delay reservations,
  cross-process slot admission, crash-expiry recovery, release on exception,
  and disable paths.
- `tests/test_capture_worker.py` — the integration path: the delay is taken
  before rendering, the slot spans the whole render and is released when
  rendering raises, and skipped or deleted jobs consume neither gate.
- `tests/test_scheduler.py` — scheduled refetches take the same slot and turn
  around their direct capture call.

## See also

- [Network policy (SSRF guard)](./network-policy.md) — destination validation.
- Issue #2, robots.txt handling, is the intended companion to the crawl delay.
