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

# Upgrade note: capture evidence (screenshots)

This note covers the unreleased additive change that retains a screenshot of
every failed capture in S3-compatible object storage. It does not declare or
imply a package-version bump.

## What changes

- **Schema version 4**, `capture screenshot evidence key`: adds a nullable
  `screenshot_key TEXT` column to `capture_jobs`.
- **New runtime dependency**: `minio>=7.2,<8`.
- **New settings**: `EVIDENCE_URL_TTL_SECONDS` (default `900`) and
  `SCREENSHOT_ON_SUCCESS` (default `false`).
- The existing `MINIO_*` settings, previously declared but unused, are now read
  by the API, the admin app, the capture worker, and the MCP server.

## Before deployment

1. Back up PostgreSQL and verify the backup.
2. Install the new dependency (`uv sync`) so `minio` is importable in every
   image that captures or reads captures.
3. Decide whether you want evidence retained at all. It is optional — see
   *Running without object storage* below. If you do, set `MINIO_ENDPOINT`,
   `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`, and `MINIO_BUCKET`.
4. Run the normal test and generated-contract gates before building images.

No process needs to be stopped in a particular order. The column is nullable and
every read path treats its absence as "no evidence", so mixed-version processes
coexist safely.

## Forward-only schema history

```
1  bootstrap
2  capture unresolved resources
3  capture HTTP validators
4  capture screenshot evidence key   <-- this change
```

The migration is:

```sql
ALTER TABLE capture_jobs ADD COLUMN IF NOT EXISTS screenshot_key TEXT;
```

It applies automatically on startup and is idempotent. There is no downgrade
path, per the project's no-backward-compatibility principle.

## Enabling screenshots for successful pages

`SCREENSHOT_ON_SUCCESS=true` retains an image for every page that captures
cleanly, not only for failures. It must be set on the **capture container**:
`src/capture_app.py` builds `CaptureConfig` from that container's own
environment, so setting it on `web`, `admin`, or the workers has no effect and
produces no error. In Compose it lives on the `x-capture-environment` anchor.

Budget for one additional object per captured page before enabling it across a
crawl. Failure evidence is unaffected and is always retained.

## Backfill

**None is possible.** Existing rows get `NULL`, which correctly means "no
evidence retained" — those captures predate the feature and their screenshots
were never stored. Nothing is lost that was previously kept, because previously
nothing was kept: `grab_screenshot()` ran and its result was discarded.

## Object storage

`docker-compose.yml` already provisions MinIO and bootstraps the
`scrapper-evidence` bucket, so the local stack needs no manual setup. For an
external S3-compatible endpoint, create the bucket yourself or let the writer
create it on first use.

The writer creates the bucket if it is missing, so a fresh volume or a skipped
bootstrap step is not a failure mode.

### Running without object storage

Leave `MINIO_ENDPOINT`, the credentials, or `MINIO_BUCKET` unset. The system
falls back to a null sink: captures still run and still reach a durable state,
and `screenshot_url` is always absent. The same applies if the `minio` package
is not installed.

## Verification after deployment

```bash
# 1. Column exists
psql "$DSN" -c "\d capture_jobs" | grep screenshot_key

# 2. Migration recorded
psql "$DSN" -c "SELECT version, name FROM schema_version WHERE component='core' ORDER BY version"

# 3. A blocked capture yields a URL
curl -s localhost:5006/captures/<id> | jq '{state, error_code, screenshot_url}'
```

A capture whose `state` is `awaiting_human` with `error_code =
challenge_detected` should carry a non-null `screenshot_url`. If it is null,
check the API/worker logs for `Could not store capture evidence` (storage
unreachable) or `Object storage is not configured` (settings absent) — neither
affects the capture itself.

## Rollback

Reverting the application code is safe and requires no schema change: the
column simply stops being written and read. If you must drop it:

```sql
ALTER TABLE capture_jobs DROP COLUMN IF EXISTS screenshot_key;
DELETE FROM schema_version WHERE component='core' AND version=4;
```

Objects already in the bucket are not removed by this and must be deleted
separately if they are unwanted.

> **Column order is a contract.** `_capture_from_row` decodes `capture_jobs`
> rows positionally and reads `screenshot_key` at index 17. A future migration
> that inserts a column *before* it would silently shift every field after it.
> `test_screenshot_key_is_the_last_capture_column` guards this invariant.

## Disclaimer

This work is subject to the methodological caveats and commitments described in [@DISCLAIMER.md](../../DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.
