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

# Maintenance desk

The admin interface at `/maintenance` (port 5007) is where an operator observes
and clears work that stranded. It exists because several states in this system
have no automatic escape, and before it there was no supported way to even
enumerate them.

## What strands, and why

| Condition | Why it strands | What the desk does |
| --- | --- | --- |
| Open interaction session past its deadline | `is_expired` is a predicate, not a job. It is enforced only if an operator happens to call resolve. The in-process timer in `src/services/novnc.py` closes the *browser* but never writes to PostgreSQL. | **Reap expired** closes the row and fails its capture |
| Session stuck in `requested` | Provisioning died before the browser came up. `cancel_interaction` refuses it because it is not `active`. | **Cancel** closes it as `failed` |
| Capture stuck in `extracting` | The extraction worker died mid-job. The per-capture requeue cannot help: `EXTRACTING → CAPTURED` is not a legal edge. | **Requeue** fails it explicitly, then re-enqueues |
| Capture stuck in `queued` / `navigating` | The capture worker never picked it up or died mid-render. | Listed with age so the operator can see it |
| Published outbox rows | The dispatcher only ever selects `published_at IS NULL`, so published rows are never read again — and never deleted. | **Prune published** deletes them |

The stranded-session case is the most damaging. A partial unique index
(`one_open_interaction_per_capture`) permits only one open session per capture,
so a single stranded row **permanently blocks every further interaction attempt
on that page**. Reaping it is what frees the capture.

## Operating the desk

1. Open `http://localhost:5007/maintenance`. The three cards summarise open
   sessions (and how many are past deadline), captures awaiting a worker, and
   the pending outbox backlog.
2. **Reap expired** — closes every session past its deadline in one sweep. A row
   that fails to close is logged and skipped rather than aborting the sweep, so
   one bad row cannot hide the rest. Sessions still inside their deadline are
   left alone.
3. **Cancel** — closes one named session whether or not its deadline passed. Use
   this to release a session an operator abandoned.
4. **Requeue** — returns one stranded capture to the extraction queue. The
   stored page is kept; only the extraction is redone.
5. **Prune published** — deletes already-published outbox events. Pending events
   are never touched.

Every action redirects back to the desk and reports its outcome. The page
renders even when the database is degraded, so a failure message is never
replaced by a 500.

## Design constraints

**No new state edges.** Every mutation goes through the same validated adapter
methods the workers use, so a maintenance action cannot write a state the normal
pipeline could not reach on its own. Where a desired outcome is not reachable,
the desk records the honest one instead of widening the state machine:

- A session in `requested` closes as `failed`, not `expired` or `cancelled` —
  those are reachable only from `active`.
- A capture in `extracting` is failed with `extraction_abandoned` before being
  requeued, because the extraction genuinely did not finish.

**Reaping fails the capture.** Closing a session moves its capture to `failed`
via `fail_interaction_session`. That is the existing contract, not a new
behaviour — a challenge that no human cleared is a failed capture. The capture
can be retried normally afterwards.

**Duplicate extraction events are expected.** A capture abandoned mid-extraction
still has its original, unconsumed outbox event. Requeueing adds a second one.
This is safe: delivery is at-least-once by design and extraction is idempotent
(`ON CONFLICT (scrap_id) DO UPDATE`).

## Known gaps

These are real and deliberately **not** addressed here:

- **Screenshot evidence is never deleted.** `EvidenceSink` in
  `src/services/evidence_store.py` has no delete or list capability, so pruning
  MinIO objects would require extending that protocol first. The bucket grows
  without bound.
- **Orphaned `capture_jobs`.** `capture_jobs.scrap_id` is
  `ON DELETE SET NULL`, so deleting a scrap leaves its capture row — and its
  `screenshot_key` — behind. Nothing detects or collects these.
- **Poisoned outbox events.** The dispatcher retries without a maximum attempt
  count or dead-letter queue, and selects by ascending id, so a permanently
  failing low-id event blocks the queue head. The desk shows the backlog but
  cannot yet quarantine an individual event.
- **Stalled crawls.** `_crawl_is_stalled` already computes the verdict on the
  crawl page; there is no bulk "cancel all stalled" action.

## Related

- [`docs/novnc.md`](novnc.md) — the interaction lifecycle these sessions belong to
- [`docs/architecture.md`](architecture.md) — capture states and the outbox
- [`README.md`](../README.md) — project overview
