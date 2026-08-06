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

- `engine` — the engine whose result is being reported.
- `attempts[]` — one immutable `EngineAttempt` per engine tried
  (`engine`, `outcome`, `error_code`, `elapsed_seconds`), including engines
  skipped as `engine_unavailable`.

Both fields cross the capture-service HTTP boundary, so provenance survives the
isolated-container deployment.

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

### Event-loop constraint

Playwright's synchronous API refuses to start when the calling thread already has
a running event loop. The engine detects this and relocates the capture to a
worker thread. This was found by the real-browser controls, not by unit tests
against fakes.

## Verification

- `tests/test_capture_engines.py` — ordering, fallback, terminal-outcome policy, budget split, provenance.
- `tests/test_playwright_capture.py` — policy gates, challenge handling, driver lifecycle, event-loop relocation.
- `tests/integration/test_final_image_dual_track.py` — real Chromium in the hardened image: both engines render, agree on classification, and recover in both fallback directions. Run with `make test-final-image`.

---

[← Back to root README](../README.md)
