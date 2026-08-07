---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 (1M context) via Claude Code"
  date: "2026-08-06"
---

# Refetch Scheduler

## Disclaimer

This work is subject to the methodological caveats and commitments described in [@DISCLAIMER.md](../DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

Schedule any URL for recurring recapture on a cron cadence. Every fetch produces
its own independent capture record.

← Back to [README.md](../README.md)

---

## Quick start

Refetch `estadao.com.br` every two hours:

```bash
curl -X POST http://localhost:5006/api/schedules \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://www.estadao.com.br", "cron": "0 */2 * * *"}'
```

```json
{
  "id": 1,
  "url": "https://www.estadao.com.br",
  "cron": "0 */2 * * *",
  "enabled": true,
  "next_run_at": "2026-08-06T18:00:00Z",
  "last_run_at": null
}
```

Then run the worker that fires due schedules:

```bash
python -m src.workers.scheduler_worker
```

---

## The record model — one fetch, one record

**Every scheduled fetch creates its own `capture_jobs` row**, with its own
timestamp, state, timing, and outcome. That row is the independent record of
"what happened when we visited this URL at 12:00".

HTML bodies are **content-addressed and shared**. Revisiting a news homepage
every two hours usually returns byte-identical HTML; storing that body twelve
times a day is pure waste. So when a refetch produces HTML already on disk, the
new capture links to the existing `scraps` row and the run is flagged
`unchanged`.

```
fetch 08:00 -> capture #1 (captured)              -> scrap #7 (new HTML)
fetch 10:00 -> capture #2 (captured, unchanged)   -> scrap #7 (reused)
fetch 12:00 -> capture #3 (captured)              -> scrap #8 (content changed)

3 independent capture records. 2 HTML bodies stored.
```

You get a complete, gap-free fetch history; storage tracks *change*, not
*polling frequency*.

### Why this needed a schema change

`capture_jobs.scrap_id` was declared `UNIQUE` when captures and stored bodies
were one-to-one. Scheduled refetching makes that many-to-one, so the constraint
had to go — otherwise **every unchanged refetch would fail on insert**.

`ensure_schedule_schema()` performs that migration idempotently on both
backends, preserving all existing rows:

| Backend | Migration |
|---|---|
| SQLite | Rebuilds `capture_jobs` without the column constraint (SQLite cannot drop one in place), then re-adds an index on `scrap_id` |
| PostgreSQL | `ALTER TABLE capture_jobs DROP CONSTRAINT IF EXISTS capture_jobs_scrap_id_key`, then `CREATE INDEX IF NOT EXISTS` |

### Relationship to `POST /api/scrape`

`/api/scrape` is unchanged and still treats duplicate content as a `409`
conflict — for a one-shot capture, identical HTML means the caller asked for
something already held.

The scheduler deliberately inverts that judgement, which is why it uses
`refetch_and_store` (`src/services/scheduler.py`) rather than
`capture_and_store`. An unchanged refetch is a **successful observation**
("nothing changed at 12:00"), not a failure.

---

## Cron expressions

Standard 5-field cron, parsed in pure Python (no added dependency):

```
┌───────────── minute        (0-59)
│ ┌─────────── hour          (0-23)
│ │ ┌───────── day of month  (1-31)
│ │ │ ┌─────── month         (1-12)
│ │ │ │ ┌───── day of week   (0-7, 0 and 7 are Sunday)
│ │ │ │ │
* * * * *
```

Supported syntax: `*`, single values, lists (`0,30`), ranges (`9-17`), steps
(`*/2`), and stepped ranges (`10-40/10`).

| Cadence | Expression |
|---|---|
| Every 2 hours | `0 */2 * * *` |
| Every 15 minutes | `*/15 * * * *` |
| Hourly on the half hour | `30 * * * *` |
| Daily at 03:00 | `0 3 * * *` |
| Weekdays, business hours | `0 9-17 * * 1-5` |
| 1st of the month | `0 0 1 * *` |

**All times are UTC.** Malformed or out-of-range expressions are rejected at the
API boundary with `422`, not at fire time.

When both day-of-month and day-of-week are restricted, standard cron fires on a
match of **either** field; `0 0 15 * 1` means "the 15th, and every Monday".

---

## Scheduling semantics

**Due-ness is a persisted timestamp comparison**, not an in-memory timer. Each
schedule stores an absolute `next_run_at`, so a restarted worker reaches the
same verdict — no missed slots from a process bounce.

**No thundering-herd catch-up.** `mark_run` advances relative to the *current
instant*, not the slot just served. A worker offline for seven hours performs
**one** catch-up fetch, not four replayed ones.

**A failing site never wedges its schedule.** The cadence advances whatever
happened, so a site that is down at 10:00 is retried at 12:00. The failure is
recorded as a run with its `error_code`.

**One bad URL never stops the sweep.** Each schedule is fired inside its own
error boundary; an unexpected exception is recorded against that schedule and
the sweep proceeds.

### Poll interval vs. cron granularity

Cron resolves to the minute, so a poll interval at or below 60s never misses a
slot. A longer interval only *delays* a due fetch — it cannot drop one, because
due-ness is persisted, not scheduled in memory. The worker defaults to 30s.

---

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/schedules` | Create a schedule (`201`; `409` on duplicate url+cadence) |
| `GET` | `/api/schedules` | List all schedules |
| `GET` | `/api/schedules/{id}` | Fetch one schedule |
| `PATCH` | `/api/schedules/{id}` | Retarget cadence and/or pause/resume |
| `DELETE` | `/api/schedules/{id}` | Remove a schedule and its run history |
| `GET` | `/api/schedules/{id}/runs` | Fetch history, newest first |

One URL may hold several cadences; the uniqueness constraint is on the
`(url, cron)` pair.

The MCP server exposes the same repository and schemas through
`create_schedule`, `get_schedule`, `list_schedules`, `update_schedule`,
`delete_schedule`, and `list_schedule_runs`. REST and MCP therefore share cron
validation, enabled-state behavior, deletion semantics, and run-history shape.

### Pause and resume

```bash
curl -X PATCH http://localhost:5006/api/schedules/1 \
  -H 'Content-Type: application/json' -d '{"enabled": false}'
```

Pausing clears `next_run_at`; resuming re-arms it relative to now, so a schedule
paused for a week does not fire a backlog on resume. History is retained.

### Run history

```bash
curl http://localhost:5006/api/schedules/1/runs
```

```json
{
  "runs": [
    {
      "id": 3, "capture_id": 42, "content_id": 7,
      "outcome": "captured", "unchanged": true,
      "started_at": "2026-08-06T12:00:00Z",
      "error_code": null, "message": null
    }
  ],
  "total": 1
}
```

`unchanged: true` means this fetch is an independent record that shares a
previously stored body. Follow `capture_id` to
`GET /api/captures/{id}` for the full durable state, or `content_id` to the
stored HTML and extracted text.
<!-- ANCHOR:conditional-revalidation -->
## Conditional HTTP revalidation

Before a scheduled refetch, the service loads the latest capture for that exact URL. Available validators are sent on the main document request as `If-None-Match` and `If-Modified-Since`; subresource requests never inherit them. A `304 Not Modified` response records the HTTP status and validators, classifies the attempt as `not_modified`, and reuses the previous `content_id` without rendering, storing a second body, or re-running extraction. A 304 without a prior stored body fails closed as `not_modified_without_prior`.

A normal `200` response still uses whole-body SHA-256 as a fallback because validators may be absent or incorrect. Its response `ETag` and `Last-Modified` values are persisted on the capture for the next scheduled attempt and exposed through REST and MCP capture metadata.

Scheduled and queue-driven work use the same robots cache and cross-process crawl ledger. The effective turn delay is `max(site Crawl-delay, configured delay)`: an operator setting cannot tighten a site's declared delay, and a shorter site delay cannot weaken the configured floor.

---

## Deployment

The scheduler runs as its own process, alongside the existing workers:

```bash
python -m src.workers.scheduler_worker
```

It reuses the configured persistence backend and capture gateway. The Compose
deployment points it at the isolated capture service through
`CAPTURE_SERVICE_URL`; local development may use the in-process browser gateway.
Before every direct refetch it acquires the same shared per-domain slot and
crawl turn as `capture_worker`, so scheduled traffic cannot bypass pacing.

The repository's `docker-compose.yml` already includes this service:

```yaml
  scheduler_worker:
    <<: *app-service
    command: ["python", "-m", "src.workers.scheduler_worker"]
    environment:
      <<: *data-environment
      CAPTURE_SERVICE_URL: http://capture:5010
      CAPTURE_SERVICE_REQUEST_TIMEOUT: ${CAPTURE_SERVICE_REQUEST_TIMEOUT:-100}
      CRAWL_DELAY_SECONDS: ${CRAWL_DELAY_SECONDS:-5.0}
      MAX_CONCURRENT_PER_DOMAIN: ${MAX_CONCURRENT_PER_DOMAIN:-1}
      CRAWL_LEDGER_PATH: /var/lib/scrapper/crawl-policy.db
      CRAWL_SLOT_LEASE_SECONDS: ${CRAWL_SLOT_LEASE_SECONDS:-120.0}
    volumes:
      - crawl_policy_data:/var/lib/scrapper
    depends_on:
      capture:
        condition: service_healthy
      db:
        condition: service_healthy
      rabbitmq:
        condition: service_healthy
```

> **PostgreSQL supports multiple scheduler workers.** Each sweep atomically claims due rows with `FOR UPDATE SKIP LOCKED`, and completion is accepted only from the worker that still owns the expiring claim. Set `SCHEDULER_CLAIM_LEASE_SECONDS` above the maximum crawl wait plus browser deadline so a live attempt is not reclaimed. A crashed worker's rows become claimable after the lease.
>
> **SQLite remains a single-worker deployment.** It cannot provide an equivalent cross-process row claim, so run exactly one scheduler worker when `DATABASE_TYPE=sqlite`.

Text extraction for fresh bodies is enqueued through the existing outbox, so
`outbox_worker` and `scraper_worker` must be running for scheduled captures to
become searchable. Reused (`unchanged`) bodies are not re-enqueued — their text
already exists.

See [Crawl politeness](crawl-politeness.md) for atomic turn reservation,
cross-process slot leases, crash recovery, and multi-host limits.

---

## Architecture

| Layer | File | Responsibility |
|---|---|---|
| Domain | `src/domain/schedule.py` | Cron parsing, due-ness, cadence advance. Dependency-free |
| Service | `src/services/scheduler.py` | `refetch_and_store`, sweep orchestration, error containment |
| Persistence | `src/db/schedule_repositories.py` | Schedule/run tables, migration, content-addressed linking |
| Worker | `src/workers/scheduler_worker.py` | Poll loop and process lifecycle |
| API | `src/api/schedule_routes.py`, `schedule_schemas.py` | REST surface, cron validation at the boundary |
| MCP | `src/mcp_server/server.py` | Matching schedule CRUD and run-history tools |

The domain layer imports no frameworks or drivers, enforced by
`tests/test_architecture.py`. Cron parsing is hand-rolled rather than delegated
to `croniter` for exactly that reason — and so the scheduler adds no dependency.

### Tables

```
refetch_schedules  id, url, cron_expression, enabled,
                   next_run_at, last_run_at, created_at
                   UNIQUE(url, cron_expression)

schedule_runs      id, schedule_id -> refetch_schedules(id) ON DELETE CASCADE,
                   capture_id, content_id, outcome, unchanged,
                   started_at, error_code, message
```

`schedule_runs` is append-only. Deleting a schedule cascades its history.

---

## Known limitations

These are real constraints of the current implementation, not planned features:

- **SQLite single-worker only.** PostgreSQL coordinates concurrent replicas with leased row claims; SQLite deployments must run exactly one scheduler worker.
- **UTC only.** No per-schedule timezone; DST-aligned local cadences are not
  expressible.
- **No cron extensions.** `@daily`, `L`, `W`, `#`, and seconds-resolution
  6-field expressions are rejected.
- **No per-schedule retry policy.** A failed fetch waits for the next cron slot
  rather than retrying with backoff.
- **`unchanged` is exact-match.** Detection is a SHA-256 comparison of the whole
  body, so a rotating ad token or CSRF nonce makes an otherwise-identical page
  count as changed and store a new body.
