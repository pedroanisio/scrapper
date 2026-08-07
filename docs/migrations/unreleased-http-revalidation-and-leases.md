---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "OpenAI Codex"
  date: "2026-08-07"
last_verified: "2026-08-07"
---

# Upgrade note: HTTP revalidation and scheduler leases

This note covers the unreleased additive database changes for conditional
scheduled refetches and concurrent PostgreSQL scheduler workers. It does not
declare or imply a package-version bump. Pair it with the current
[2.2.0 migration guide](2.2.0-durable-capture.md) when upgrading an existing
deployment.

## Before deployment

1. Back up PostgreSQL or the SQLite database file and verify the backup.
2. Stop schedulers before the first upgraded process starts. Existing web and
   extraction processes may continue because all new columns are nullable.
3. Set `SCHEDULER_CLAIM_LEASE_SECONDS` above the maximum crawl-policy wait plus
   `BROWSER_CAPTURE_TIMEOUT`. The default is 7,200 seconds.
4. Run the normal test and generated-contract gates before building images.

## Forward-only schema history

Adapter startup creates `schema_version` and applies each component's ordered,
forward-only ladder. PostgreSQL startup takes a component-specific advisory
lock, so web and worker containers starting together cannot race the same
migration. SQLite uses `BEGIN IMMEDIATE` for each step. Both runners reject a
database with a newer, out-of-order, or differently named history instead of
guessing whether it is compatible.

The `core` component records these versions on both PostgreSQL and SQLite:

1. `bootstrap`
2. `capture unresolved resources`
3. `capture HTTP validators`

Core version 3 adds nullable `capture_jobs.http_status`, `capture_jobs.etag`,
and `capture_jobs.last_modified`. Old rows remain valid and acquire validators
only after a later successful response. REST `GET /api/captures/{capture_id}`
and MCP `get_capture` expose the three fields; clients must accept `null`.

The `scheduler` component records:

1. `bootstrap`
2. `shared capture content`
3. `expiring schedule claims`

Scheduler version 3 adds nullable `refetch_schedules.claim_token` and
`refetch_schedules.claimed_until`. PostgreSQL workers use those columns with
`FOR UPDATE SKIP LOCKED`; SQLite retains its explicit single-worker contract.

## Deployment order

1. Start one upgraded database-using process and wait for it to become ready.
2. Inspect `schema_version` and confirm both `core` and `scheduler` have the
   expected contiguous histories through version 3.
3. Start the remaining web, admin, outbox, capture, extraction, and scheduler
   processes. PostgreSQL may run multiple scheduler workers; SQLite must run
   exactly one.
4. Check `GET /health` for ready dependencies and `GET /metrics` for the new
   render, crawl-delay, and concurrency-wait series after traffic begins. Compose
   shares those aggregates through `METRICS_PATH` on `crawl_policy_data`.

PostgreSQL verification query:

```sql
SELECT component, version, name, applied_at
FROM schema_version
ORDER BY component, version;
```

SQLite verification query:

```sql
SELECT component, version, name, applied_at
FROM schema_version
ORDER BY component, version;
```

Create a temporary schedule against an authorized fixture with an `ETag` or
`Last-Modified` response. After its second run, verify that a `304 Not Modified`
reuses the prior `content_id`, records `not_modified`, and does not create a
second body. See the [scheduler guide](../scheduler.md) for the complete
transport and lease semantics.

## Rollback

Stop all scheduler workers before deploying the previous binary. The changes
are additive, so the older code ignores `http_status`, `etag`, `last_modified`,
`claim_token`, `claimed_until`, and `schema_version`; leave them in place during
the rollback observation window. Do not delete migration-history rows or
renumber versions. A future upgraded process validates and reuses that history.

An older scheduler does not use leased claims. Run exactly one scheduler worker
after rollback, even on PostgreSQL, or duplicate cron work can return. Existing
claim values may be left to expire or cleared only after every upgraded
scheduler process is confirmed stopped:

```sql
UPDATE refetch_schedules SET claim_token = NULL, claimed_until = NULL;
```

Retain the database backup until capture metadata, schedule history, outbox
delivery, and readiness have been verified after rollback.
