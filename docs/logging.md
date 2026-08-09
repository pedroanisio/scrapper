---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 via Claude Code"
  date: "2026-08-08"
last_verified: "2026-08-08"
---

# Reading the logs

What each capture-path log line means, and the one rule that governs when a
stack trace appears.

## The stack-trace rule

> **A traceback means a capture failed. If you see one, something ended.**

Both rendering engines retry navigation. A timeout on one attempt is routine —
remote hosts are slow, and the retry usually succeeds. Those attempts are
logged at `INFO` **without** a stack trace. Only the terminal failure, after
every retry is spent, is logged at `WARNING` **with** one.

This is a deliberate signal-to-noise decision. Printing fifteen frames of
driver internals for an event the system recovers from by itself trains an
operator to scroll past tracebacks, which is precisely how the traceback that
matters gets missed.

Dropping the per-attempt stack does not drop diagnosability. Each retry line
still carries the attempt number, the URL, and the exception type and message —
the whole diagnosis for a retry.

## Navigation lines

| Line | Level | Stack? | Means |
| --- | --- | --- | --- |
| `Playwright navigation attempt 1/3 failed for <url>: TimeoutError: …` | `INFO` | no | One attempt failed; more remain. Usually recovers. |
| `Playwright navigation failed for <url> after 3 attempt(s)` | `WARNING` | **yes** | Every retry spent. The capture ends `navigation_failed`. |
| `Navigation attempt failed for <url>: WebDriverException: …` | `INFO` | no | Selenium equivalent of the first row. |
| `Navigation failed for <url> after 3 attempt(s)` | `WARNING` | **yes** | Selenium equivalent of the second row. |
| `JavaScript readiness check failed for <url>: …` | `INFO` | no | The readiness probe raised; the attempt is treated as failed and retried. |
| `Playwright capture failed for <url>` | `WARNING` | **yes** | The engine itself raised — not a navigation timeout. Ends `capture_failed`. |

A run of three `INFO` attempt lines with **no** following `WARNING` means the
capture recovered. That is a healthy log, not an incident.

## What a 200 does not tell you

`POST /capture` returns HTTP `200` even when a capture fails. The outcome is
carried in the response body as a typed `CaptureOutcome`, not as an HTTP status.
Reading a `200` next to a traceback and concluding the retry succeeded is a
mistake — check the capture's stored `state` and `outcome` instead, or the
admin capture page.

## Secrets in log lines

Every exception rendered into a log line passes through `describe_exception`
(`src/services/error_detail.py`), which masks URL userinfo and secret-bearing
`key=value` pairs before the text is emitted. Driver errors routinely echo the
failing URL and can quote request headers, so this applies to log output exactly
as it already applied to the failure message stored on the capture row.

## Where `describe_exception` lives

It sits in `src/services/error_detail.py` rather than `src/services/capture.py`,
because `capture` imports `navigation` and the navigator needs the same helper —
keeping it in `capture` would be a circular import. `capture` still re-exports it
for existing callers.

## Adjusting verbosity

`LOG_LEVEL` (default `INFO`) controls the floor. Setting it to `WARNING`
suppresses the per-attempt retry lines and leaves only real failures — useful
for a quiet production log, at the cost of not seeing how many retries a slow
host is consuming.

## Related

- [`docs/architecture.md`](architecture.md) — capture states and outcomes
- [`docs/capture-evidence.md`](capture-evidence.md) — screenshots retained for a failed capture
- [`docs/maintenance.md`](maintenance.md) — clearing captures that stranded
- [`README.md`](../README.md) — project overview
