---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 via Claude Code"
  date: "2026-08-09"
last_verified: "2026-08-09"
---

# Upgrade note: Firecrawl ingestion

This note covers the unreleased additive change that accepts pages rendered by an
external crawler over a signed webhook. It does not declare or imply a
package-version bump.

## What changes

- **New table `capture_provenance`**, created lazily by
  `ensure_ingest_schema()` on first use of the ingest endpoint — the same
  convention the crawl, sitemap, and collection repositories follow. It is
  deliberately *not* a numbered `CORE_POSTGRES_MIGRATIONS` step and adds no
  column to `capture_jobs`, so `schema_version` is unchanged.
- **New endpoint** `POST /api/ingest/firecrawl`, returning `202 Accepted`.
- **Two new settings**, `FIRECRAWL_INGEST_SECRET` and
  `FIRECRAWL_INGEST_MAX_BYTES`.

Nothing existing changes shape. A deployment that never calls the endpoint never
creates the table and behaves exactly as before.

## Why provenance is a table rather than a column

A row in `capture_jobs` asserts that this service rendered the page in its own
credential-free browser, enforced public-only network policy on the initial
request, on every subresource, and on the final URL, and classified the result
against anti-bot challenges before storing a byte. A page fetched by Firecrawl
satisfies none of that.

Recording the exception in a side table rather than a `source` column on
`capture_jobs` keeps that assertion intact and makes the absence of a row
meaningful: **no `capture_provenance` row means natively captured and validated**.
Every existing query, view, and export therefore keeps working unmodified, and no
reader has to learn a new column to avoid being misled.

## Schema

```sql
CREATE TABLE capture_provenance (
    capture_id    INTEGER PRIMARY KEY REFERENCES capture_jobs(id) ON DELETE CASCADE,
    source        TEXT NOT NULL,
    source_job_id TEXT,
    source_url    TEXT NOT NULL,
    ingested_at   TIMESTAMPTZ NOT NULL
);

CREATE UNIQUE INDEX idx_capture_provenance_source_job
    ON capture_provenance(source, source_job_id, source_url)
    WHERE source_job_id IS NOT NULL;
```

The partial unique index is the webhook idempotency key. It is partial because a
manual ingest carrying no upstream job id has nothing to deduplicate on and must
not collide with other such ingests of the same URL.

## Operator actions

1. Set `FIRECRAWL_INGEST_SECRET` in `.env` to a long random string, and configure
   the same value on the Firecrawl side. **An empty secret disables the endpoint**
   (`404`), which is the default: a deployment that never ingests exposes no
   unauthenticated write path.
2. Request `rawHtml` in the Firecrawl crawl's `scrapeOptions.formats`. Scrapper
   stores HTML and derives text from it, so markdown-only pages are skipped and
   counted rather than stored as empty captures.
3. No migration command is required. The table appears on first use.

See [Firecrawl ingestion](../firecrawl-ingest.md) for the endpoint contract,
dispositions, and limits.

## Rollback

Unset `FIRECRAWL_INGEST_SECRET` to disable the endpoint. Existing ingested
captures remain valid rows and continue to extract normally; dropping
`capture_provenance` would leave them indistinguishable from native captures, so
prefer keeping the table even when ingestion is switched off.
