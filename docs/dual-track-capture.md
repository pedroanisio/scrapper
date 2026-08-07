---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Fable 5 via Claude Code"
  date: "2026-08-06"
---

# Dual-Track Capture

## Disclaimer

This work is subject to the methodological caveats and commitments described in [@DISCLAIMER.md](../DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

## Why two engines

Selenium and Playwright fail independently. A driver/browser version mismatch,
a CDP handshake failure, a renderer crash, or an engine-specific automation
fingerprint stops one stack without stopping the other. Attempting a second
engine after the first returns a non-terminal failure raises the probability of
acquiring the page; the cost is one extra browser launch, paid only on the
failure path.

This does **not** change the project's authorization posture. Neither engine
solves or bypasses CAPTCHAs; a challenge page is still detected, reported, and
its body discarded ([architecture.md](architecture.md)).

## Engine order (`CAPTURE_ENGINE_TRACK`)

| Value | Primary | Fallback |
|---|---|---|
| `selenium` (default) | Selenium | Playwright |
| `playwright` | Playwright | Selenium |
| `selenium_only` | Selenium | none |
| `playwright_only` | Playwright | none |

## Which failures fall back

Terminal outcomes are never retried on a second engine:

| Outcome | Falls back? | Rationale |
|---|---|---|
| `captured` | No | Success. |
| `blocked_by_policy` | **No** | The refusal is about the *destination*, not the engine. Retrying would re-issue a request to an address the network policy already rejected, turning an SSRF containment guarantee into a retry loop. |
| `challenge_detected` | Yes | Engines present different fingerprints, so the second may not be challenged. The body is still discarded on both tracks. |
| `navigation_failed` | Yes | Transient or engine-specific. |
| `deadline_exceeded` | Yes | The second engine runs inside the remaining budget. |
| `capture_failed` | Yes | Usually an engine-runtime fault. |

## Deadline budget

`BROWSER_CAPTURE_TIMEOUT` remains a whole-operation ceiling for the **pair**, not
per engine. Each engine gets at most an equal share of the original deadline and
never more than what is actually left, so a two-engine track cannot double the
worst-case latency the API promises.

## Provenance

Every observation carries which engine produced it and what each earlier engine
returned:

- `engine` — the engine that actually produced the reported observation.
- `attempts[]` — one immutable `EngineAttempt` per engine tried
  (`engine`, `outcome`, `error_code`, `elapsed_seconds`), including engines
  skipped as `engine_unavailable`.

Both fields cross the capture-service HTTP boundary, so provenance survives the
isolated-container deployment.

### Acquired evidence is never discarded

If an engine returns a real observation and a *later* engine's runtime is
unavailable, the earlier observation is what the caller receives — attributed to
the engine that produced it, with the unavailable engine still recorded in
`attempts[]`.

`no_capture_engine_configured` therefore means exactly one thing: **no engine
produced an observation at all.** It is never reported when an engine ran and
classified the page.

This distinction is not cosmetic. Before it was enforced, a Selenium
`challenge_detected` — complete with `final_url` and `content_sha256` — was
replaced by a synthetic "No capture engine was available" failure whenever the
Playwright runtime happened to be missing, and the admin UI showed a `502`
contradicted by the very `attempts[]` list beside it.

| Situation | Reported outcome | `engine` |
|---|---|---|
| Engine A classifies, engine B unavailable | A's real outcome | A |
| Both engines run and fail non-terminally | the last engine's outcome | the last engine |
| No engine produces an observation | `capture_failed` / `no_capture_engine_configured` | unset |

### Failure messages name their cause

A failure message is `Capture process failed: <Type>: <detail>` — the exception
type **and** its message. The type alone is not actionable: 51 production
captures once failed with the identical string `Capture process failed:
Exception.` while the real cause (`BlockingIOError: [Errno 11] Resource
temporarily unavailable` — container PID exhaustion) appeared nowhere.

Detail is retained only in **redacted** form. Browser drivers echo the failing
URL and can quote request headers, so `describe_exception` masks URL userinfo and
secret-bearing `key=value` pairs before the message reaches the database or the
admin UI, and truncates the result to 512 characters:

```
RuntimeError: https://[redacted]@example.com/page failed to load
RuntimeError: credential=[redacted]
BlockingIOError: [Errno 11] Resource temporarily unavailable
```

The key name survives so an operator can see *which* credential-bearing field
the driver echoed; the value never does.

## Shared invariants

The Playwright engine reuses `classify_rendered_page` and enforces the same
three network-policy gates as Selenium — pre-flight validation, per-request
routing (Playwright `route()` in place of the CDP Fetch guard), and a final-URL
re-check. A fallback that classified pages differently would let a challenge
body reach persistence simply by failing over.

## Deployment

Playwright is an optional extra (`pip install ".[playwright]"`). The capture
image installs it plus its own pinned Chromium; the public `web` image contains
neither browser. Playwright's browsers live in `/opt/ms-playwright` because the
hardened runtime mounts `/home/app/.cache` as a tmpfs, which would discard a
build-time install. When the runtime is absent the engine is skipped as
`engine_unavailable` rather than failing the capture.

### Child-process reaping (`init: true`) — required

Every service that launches a browser **must** run an init process as PID 1:

```yaml
  capture:
    init: true
    pids_limit: 256
```

Chromium leaves roughly **two** unreaped children behind per launch
(`chromium`, `chrome_crashpad`, `chromedriver`). `uvicorn` as PID 1 does not reap
them, so they accumulate as zombies until `pids_limit` is exhausted — after which
every capture fails to fork and the container cannot even start a shell
(`Cannot fork`).

Measured on this image, three sequential launches:

| PID 1 | zombies after 1 / 2 / 3 launches |
|---|---|
| `uvicorn` (no init) | 2 / 4 / 6 — unbounded |
| `tini` (`init: true`) | 0 / 0 / 0 |

Symptoms when it is missing: a phase change from a healthy success rate to
**100% failure** with no gradual degradation, `capture_failed` messages naming
`BlockingIOError`/`Errno 11`, `AttributeError: 'PlaywrightContextManager' object
has no attribute '_playwright'`, or `Connection closed while reading from the
driver`. Restarting the container clears the zombies and masks the cause, so the
symptom recurs on the next sustained crawl.

Keep `pids_limit` — it is the safety ceiling that turns a runaway into a bounded
failure. Raising it only delays exhaustion; `init: true` removes the leak.

### Event-loop constraint

Playwright's synchronous API refuses to start when the calling thread already has
a running event loop. The engine detects this and relocates the capture to a
worker thread. This was found by the real-browser controls, not by unit tests
against fakes.
<!-- ANCHOR:survey-evidence-boundary -->
## Survey evidence boundary

The Playwright source cited by the project survey is contextual: it covers selector fallbacks, browser configuration, fixtures, and CI for testing. It does not justify replacing Selenium, treating Playwright as an archival capture authority, or weakening this repository's network-policy and challenge-handling invariants. The retained dual-track design is supported by this repository's own policy-parity and hardened-image tests; any future engine change requires equivalent evidence.

## Verification

- `tests/test_capture_engines.py` — ordering, fallback, terminal-outcome policy, budget split, provenance.
- `tests/test_capture_evidence_retention.py` — evidence survives a later engine being
  unavailable, `no_capture_engine_configured` only when nothing ran, exception
  detail retained but credential-redacted and length-bounded, and `init: true`
  present on every browser-hosting compose service.
- `tests/test_playwright_capture.py` — policy gates, challenge handling, driver lifecycle, event-loop relocation.
- `tests/integration/test_final_image_dual_track.py` — real Chromium in the hardened image: both engines render, agree on classification, and recover in both fallback directions. Run with `make test-final-image`.

---

[← Back to root README](../README.md)
