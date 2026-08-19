---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "OpenAI Codex (GPT-5)"
  date: "2026-08-19"
---

# Scrapper

## Disclaimer

This work is subject to the methodological caveats and commitments described in [DISCLAIMER.md](./DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

Scrapper captures rendered web pages, stores accepted HTML, and extracts searchable text through a RabbitMQ worker. It includes a FastAPI service, a PostgreSQL persistence adapter, and a small Flask admin interface for inspecting and managing captures.

The project boundary and explicit non-goals are defined in
[PURPOSE.md](./PURPOSE.md).

## Lab posture

In this lab scenario, we are **assessing alternatives** for acquiring authorized test data and **validating behavior** at anti-bot, network-policy, and timeout boundaries. Scrapper detects challenge pages, discards their HTML on the automated path, and can pause the durable workflow for an authorized operator using a visible noVNC browser. In that visible session the page an operator reviews is imported on their authority, because anti-bot vendors leave challenge markers in the DOM after clearing and re-classifying would reject a page that is demonstrably fine. It does not solve or bypass CAPTCHAs. Run experiments only against systems you own or are explicitly authorized to test.

## What it provides

- Rendered-page capture with Selenium, bounded navigation retries, and a killable whole-capture deadline.
- Public-network enforcement before the initial request, on every browser HTTP(S) request, and on the final URL.
- Typed capture outcomes that prevent challenge, blocked, empty, timed-out, or failed HTML from being stored.
- A bounded, operator-authenticated noVNC handoff for resolving an authorized challenge without an external solver — see [Human interaction over noVNC](./docs/novnc.md).
- A screenshot of every failed capture, retained in object storage and served as a time-limited URL, so a discarded challenge body still leaves a record of what blocked it — see [Capture evidence](./docs/capture-evidence.md).
- Shared per-registrable-domain crawl delay and concurrency leases for queued and scheduled captures, with crash recovery — see [Crawl politeness](./docs/crawl-politeness.md).
- An operator maintenance desk that lists open interaction sessions, reaps the ones past their deadline, requeues captures abandoned by a dead worker, and prunes published outbox rows — see [Maintenance desk](./docs/maintenance.md).
- Structured markdown beside the flat extracted text — headings, lists, links and code fences preserved, page furniture dropped — so a capture can be chunked, embedded or handed to a model without losing its shape; see [Markdown extraction](./docs/markdown.md).
- A retrieval index over captured pages: markdown is chunked on heading boundaries, embedded locally through Ollama with no API key and no content leaving the host, and stored as pgvector vectors in the same transaction as the capture — so deleting a page drops its passages and retrieval can never cite what no longer exists; see [Retrieval index](./docs/rag.md).
- Semantic search over that index on REST, MCP and the admin — one use case behind all three, returning passages that cite their capture, URL and section, and reporting an unbuilt index or unreachable model as an error rather than as an empty result.
- Capture logs where a stack trace means a capture actually failed: recoverable navigation retries log one quiet line, and only the terminal failure keeps its traceback — see [Reading the logs](./docs/logging.md).
- Persisted capture state and append-only transitions from submission through extraction.
- Durable HTML storage in PostgreSQL.
- A transactional outbox that retains extraction work while RabbitMQ is unavailable.
- An isolated, credential-free Chromium service with a read-only filesystem and constrained runtime.
- Paginated API search and text lookup by URL or capture ID.
- Custom HXL extractors scoped to an exact URL, a domain, or a URL pattern that turn
  matching captures into typed JSON records with per-field coverage diagnostics —
  see [Extractors](./docs/extractors.md) and [Extractor export/import](./docs/extractor-portability.md).
- Admin dashboard, capture browser, deletion, re-queue, scrape submission, and
  extractor management (create/edit/toggle/delete plus dry-run preview with
  per-field coverage) at `/extractors`.
- An MCP server exposing capture, search, context-window-sliced text, and extractor
  tools to AI agents, with untrusted-content provenance envelopes on every
  web-derived payload — see [MCP server](./docs/mcp.md).
- Per-URL recurring capture schedules with standard five-field cron expressions,
  independent run history, and content-addressed reuse — see
  [Scheduler](./docs/scheduler.md).
- Depth-bounded crawling: capture a seed URL and follow its in-scope links up to
  a bounded depth and page count, enqueuing every discovered page as an ordinary
  capture paced by the same per-domain politeness gate. Discovered links are
  canonicalized (tracking parameters dropped) and, by default, checked against
  each site's robots.txt with `Crawl-delay` honored. A crawl settles itself when
  its frontier stops moving — `completed` when pages were captured, `failed`
  when none were — while crawls parked on an anti-bot challenge stay `running`
  and report an `awaiting_human` count so a blocked crawl is visibly waiting on
  an operator rather than silently stalled — see
  [Crawling](./docs/crawl.md).
- Firecrawl webhook ingestion: pages rendered by an external crawler are stored
  through the same HTML-plus-outbox transaction a capture uses, so extraction and
  extractors run over them unchanged, while being permanently recorded as
  externally sourced so they never pass for policy-validated captures — see
  [Firecrawl ingestion](./docs/firecrawl-ingest.md).
- Typed Python 3.12 code with Ruff, strict mypy, and a branch-aware 90% coverage gate.

## Architecture

| Component | Responsibility | Default port |
| --- | --- | --- |
| FastAPI (`src.app`) | Owns the public REST contract, capture state, persistence, and outbox transaction | `5006` |
| Capture service (`src.capture_app`) | Runs bounded Chromium capture without database or broker credentials | internal `5010` |
| Interaction service (`src.interaction_app`) | Runs one visible browser plus noVNC using ephemeral session credentials and no database or broker credentials | internal `5020`; host-loopback `6080` |
| Capture worker (`src.workers.capture_worker`) | Consumes durable capture jobs and calls the isolated browser service | — |
| Scheduler worker (`src.workers.scheduler_worker`) | Runs one bounded sweep of due recurring captures | — |
| Outbox worker (`src.workers.outbox_worker`) | Publishes committed extraction events with retry accounting | — |
| Extraction worker (`src.workers.scrape_worker`) | Converts stored HTML into normalized visible text | — |
| Flask admin (`src.admin.app`) | Browses exact workflow state/history and durably requeues extraction | `5007` |
| MCP server (`src.mcp_server`) | Serves capture/search/text/extractor tools to AI agents over stdio | stdio |
| PostgreSQL | Stores capture jobs, transitions, HTML, outbox events, extracted text, and crawl-pacing state | `5432` |
| RabbitMQ | Delivers already-committed extraction events to workers | `5672` |

For each REST or MCP submission, one transaction persists `queued` plus a
`capture_queue` outbox event and returns immediately. The outbox dispatcher
publishes that event, and `capture_worker` advances the same record to
`navigating` before calling the private capture service. Scheduled captures run in scheduler workers. Scheduler workers use leased row claims
with `FOR UPDATE SKIP LOCKED`, so multiple workers may sweep safely. The capture service has no
database or RabbitMQ credentials. Browser startup rotates through a sampled
pool of Chrome-on-Linux user-agents, rejects headless markers, and falls back to
a fixed compatible value if necessary. This normalizes the authorized lab
fixture; it does not solve a challenge. The request guard enforces public-only
destinations, and unresolvable third-party subresources are refused and stored
in `unresolved_resources` without condemning an otherwise valid capture.

Before either a queued capture or a scheduled refetch reaches Chromium, the
worker reserves a per-domain turn and an expiring concurrency slot in a shared
PostgreSQL ledger, serialized by a per-domain advisory lock. Every worker reads
the same ledger over its database connection, so REST, MCP, admin-triggered
jobs, and schedules obey one pacing policy regardless of which host they run on. The
default is five seconds and one in-flight capture per registrable domain.

For an accepted page, one database transaction stores the HTML, advances the job to `captured`, and inserts a versioned extraction event in `outbox_events`. The outbox worker publishes that event and marks it delivered only after broker acceptance. The extraction worker then advances `captured → extracting → ready`; a processing error ends at `failed`. Manual requeue uses the same state-plus-outbox transaction and never publishes directly from the admin request.

When a supported full-page challenge is detected, its HTML is discarded and the capture pauses at `awaiting_human`. An authorized operator may create a linked `interaction_sessions` attempt from REST, MCP, or the admin capture page. The API returns a session-scoped noVNC viewer URL once; it is never persisted. After the operator acts, resolve reclassifies the rendered page: a valid page commits through the normal HTML-plus-outbox boundary, an unchanged challenge remains active, and expiry/cancellation/failure closes the interaction without inventing captured content.

After visible-text extraction succeeds, the worker also runs every enabled [HXL extractor](./docs/extractors.md) whose scope matches the capture URL and upserts one structured-records row per (capture, extractor) pair. Extractor failures are logged and never block the text pipeline; requeue re-runs extractors idempotently.

See [Architecture](./docs/architecture.md) for the full boundary, state, failure, and deployment model,
[Network policy](./docs/network-policy.md) for how capture destinations and subresources are validated,
and [Dual-track capture](./docs/dual-track-capture.md) for the Selenium/Playwright engine fallback.

### Capture outcomes

Submission returns `202 Accepted`; durable evidence is read from
`GET /api/captures/{capture_id}` or MCP `get_capture`.

| Outcome | Persisted state | HTML stored? | Meaning |
| --- | --- | --- | --- |
| `captured` | `captured`, then `extracting`/`ready` | Yes | A rendered document passed policy and challenge classification. |
| `blocked_by_policy` | `failed` | No | A navigation, subresource, redirect, or final destination resolved to a non-public address. |
| `challenge_detected` | `awaiting_human` | No | A supported full-page challenge was detected; an authorized operator may start a bounded noVNC interaction. |
| `navigation_failed` | `failed` | No | Navigation was exhausted or the rendered document was empty. |
| `deadline_exceeded` | `failed` | No | The process-group deadline expired and the browser tree was terminated. |
| `capture_failed` | `failed` | No | An unexpected capture or child-process failure occurred. |
| `not_modified` | `captured` when prior content is reused; `failed` otherwise | Reuses the prior capture's HTML | A scheduled refetch sent conditional headers and the server answered `304`. The prior content is re-attached and the run is reported unchanged. With no prior content to reuse, the capture fails with `not_modified_without_prior`. |

## Quick start with Docker

Prerequisites: Docker with Compose support.

```bash
cp .env.example .env
# Replace both POSTGRES_*_PASSWORD values, ADMIN_SECRET_KEY, and both INTERACTION_*_TOKEN secrets.
docker compose up --build
```

Then open:

- API documentation: <http://localhost:5006/docs>
- Health check: <http://localhost:5006/health>
- Admin interface: <http://localhost:5007>
- noVNC viewer: <http://localhost:6080/vnc.html> (session token required; normally opened from the admin/API return value)

> [!IMPORTANT]
> The bundled services are development defaults. Use unique credentials, restrict exposed ports, and add authentication before exposing the API or admin interface to an untrusted network.

## Local development

Prerequisites: Python 3.12, [uv](https://docs.astral.sh/uv/), Chrome/Chromium, and RabbitMQ when exercising capture submission.

```bash
cp .env.example .env
make install
make check
```

Run individual processes in separate terminals:

```bash
make run
make worker
make admin
.venv/bin/python -m src.workers.outbox_worker
.venv/bin/python -m src.workers.capture_worker
.venv/bin/python -m src.workers.scheduler_worker  # safe to run several; claims are leased
```

The MCP server runs on stdio and is started by an MCP client rather than kept
running in a terminal:

```bash
claude mcp add scrapper -- uv run scrapper-mcp
```

PostgreSQL is the only supported database. Set the `POSTGRES_*` variables to point at your server; `docker compose up` provisions one.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Bounded dependency readiness and application version |
| `GET` | `/metrics` | Prometheus-format aggregate boundary timings |
| `POST` | `/api/scrape` | Queue a URL capture (`202 Accepted`) |
| `GET` | `/api/captures/{capture_id}` | Read current persisted state and sanitized capture evidence, including `screenshot_url` for a failed capture |
| `POST` | `/api/captures/{capture_id}/interaction-sessions` | Start a bounded visible-browser session and return its sensitive viewer URL once |
| `GET` | `/api/interaction-sessions/{session_id}` | Read non-secret interaction metadata |
| `POST` | `/api/interaction-sessions/{session_id}/resolve` | Reclassify the visible page and import it only when accepted |
| `DELETE` | `/api/interaction-sessions/{session_id}` | Cancel an active interaction and fail the capture cleanly |
| `GET` | `/api/search` | Search captures with pagination |
| `GET` | `/api/search/semantic` | Search captured pages by meaning; returns citable passages |
| `GET` | `/api/text-content` | Retrieve extracted text by `url` or `content_id`; `format=markdown` returns the structured rendering |
| `POST` | `/api/extractors` | Define an HXL extractor for a URL/domain/pattern scope |
| `GET` | `/api/extractors` | List extractor definitions |
| `GET` | `/api/extractors/{extractor_id}` | Read one extractor definition |
| `PUT` | `/api/extractors/{extractor_id}` | Update an extractor in place (rule re-validated) |
| `DELETE` | `/api/extractors/{extractor_id}` | Delete an extractor and its stored results |
| `POST` | `/api/extractors/{extractor_id}/test` | Dry-run an extractor against a stored capture |
| `GET` | `/api/extractors/export` | Export every extractor as one portable bundle |
| `GET` | `/api/extractors/{extractor_id}/export` | Export one extractor as a portable bundle |
| `POST` | `/api/extractors/import` | Import a bundle (conflict policy, dry-run, per-item report) |
| `GET` | `/api/extractions` | List structured records stored for a capture (`content_id`) |
| `POST` | `/api/collections` | Create a collection, curated or rule-defined |
| `GET` | `/api/collections` | List collections, ordered by name |
| `GET` | `/api/collections/{collection_id}` | Read one collection with its effective member count |
| `PATCH` | `/api/collections/{collection_id}` | Rename a collection, leaving its rule and edits untouched |
| `DELETE` | `/api/collections/{collection_id}` | Delete a collection; membership edits cascade away |
| `GET` | `/api/collections/{collection_id}/members` | Read the effective member set, marking hand-picked captures |
| `POST` | `/api/collections/{collection_id}/members` | Pin a capture, clearing any prior exclusion (idempotent) |
| `POST` | `/api/collections/{collection_id}/exclusions` | Veto a capture; exclusion overrides a rule match and a pin |
| `DELETE` | `/api/collections/{collection_id}/members/{scrap_id}` | Drop a hand edit, returning the capture to rule control |
| `POST` | `/api/schedules` | Create a recurring URL capture schedule |
| `GET` | `/api/schedules` | List recurring capture schedules |
| `GET/PATCH/DELETE` | `/api/schedules/{schedule_id}` | Read, update, or delete a schedule |
| `GET` | `/api/schedules/{schedule_id}` | Read one recurring capture schedule |
| `PATCH` | `/api/schedules/{schedule_id}` | Update a schedule's cron expression or enabled state |
| `DELETE` | `/api/schedules/{schedule_id}` | Delete a schedule and stop future refetches |
| `GET` | `/api/schedules/{schedule_id}/runs` | Read append-only schedule run history |
| `POST` | `/api/crawls` | Start a depth-bounded crawl from a seed URL (`202 Accepted`) |
| `POST` | `/api/crawls/sitemap` | Start a sitemap-seeded crawl through the durable document queue (`202 Accepted`) |
| `GET` | `/api/crawls` | List crawls, each with an `awaiting_human` parked-capture count |
| `GET` | `/api/crawls/{crawl_id}` | Read crawl config plus derived progress counts |
| `GET` | `/api/crawls/{crawl_id}/captures` | Read a crawl's admitted URLs, ordered by depth |
| `GET` | `/api/crawls/{crawl_id}/sitemaps` | Read sitemap lineage and aggregate discovery evidence |
| `DELETE` | `/api/crawls/{crawl_id}` | Cancel a running crawl |
| `POST` | `/api/collections` | Create a collection, curated or rule-defined (`201 Created`) |
| `GET` | `/api/collections` | List collections and how each resolves membership |
| `GET` | `/api/collections/{collection_id}` | Read one collection plus its effective member count |
| `PATCH` | `/api/collections/{collection_id}` | Rename a collection |
| `DELETE` | `/api/collections/{collection_id}` | Delete a collection; captures are never deleted |
| `GET` | `/api/collections/{collection_id}/members` | Read the effective member set |
| `POST` | `/api/collections/{collection_id}/members` | Pin a capture into a collection (`201 Created`) |
| `POST` | `/api/collections/{collection_id}/exclusions` | Veto a capture, overriding rule and pin (`201 Created`) |
| `DELETE` | `/api/collections/{collection_id}/members/{scrap_id}` | Clear a hand edit, restoring rule control |
| `POST` | `/api/ingest/firecrawl` | Store pages from a signed Firecrawl webhook as externally sourced captures (`202 Accepted`) |
`GET /health` performs bounded database, broker, and capture-service dependency readiness checks and returns `503` with sanitized dependency status when degraded. Runtime logs are structured JSON and propagate `capture_id` across API, outbox, worker, scheduler, and extraction boundaries. `GET /metrics` publishes aggregate `capture_render_seconds`, `crawl_delay_wait_seconds`, and `concurrency_slot_wait_seconds` measurements without capture content or secrets. Set `METRICS_DSN` to point every producer and the endpoint at a shared PostgreSQL aggregate store, so worker observations remain visible across process boundaries; unset, each process keeps its own in-memory aggregates.

Accepted submission example (`202 Accepted`):

```bash
curl -X POST http://localhost:5006/api/scrape \
  -H 'content-type: application/json' \
  -d '{"url":"https://example.com"}'
```

```json
{
  "capture_id": 17,
  "state": "queued",
  "url": "https://example.com/",
  "capture": {
    "capture_id": 17,
    "state": "queued",
    "requested_url": "https://example.com/",
    "title": "",
    "elapsed_seconds": 0.0,
    "unresolved_resources": []
  }
}
```

Poll persisted workflow state independently of the original request:

```bash
curl -fsS http://localhost:5006/api/captures/17
```

```json
{
  "capture_id": 17,
  "state": "ready",
  "content_id": 7,
  "outcome": "captured",
  "requested_url": "https://example.com/",
  "final_url": "https://example.com/",
  "title": "Example Domain",
  "elapsed_seconds": 0.81,
  "content_sha256": "31cbda82ae6aaca6662eb6555637185cc8c40a4e6ec197f5f1ef73d9d7a20b24",
  "http_status": 200,
  "etag": "\"abc123\"",
  "last_modified": "Wed, 06 Aug 2026 15:20:00 GMT",
  "unresolved_resources": []
}
```

Challenge handoff example returned by the status endpoint:

```json
{
  "capture_id": 18,
  "state": "awaiting_human",
  "outcome": "challenge_detected",
  "requested_url": "https://example.com/",
  "final_url": "https://example.com/",
  "title": "Just a moment...",
  "elapsed_seconds": 1.24,
  "content_sha256": "31cbda82ae6aaca6662eb6555637185cc8c40a4e6ec197f5f1ef73d9d7a20b24",
  "unresolved_resources": [],
  "error_code": "challenge_detected",
  "message": "An anti-bot challenge blocked capture."
}
```

Start the visible session with the operator credential using `POST /api/captures/{capture_id}/interaction-sessions`. Treat `viewer_url` as a secret and do not log it:

```bash
curl -fsS -X POST http://localhost:5006/api/captures/18/interaction-sessions \
  -H "X-Interaction-Token: $INTERACTION_OPERATOR_TOKEN"
```

After acting in the returned noVNC browser, request classification and import with `POST /api/interaction-sessions/{session_id}/resolve`:

```bash
curl -fsS -X POST http://localhost:5006/api/interaction-sessions/SESSION_ID/resolve \
  -H "X-Interaction-Token: $INTERACTION_OPERATOR_TOKEN"
```

If the challenge is still present, the session remains active; no challenge HTML is stored. See [Human interaction over noVNC](./docs/novnc.md) for secure access, expiry, cancellation, REST, admin, and MCP examples.

Timed-out captures use `state: failed`, `outcome: deadline_exceeded`, and
`error_code: capture_deadline_exceeded`. Runtime OpenAPI is available at
`/openapi.json`; the reviewed snapshot is committed at
[`docs/api/openapi.json`](./docs/api/openapi.json).

RabbitMQ availability is outside the HTTP commit boundary. `202 Accepted`
means the queued capture and capture-dispatch event committed together. After
rendering, accepted HTML, the `captured` transition, and the extraction event
commit atomically. If RabbitMQ is down, the dispatcher records a sanitized
failed attempt and retries the retained event on a later poll.

### Client surfaces

- REST/OpenAPI exposes capture submission, polling, operator-authenticated interaction sessions, scoped extractor CRUD, dry-run coverage, and stored structured results.
- The MCP server (`scrapper-mcp`) uses the same queue-first capture transaction
  as REST, exposes `start_capture_interaction`, `get_interaction_session`,
  `resolve_capture_interaction`, and `cancel_capture_interaction`, and also mirrors schedule CRUD/run history; see
  [MCP server](./docs/mcp.md).
- The admin displays exact workflow state, transition history, sanitized errors, the noVNC start/resolve/cancel flow, transactional requeue, extractor management/dry-run screens, and matching extractor result status with JSON copy/download actions.
- The CLI reads already stored content and is unaffected by capture submission changes.
- No language SDK is shipped by this repository; REST and MCP are the two supported client surfaces and are kept in step.

See [CHANGELOG.md](./CHANGELOG.md), the
[2.3.0 migration guide](./docs/migrations/2.3.0-runtime-integrity.md), and the
[2.3.0 release notes](./docs/releases/2.3.0.md) before upgrading an existing
client or database.

## Operational CLI

The CLI emits machine-readable JSON and uses the same database configuration as the services.

```bash
uv run scrapper content
uv run scrapper text --pretty
```

## Configuration

Copy `.env.example` to `.env`. The table below is generated from
`src/config.py` by `make docs-gen` — do not edit it by hand.

<!-- config:start -->
| Variable | Default | Description |
| --- | --- | --- |
| `APP_NAME` | `Scrapper API` | Service title shown in API docs |
| `APP_VERSION` | `2.3.0` | Reported service version; defaults to the installed package version |
| `POSTGRES_DB` | `database` | PostgreSQL database name |
| `POSTGRES_RUNTIME_USER` | `scrapper_runtime` | Data-only PostgreSQL runtime role name |
| `POSTGRES_RUNTIME_PASSWORD` | `password` | Data-only PostgreSQL runtime role password |
| `POSTGRES_OWNER_USER` | `scrapper_owner` | Migration-only PostgreSQL owner role name |
| `POSTGRES_OWNER_PASSWORD` | `password` | Migration-only PostgreSQL owner role password |
| `POSTGRES_HOST` | `db` | PostgreSQL host name |
| `POSTGRES_PORT` | `5432` | PostgreSQL TCP port |
| `RABBITMQ_URL` | `amqp://guest:guest@rabbitmq/` | AMQP connection URL |
| `MINIO_ENDPOINT` | `http://minio:9000` | S3-compatible object storage endpoint |
| `MINIO_ROOT_USER` | `scrapper` | Object storage access key |
| `MINIO_ROOT_PASSWORD` | `change-me` | Object storage secret key |
| `MINIO_BUCKET` | `scrapper-evidence` | Bucket holding capture evidence objects |
| `MINIO_SECURE` | `false` | Use TLS when talking to object storage |
| `SCREENSHOT_ON_SUCCESS` | `false` | Retain a screenshot of successfully captured pages, not only failed ones. Off by default: a successful capture already stores its HTML, so the image is an extra object per captured page |
| `EVIDENCE_URL_TTL_SECONDS` | `900` | Lifetime of a generated capture-evidence URL in seconds |
| `OUTBOX_POLL_INTERVAL` | `1.0` | Seconds the outbox dispatcher waits between delivery batches |
| `OUTBOX_BATCH_SIZE` | `100` | Maximum pending outbox events attempted in one delivery batch |
| `SCRAPER_API_URL` | `http://web:5006/api` | Base URL the admin UI uses to reach the scraper API |
| `CAPTURE_SERVICE_URL` | `unset` | Private base URL for the isolated capture service; local capture when unset |
| `CAPTURE_SERVICE_REQUEST_TIMEOUT` | `100` | HTTP timeout for isolated capture requests; keep above capture deadline |
| `INTERACTION_SERVICE_URL` | `unset` | Private base URL for the isolated visible-browser controller |
| `INTERACTION_SERVICE_TOKEN` | `change-me` | Bearer token shared only by the API and interaction controller |
| `INTERACTION_OPERATOR_TOKEN` | `change-me` | Operator token required by public interaction-management endpoints |
| `INTERACTION_SERVICE_REQUEST_TIMEOUT` | `30` | HTTP timeout for visible-browser controller requests |
| `INTERACTION_SESSION_TTL_SECONDS` | `600` | Operator interaction lifetime in seconds (60 to 3600) |
| `NOVNC_PUBLIC_URL` | `http://127.0.0.1:6080/vnc.html` | Operator-reachable noVNC viewer URL; publish only through a trusted channel |
| `NOVNC_TOKEN_FILE` | `/run/scrapper/novnc.tokens` | Ephemeral websockify token-map file inside the interaction container |
| `CRAWL_DELAY_SECONDS` | `5.0` | Minimum seconds between outbound captures of one registrable domain |
| `MAX_CONCURRENT_PER_DOMAIN` | `1` | Maximum simultaneous captures per registrable domain; zero disables the cap |
| `CAPTURE_MAX_CONCURRENCY` | `4` | Maximum simultaneous browser renders inside one capture service container; zero disables the cap. Bounds Chromium against the container's pids_limit and shm_size, so it must be raised only alongside those |
| `METRICS_DSN` | `unset` | Optional PostgreSQL DSN for cross-process Prometheus metric aggregates; unset keeps aggregates in process memory |
| `CRAWL_SLOT_LEASE_SECONDS` | `120.0` | Crash-recovery lifetime for a shared per-domain capture slot |
| `SCHEDULER_CLAIM_LEASE_SECONDS` | `7200.0` | Crash-recovery lifetime for a claimed scheduled refetch; keep above the maximum crawl wait plus capture deadline |
| `CRAWL_MAX_DEPTH_LIMIT` | `5` | Hard ceiling on a crawl's requested link-following depth |
| `CRAWL_DEFAULT_MAX_PAGES` | `100` | Default page cap for a crawl when the request omits one |
| `CRAWL_MAX_PAGES_LIMIT` | `10000` | Hard ceiling on the number of pages a single crawl may capture |
| `CRAWL_RESPECT_ROBOTS` | `true` | Default for whether a crawl honors robots.txt and Crawl-delay |
| `CRAWL_ROBOTS_USER_AGENT` | `*` | User-agent token matched against robots.txt groups |
| `CRAWL_ROBOTS_TIMEOUT` | `10.0` | HTTP timeout in seconds for fetching a site's robots.txt |
| `ADMIN_SECRET_KEY` | `change-me` | Flask session signing secret |
| `BROWSER_HEADLESS` | `true` | Run Chrome without a visible window |
| `BROWSER_PAGE_LOAD_TIMEOUT` | `20` | Page-load timeout in seconds |
| `BROWSER_CAPTURE_TIMEOUT` | `90` | Hard whole-capture deadline in seconds, including browser startup and teardown |
| `CAPTURE_ENGINE_TRACK` | `selenium` | Dual-track capture order: `selenium` tries Selenium then falls back to Playwright, `playwright` inverts it, and the `_only` tracks disable fallback |
| `NAVIGATION_RETRIES` | `3` | Maximum page-load attempts |
| `NAVIGATION_RETRY_DELAY` | `1.0` | Delay between navigation retries in seconds |
| `FIRECRAWL_INGEST_SECRET` | `` | Shared secret verifying the HMAC-SHA256 `X-Firecrawl-Signature` on `POST /api/ingest/firecrawl`. Empty disables the endpoint, so a deployment that never ingests exposes no unauthenticated write path |
| `FIRECRAWL_INGEST_MAX_BYTES` | `10485760` | Largest accepted Firecrawl webhook body in bytes |
| `OLLAMA_BASE_URL` | `http://ollama:11434/` | Ollama server used for embeddings. Local by default so no API key travels with a deployment and no captured content leaves the host |
| `EMBEDDING_MODEL` | `nomic-embed-text` | Embedding model name. Its output width is baked into the capture_chunks.embedding column, so changing this to a model of a different width requires a migration and a full re-embed |
| `EMBEDDING_REQUEST_TIMEOUT` | `120.0` | Timeout in seconds for one embedding request |
| `EMBEDDING_BATCH_SIZE` | `25` | Captures embedded per sweep before the worker yields |
| `EMBEDDING_POLL_INTERVAL` | `15.0` | Seconds between embedding sweeps when nothing is pending |
| `LOG_LEVEL` | `INFO` | Root log level for all processes |
<!-- config:end -->

> [!WARNING]
> `.env` was historically tracked. Rotate any credential that has appeared in repository history; deleting the current file does not remove old Git objects.

## Quality gates

`make check` is the canonical local gate and matches CI:

```bash
make lint
make format-check
make typecheck
make test
make docs-check
make test-final-image
```

Pytest measures all of `src`, including branches, and fails below 90% total coverage. `make docs-check` verifies both generated configuration documentation and the saved OpenAPI document. `make test-final-image` separately builds the real capture image and runs deterministic JavaScript-render, challenge, unsafe-redirect, and hard-deadline scenarios under the deployed container controls.

For a tagged release, run `make release-check`, create the version tag on the
validated commit, then run `make release-artifacts`. The latter refuses tracked
worktree changes or a tag that does not point at `HEAD`, builds the source,
wheel, sdist, and three Docker targets, and writes `SHA256SUMS` plus a
commit-bound `release-manifest.json` under `artifacts/release/`.

## Project layout

```text
src/api/       HTTP routes and schemas
src/admin/     Operational web interface and templates
src/db/        Persistence protocol and adapters
src/domain/    Capture state machine and extraction domain models
src/services/  Browser, navigation, extraction, and queue boundaries
src/mcp_server/ Model Context Protocol server for AI agents
src/application/ Use cases shared by the REST, admin, and MCP surfaces
src/workers/   Capture, scheduler, outbox, and text-extraction workers
docs/          Architecture, noVNC, MCP, scheduler, network policy, OpenAPI, and migration guidance
tests/         Unit and in-process integration tests
```

## Troubleshooting

- Chrome fails in a container: rebuild the `capture` target, confirm 2 GB shared memory and the tmpfs mounts, and verify `docker/chromium-seccomp.json` is applied. Do not switch to `seccomp=unconfined` or add `--no-sandbox`.
- Capture remains `queued`: inspect the capture outbox event, `outbox_worker`, RabbitMQ, and `capture_worker` logs.
- Capture becomes `failed` with `blocked_by_policy`: do not retry the same private/non-public target unchanged.
- Capture becomes `awaiting_human` with `challenge_detected`: use the authorized noVNC flow or cancel; do not start an unchanged automated retry loop.
- Crawl jobs pause before navigation: inspect the shared ledger volume and the `CRAWL_DELAY_SECONDS`, `MAX_CONCURRENT_PER_DOMAIN`, and `CRAWL_SLOT_LEASE_SECONDS` values; do not delete a live ledger to force a turn.
- noVNC cannot connect: confirm `interaction` is healthy, port `6080` is bound only to localhost, the session has not expired, and the exact return-once viewer URL is being used through a local browser or SSH tunnel.
- Resolve keeps the interaction active: the challenge may remain; continue only when authorized, or cancel the session. Scrapper never invokes an external solver.
- Capture becomes `failed` with `capture_service_unavailable`: inspect the private `capture` service health and worker logs.
- Capture becomes `failed` with `deadline_exceeded`: raise `BROWSER_CAPTURE_TIMEOUT` only after confirming the target is authorized and normally needs more time.
- Extraction remains at `captured`: inspect `outbox_worker` delivery attempts and RabbitMQ health. The committed HTML and event remain in PostgreSQL for retry.
- Schedules do not fire: confirm exactly one `scheduler_worker` is running and inspect `next_run_at` plus its logs.
- Extraction remains at `extracting` or ends at `failed`: inspect `scraper_worker`; use the admin requeue action only after resolving the failure.
- Text lookup returns `404`: the worker may not have processed the capture yet; re-queue it from the admin interface.
- PostgreSQL connection fails: confirm all `POSTGRES_*` values match the database service.
