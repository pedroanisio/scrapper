---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Code"
  date: "2026-08-06"
---

# Depth-bounded crawling

## Disclaimer

This work is subject to the methodological caveats and commitments described in [@DISCLAIMER.md](../DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

Start from one seed URL, follow in-scope links found in each rendered page, and
capture every discovered page — up to a bounded depth and page count. Each
discovered URL becomes an ordinary capture that flows through the same durable
queue, per-domain politeness gate, and extraction pipeline as a single
`POST /api/scrape`.

← Back to [README.md](../README.md)

---

## Quick start

Crawl `example.com` two hops deep, staying on the seed's registrable domain:

```bash
curl -X POST http://localhost:5006/api/crawls \
  -H 'Content-Type: application/json' \
  -d '{"seed_url": "https://www.example.com/", "max_depth": 2}'
```

```json
{
  "crawl": {
    "crawl_id": 1,
    "seed_url": "https://www.example.com/",
    "max_depth": 2,
    "scope_kind": "domain",
    "scope_value": "example.com",
    "max_pages": 100,
    "state": "running"
  },
  "seed_capture_id": 17
}
```

Poll progress and inspect the admitted URLs:

```bash
curl -fsS http://localhost:5006/api/crawls/1
curl -fsS http://localhost:5006/api/crawls/1/captures
```

---

## How it works

A crawl adds only *lineage and bookkeeping* on top of the normal capture
pipeline; it is not a second pipeline.

1. **Seed.** `POST /api/crawls` creates a `crawl_jobs` row, records the seed in
   the `crawl_urls` frontier at depth 0, and enqueues the seed through the same
   atomic `enqueue_capture` boundary REST and MCP already use.
2. **Render.** The capture worker renders each queued page after taking the
   per-registrable-domain crawl turn and concurrency lease. A crawl therefore
   inherits the deployment's politeness policy with no crawl-specific pacing
   code — see [Crawl politeness](crawl-politeness.md).
3. **Expand.** After a page's text is extracted, the extraction worker discovers
   the page's links, keeps the ones in scope, and enqueues each *new* one as a
   child capture at the next depth. Link discovery is additive and failure-
   isolated exactly like HXL extraction: a crawl error never blocks text
   extraction or message acknowledgement.

### Termination is guaranteed

The crawl always halts. Every child is enqueued at a strictly greater depth than
its parent (capped at `max_depth`), each page contributes finitely many links,
and `UNIQUE(crawl_id, url)` on the frontier admits any URL to a crawl at most
once. The total number of captures is bounded by
`min(max_pages, |in-scope URLs reachable within max_depth|)`. Four independent
stop conditions enforce this:

| Stop condition | Effect |
| --- | --- |
| **Depth budget** (`max_depth`) | A page at `max_depth` is a leaf and expands no further. `max_depth = 0` captures only the seed. |
| **Page cap** (`max_pages`) | Once the crawl has admitted `max_pages` URLs, further links are dropped and the expansion is reported as truncated in the worker log. |
| **Scope filter** | Links outside the crawl's scope are never admitted. |
| **Cancellation** | `DELETE /api/crawls/{id}` stops all further expansion. Already-queued captures still finish rendering. |

---

## Scope

`scope_kind` / `scope_value` decide which discovered links a crawl follows,
reusing the shared URL-scope kernel (the same one HXL extractors use):

| Scope kind | `scope_value` | Matches |
| --- | --- | --- |
| `domain` | a bare hostname (e.g. `example.com`) | that host and its subdomains |
| `exact` | a full URL | only that exact URL |
| `pattern` | a regular expression | any URL the regex matches |

When `scope_kind`/`scope_value` are omitted, scope defaults to the seed's
**registrable domain** — a same-site crawl. `g1.globo.com` therefore also
follows `valor.globo.com`. Unbounded whole-web crawling is intentionally not a
default: it has no natural termination and does not fit the lab posture of
capturing only authorized targets.

---

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `CRAWL_MAX_DEPTH_LIMIT` | `5` | Hard ceiling on a crawl's requested depth |
| `CRAWL_DEFAULT_MAX_PAGES` | `100` | Page cap applied when a request omits `max_pages` |
| `CRAWL_MAX_PAGES_LIMIT` | `1000` | Hard ceiling on a single crawl's page count |

Requests exceeding a ceiling are rejected with `422`. The per-domain
`CRAWL_DELAY_SECONDS` and `MAX_CONCURRENT_PER_DOMAIN` from
[Crawl politeness](crawl-politeness.md) pace the outbound captures.

---

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/crawls` | Start a crawl (`202 Accepted`) |
| `GET` | `/api/crawls` | List crawls, newest first |
| `GET` | `/api/crawls/{crawl_id}` | Config plus `urls_total` and `state_counts` |
| `GET` | `/api/crawls/{crawl_id}/captures` | Paginated admitted URLs, ordered by depth |
| `DELETE` | `/api/crawls/{crawl_id}` | Cancel a running crawl |

The MCP server mirrors the same operations with the `start_crawl`, `get_crawl`,
`list_crawl_captures`, and `cancel_crawl` tools; see [MCP server](mcp.md). The
admin interface exposes a crawl list, a new-crawl form, and a per-crawl detail
page with progress-by-state counts and a cancel action.

---

## Operational notes

- Link discovery runs in the extraction worker, so a crawl advances only while
  `scrape_worker` and the capture pipeline are running.
- The reserve-then-enqueue of each child is deliberately at-most-once: a process
  crash between reserving a URL in the frontier and enqueuing its capture
  abandons that one discovered URL rather than risking a duplicate capture. The
  invariant that must hold — never enqueue a URL twice — always holds.
- The `max_pages` check is re-evaluated before each child, so a burst of links
  cannot overshoot the cap. Under concurrent expansion the cap may be reached a
  hair late, never silently exceeded without a log line.
- Crawl lineage lives entirely in the `crawl_jobs` and `crawl_urls` tables; the
  core `capture_jobs` schema is unchanged, so ordinary single captures are
  unaffected.
