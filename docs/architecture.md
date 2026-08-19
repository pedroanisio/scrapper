---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "OpenAI Codex (GPT-5)"
  date: "2026-08-19"
last_verified: "2026-08-19"
release: "2.3.0"
---

# Scrapper architecture

## Purpose and lab boundary

Scrapper is a lab system for assessing authorized alternatives for rendered-page acquisition and validating network-policy, anti-bot classification, deadline, persistence, and delivery behavior. It detects and reports challenge pages; it does not solve or bypass CAPTCHAs. Experiments must target systems the operator owns or is explicitly authorized to test.

## Runtime topology

```text
HTTP client ─► web API ─┐
                        ├─► PostgreSQL: queued capture + capture_queue event
AI agent ───► MCP ──────┘                         │
                                                  ▼
                                     outbox worker ─► RabbitMQ
                                                            │
                                                            ▼
                                                   capture worker ─┐
                                                                  │
scheduler worker ─► due schedule + run history ───────────────────┤
                                        shared crawl turns + slots │
                                                                  ▼
                                             credential-free capture service
                                                   Selenium / Playwright
                                                                  │
                                                                  ▼
                                                   public web destination
                                                                  │
                                       accepted HTML + scrape_queue event
                                                                  ▼
                                     outbox worker ─► RabbitMQ ─► extraction worker
                                                                  │
                                                                  ▼
                                             text + HXL results + terminal state

awaiting_human capture ─► web API / MCP / admin ─► interaction_sessions
                                                        │
                                                        ▼
                                     credential-free interaction service
                                      visible Chromium ─► Xvfb / x11vnc
                                                        │
                                                        ▼
                                      localhost-only noVNC / websockify
                                                        │
                                                authorized operator
```

The public `web` image contains no Chromium. The private capture service contains Chromium but receives no PostgreSQL or RabbitMQ credentials and exposes no host port. A separate credential-free interaction service contains the visible browser stack; it receives only an internal service token and exposes no database or broker credentials. Its noVNC port is published on host loopback only. The database is the source of truth for workflow state, recurring schedules, run history, interaction metadata, and pending work; RabbitMQ is a delivery mechanism, not the transaction boundary. `capture_worker` performs queue-driven captures. Scheduler replicas atomically lease due rows with `FOR UPDATE SKIP LOCKED` and settle crawls whose frontier can no longer progress; Compose currently starts one replica, but correctness does not depend on that count.

Both capture executors acquire the same per-registrable-domain controls before
calling the isolated browser service. Atomic future-turn reservations enforce
`CRAWL_DELAY_SECONDS`; expiring slot leases enforce
`MAX_CONCURRENT_PER_DOMAIN` and recover capacity after a process crash. Compose
share one PostgreSQL ledger. Per-domain advisory transaction locks serialize
each read-modify-write decision without blocking unrelated domains. The same
contract works across processes and hosts that connect to the database.

For a crawl that honors robots.txt, the extraction worker fetches each host's
`/robots.txt` while expanding a page — a small text `GET`, validated through the
same `PublicNetworkPolicy` SSRF guard as every capture destination and fetched
fail-open. This is the one sanctioned public-web egress outside the isolated
browser services; it moves no credentials and stores nothing. A discovered
`Crawl-delay` is written to the shared ledger as a per-domain directive, which
`get_crawl_policy` reads back so a domain is paced at the stricter of the
configured floor and the site's request. Discovered links are canonicalized
before entering the frontier (tracking parameters dropped, query sorted), so
tracking-tagged variants of one page dedupe to a single capture.

A crawl reaches a terminal state by two paths, because one is not sufficient.
The extraction worker settles a crawl the moment expansion observes an empty
frontier, but expansion runs only after a *successful* extraction — so a crawl
whose last outstanding capture failed is never evaluated and would hold
`running` indefinitely. The scheduler worker therefore also sweeps running
crawls each tick, settling any whose frontier can no longer move: `completed`
when at least one page was captured, `failed` when every admitted URL failed.
Captures parked on a human challenge are excluded from both paths, since an
operator can still resolve them and grow the frontier; those crawls stay
`running` and report a non-zero `awaiting_human` on every surface. See
[Crawling](./crawl.md).

## Capture and extraction state machine

The persisted success path is `queued → navigating → captured → extracting → ready`.

| Current state | Allowed next state | Meaning |
| --- | --- | --- |
| `queued` | `navigating` | A durable capture identifier exists. |
| `navigating` | `captured`, `awaiting_human`, `challenge`, `failed` | Browser execution is bounded and in progress; `challenge` remains a legacy-readable edge. |
| `awaiting_human` | `captured`, `failed` | Challenge HTML was discarded; a linked manual interaction may import a newly accepted page or close cleanly. |
| `captured` | `extracting` | Accepted HTML and its extraction outbox event committed together. |
| `extracting` | `ready`, `failed` | A worker owns the current extraction delivery. |
| `ready` | `captured` | Text is available; an operator may durably requeue it. |
| `failed` | `captured` | The sanitized error is retained; an operator may durably requeue it. |
| `challenge` | `awaiting_human` | Legacy challenge records migrate into the operator flow when an interaction starts. |

Every transition is appended to `capture_transitions`. Invalid skipped, reversed, or unsupported edges fail before persistence. `GET /api/captures/{capture_id}` and the admin interface read the same current record; the admin also renders its transition history.

A page ingested through `POST /api/ingest/firecrawl` (see [Firecrawl ingestion](./firecrawl-ingest.md)) enters this machine directly at `captured` via `complete_capture`, skipping `queued`, `navigating`, and challenge classification entirely — an external crawler already fetched and rendered the page, so there is nothing for this service to navigate or classify. The row it produces is otherwise an ordinary capture; its `capture_provenance` entry, not its state, is what marks it as not natively rendered.

An ingested page (`POST /api/ingest/firecrawl`) enters this machine at `captured` via `complete_capture`, skipping `queued`, `navigating`, and challenge classification entirely — a different engine already fetched it, so there is nothing here for this service to navigate or classify. Its `capture_provenance` row, not a state, is what distinguishes it from a native capture; from `captured` onward it moves through `extracting`/`ready`/`failed` exactly like any other row. See [Firecrawl ingestion](./firecrawl-ingest.md).

## Transaction and delivery boundaries

REST and MCP submission first commit a `queued` capture plus a versioned
`capture_queue` outbox event in one adapter transaction. They return `202`
or `status: accepted` without waiting for a browser. Once `capture_worker`
receives that event, it advances the capture to `navigating` and calls the
isolated capture service.

That first transition is an atomic delivery claim, not an unconditional state
update. `claim_capture` changes `queued` to `navigating` only when the row is
still queued and appends the transition in the same transaction. Concurrent or
redelivered consumers therefore produce exactly one winner; every loser exits
without launching a browser.

An accepted browser observation is then committed by one adapter transaction:

1. Insert accepted HTML into `scraps` unless the URL-content digest already exists.
2. Advance the matching `capture_jobs` row from `navigating` to `captured`.
3. Append the state change to `capture_transitions`.
4. Insert a versioned `scrape_queue` event into `outbox_events`.

If any write fails, all four effects roll back. The API never deletes an accepted capture merely because RabbitMQ is unavailable.

The outbox worker reads unpublished events in ID order. It marks an event published only after broker acceptance; a failed publish increments `attempts`, stores only the exception class in `last_error`, and leaves the event pending. Delivery is therefore at least once. Extraction writes are idempotent upserts, and the worker accepts both the version 1 JSON envelope and legacy positive-integer messages during migration.

## Capture throughput and horizontal scale

Capture concurrency is set by two numbers that must be raised together:

| Knob | Bounds | Default |
| --- | --- | --- |
| `CAPTURE_WORKER_REPLICAS` | How many captures the fleet pulls from the queue at once | `4` |
| `CAPTURE_MAX_CONCURRENCY` | How many renders one capture container runs at once | `4` |

Each `capture_worker` replica holds exactly one AMQP delivery
(`prefetch_count=1`) and renders it to completion, so **replica count is the
fleet's capture concurrency**. A single replica serializes everything: a large
crawl of one domain blocks unrelated domains for its entire run, even though
`CRAWL_DELAY_SECONDS` and `MAX_CONCURRENT_PER_DOMAIN` are per-domain and would
have let them through. The politeness gates are enforced by blocking sleeps
inside the worker thread, so a paced job occupies its replica while it waits —
the reason the gates alone do not produce parallelism.

Replicas are only safe because the capture service caps its own renders. Every
caller shares one `capture` container, so N replicas would otherwise mean N
simultaneous Chromium launches inside it. Keep replicas at or below
`CAPTURE_MAX_CONCURRENCY`; extra replicas gain nothing and merely queue inside
the capture service while holding an AMQP delivery.

### Why the container limits scale with the cap

`pids_limit` counts **threads, not processes**, and one headless Chromium render
costs roughly 100 of them. Measured on this image:

| Simultaneous renders | Peak threads |
| --- | --- |
| idle | ~20 |
| 1 | ~122 |
| 2 | 255 — hits a 256 limit and fails |
| 4 (limit 640) | ~500 |

At the old constant `pids_limit: 256`, two concurrent renders exhausted the
ceiling and Chromium died with `pthread_create: Resource temporarily
unavailable (11)`, surfacing as `Target crashed` / `TargetClosedError` and
`deadline_exceeded` — not as an obvious resource error. `CAPTURE_PIDS_LIMIT`
(default `640`) is therefore sized from `CAPTURE_MAX_CONCURRENCY` and must be
raised with it, along with the `/tmp` tmpfs that holds each launch's Chromium
profile.

Manual admin requeue uses a second atomic state-plus-outbox transaction. The HTTP request does not contact RabbitMQ directly.

Challenge classification instead advances the workflow to `awaiting_human` and persists no HTML. Starting a manual attempt creates one open `interaction_sessions` row, asks the isolated interaction controller to launch a visible browser, and then marks the session active. Only one requested/active session may exist for a capture. The viewer URL and its websockify token are returned once to the caller and never stored in PostgreSQL.

Resolution obtains a fresh classified snapshot from the interaction service. If a challenge remains, the session stays active and no content crosses the persistence boundary. If accepted, one adapter transaction inserts the new HTML, advances the capture to `captured`, appends both transitions, inserts the extraction outbox event, and resolves the session. A failure rolls all effects back. A timer revokes the websockify token and closes the browser at TTL even without a follow-up API call; resolution and cancellation perform the same cleanup immediately. A subsequent resolve reconciles expired session metadata and moves the capture to `failed` with sanitized evidence.

After visible-text extraction succeeds, the worker loads every enabled HXL extractor whose exact-URL, domain, or regex scope matches the captured URL. Each result is upserted by capture/extractor pair with its rule hash and diagnostics. One rule failure is logged and skipped without blocking visible text, message acknowledgement, or other matching rules. The REST and admin dry-run operations execute the same domain model without persisting a result.

## Browser isolation and network policy

The capture container runs as UID/GID `10001`, with a read-only root filesystem, all Linux capabilities dropped, `no-new-privileges`, a 256-process limit, 2 GB `/dev/shm`, and size-bounded tmpfs mounts for runtime profile data. It has no database or broker environment variables and no published host port.

The interaction container applies the same non-root, read-only, capability-free, no-new-privileges, seccomp, PID, shared-memory, and bounded-tmpfs controls. It runs one visible Chromium session at a time behind Xvfb, x11vnc, and websockify/noVNC. Docker's minimal init process reaps browser descendants after each session so they cannot accumulate against the PID limit. Raw VNC is reachable only inside the container, while noVNC binds to `127.0.0.1:6080` on the host. Remote operators must use an SSH tunnel or an authenticated TLS reverse proxy. Separate internal-service and operator tokens prevent a viewer credential from authorizing controller or public API calls. Viewer credentials are random, session-scoped, short-lived, return-once, and removed on close/expiry.

The visible browser reuses the same `PublicNetworkPolicy` before initial and final navigation. It does not automate the challenge, invoke an external solver, or guarantee acceptance; the challenge may remain after human action. Resolution always reclassifies before persistence, and challenge HTML never enters `scraps`, the extraction queue, REST responses, or MCP results. See [Human interaction over noVNC](./novnc.md).

Chromium keeps its own Linux namespace sandbox enabled. The repository profile is derived from the [Moby `seccomp/v0.2.1` default profile](https://github.com/moby/profiles/blob/seccomp/v0.2.1/seccomp/default.json), retains `SCMP_ACT_ERRNO` as the default action, and adds only `chroot`, `clone`, `clone3`, and `unshare`. Those syscalls are required by Chromium's documented [user, PID, and network namespace launcher](https://chromium.googlesource.com/chromium/src/+/refs/tags/151.0.7922.71/sandbox/linux/services/namespace_sandbox.cc). The deployment does not use `seccomp=unconfined` or `--no-sandbox`.

Browser startup rotates through a pool of distinct desktop Chrome-on-Linux user-agents sampled once from `fake-useragent`. Generated values containing a headless token are rejected. Pool size is a ceiling rather than a guarantee; shortfall is logged, and a fixed Chrome-on-Linux fallback keeps capture available when no pool can be built. The configured dual track tries Selenium and Playwright in order within one shared deadline; terminal policy blocks stop immediately, while eligible browser or challenge outcomes may fall back to the second engine. The winning engine and attempt trail are returned as capture-service provenance. This keeps the authorized lab request profile consistent; neither user-agent normalization nor engine fallback solves or bypasses a challenge, and challenge HTML is still classified and discarded.

Before navigation, the network policy resolves the requested host and rejects non-HTTP(S), credential-bearing, unresolved, private, loopback, link-local, and mixed public/private destinations. Chrome DevTools pauses every observed HTTP(S) request for the same validation, and the final URL is checked again. A hard parent-process deadline terminates the capture process group, including browser descendants.

The policy distinguishes two failure modes that carry different risk. A destination resolving to a private, loopback, link-local, or mixed answer is an SSRF signal and blocks at every enforcement point. A destination with no DNS answer at all raises `UnresolvableDestination`, a subclass of `UnsafeDestination`: the navigation target still refuses it (the capture cannot proceed), but a *subresource* in that state fails alone rather than condemning the capture. A name that resolves to nothing cannot reach a private network, and third-party pages routinely load dead trackers and DNS-filtered beacons. The refused request still fetches nothing — Chrome receives `NAME_NOT_RESOLVED` — and the URL is recorded in `CaptureObservation.unresolved_resources` (deduplicated, capped at 20). That tuple is persisted on `capture_jobs` and exposed by both `GET /api/captures/{capture_id}` and MCP `get_capture`. Blocked captures name the refused destination and the rule it violated so operators can identify which request tripped the guard. See [Network policy](./network-policy.md).

## Persistence and upgrades

The release-owned migration control plane installs and upgrades the durable
workflow without deleting existing rows. Core workflow tables include:

- `capture_jobs`: current state plus sanitized capture evidence, the optional scrap ID, and `screenshot_key` — the object-storage key of a failed capture's screenshot. Only the key is stored: this row is read on every status poll, so the PNG lives in the bucket rather than in the row.
- `capture_transitions`: append-only state history.
- `outbox_events`: pending and delivered broker events with attempt metadata.
- `extractors`: compile-validated scoped HXL definitions with enabled state.
- `extraction_results`: idempotent structured outputs and diagnostics per capture/extractor pair.
- `refetch_schedules`: URL, five-field cron cadence, enabled state, and the next due instant.
- `schedule_runs`: append-only capture history for each recurring schedule.
- `interaction_sessions`: non-secret lifecycle metadata linking one bounded manual attempt to a capture; viewer URLs and access tokens are intentionally absent.

Retrieval is layered on that markdown. `embed_worker` sweeps captures that have
markdown but no passages, splits each document on heading boundaries, embeds the
passages through a local Ollama, and stores them in `capture_chunks` as
pgvector `vector(768)` rows keyed by `scrap_id` with `ON DELETE CASCADE` — so a
deleted capture drops its vectors in the same transaction and retrieval cannot
cite a page that no longer exists. The sweep is a query over the data rather
than a queue topic, so it converges from whatever state the database is in,
including after a crash mid-backfill; see [Retrieval index](rag.md).

The extraction worker stores two renderings of every accepted page. `text_content`
is the flat, newline-joined visible text used for substring search. `markdown_content`
keeps the document's structure — headings, lists, links, code fences — with page
furniture dropped, which is what a chunker, an embedding model or an LLM should be
given. Markdown is an enrichment, not the contract: a conversion failure leaves the
column `NULL` and the capture still reaches `ready` with its text. `NULL` is therefore
"never converted" and drives a resumable backfill; see
[Markdown extraction](markdown.md).

The one-shot `migrate` service runs every ordered component migration under
PostgreSQL advisory locks before any API or worker starts. It connects as the
schema owner, provisions a separate data-only runtime role, and then exits.
Runtime constructors and `ensure_*_schema` helpers only verify exact migration
history and required tables; they never execute DDL. The core migration
backfills one job and initial transition for each legacy scrap. Rows with
extracted text become `ready`; other legacy scraps become `captured`. The
operation is idempotent because each scrap can reference at most one capture
job and backfill queries exclude already represented rows.

## API and client surfaces

REST/OpenAPI and MCP are the two programmatic submission surfaces, and both call the database's atomic `enqueue_capture` boundary. A capture initiated over either transport therefore leaves identical queued state, capture-dispatch event, and transition history. `POST /api/scrape` returns `202 Accepted` with the `capture_id` and queued metadata; MCP `scrape_url` returns the same identifier with `status: accepted`. Clients poll `GET /api/captures/{capture_id}` or MCP `get_capture` for current state and durable evidence, including `unresolved_resources` and, for a failed capture, a time-limited `screenshot_url`. Evidence bytes are held in S3-compatible object storage and never travel inside a capture row or a response body; see [Capture evidence](./capture-evidence.md). Operator-authenticated REST endpoints start an interaction for a capture, read non-secret session metadata, resolve after human action, and cancel; the corresponding four MCP tools invoke the same use cases. `/api/extractors` exposes definition CRUD, `/api/extractors/{id}/test` performs a non-persisting dry run, and `/api/extractions` reads stored structured results. `/api/schedules` exposes recurring capture CRUD and append-only run history. The reviewed machine-readable contract is committed at `docs/api/openapi.json` and guarded by `make docs-check`.

The Flask admin reads the same repositories for state history, durable requeue, extractor management, enable/disable, deletion, and dry-run coverage previews. A scrap detail page also lists enabled extractors that currently match its URL, distinguishes stored from pending results, and exposes stored JSON for copy/download; producing a pending result still uses durable requeue. The admin does not define a separate data contract.

The MCP server (`src/mcp_server/`) serves AI agents over stdio with thirty-six tools covering capture, human interaction, search, sliced text reads, extractor CRUD and portability, schedule CRUD/run history, crawl start/read/cancel, collections, and semantic retrieval. Four interaction tools expose the same start/status/resolve/cancel lifecycle as REST; the start result labels the return-once URL with `viewer_url_sensitive: true`. It never returns raw HTML (rendered pages routinely exceed a model's context window, so agents poll for a `content_id` and then request text), and every web-derived payload carries an untrusted-content provenance envelope because scraped pages are an indirect prompt-injection vector. Extractor mutation is intentionally explicit and shares REST's compile-validating service; MCP access is therefore a trusted-operator capability. See [MCP server](./mcp.md).

The CLI remains read-only over stored content. No language SDK is shipped. A future client must consume the saved OpenAPI document and preserve the state and error enums rather than inventing a parallel contract.
<!-- ANCHOR:runtime-observability -->
## Runtime observability and dependency readiness

Every durable capture carries its numeric `capture_id` through API acceptance, outbox publication, broker delivery, the capture-service request, scheduled refetch, and extraction delivery. A logging filter stamps the context-held identifier onto every record and the JSON formatter emits it as a top-level field. Logs outside a capture workflow use `null`; secrets and captured bodies are not added to log context.

`GET /health` performs bounded database and RabbitMQ probes plus a capture-service health request when that isolated service is configured. It reports only `ready` or `unavailable` per dependency, returns `503` when any required dependency is unavailable, and never launches a browser as part of readiness. `GET /metrics` exposes dependency-free Prometheus text aggregates for `capture_render_seconds`, `crawl_delay_wait_seconds`, and `concurrency_slot_wait_seconds` at the blocking boundaries they measure. Aggregates stay process-local when `METRICS_DSN` is unset; setting it to a PostgreSQL DSN lets capture and scheduler worker observations reach the web endpoint.

RabbitMQ remains the delivery mechanism and the database outbox remains the sole atomic write-side boundary. The accepted durability/back-pressure rationale and rejected `LISTEN/NOTIFY` replacement are recorded in [ADR 0001](adr/0001-retain-rabbitmq-transactional-outbox.md).

## Validation boundaries

The normal suite covers capture and interaction transition legality, PostgreSQL repository contracts, fresh/upgrade migration paths, atomic capture claims and resolution rollback, runtime-role DDL denial, session expiry/cancellation, timer-driven viewer-token revocation, public/internal authentication, REST/MCP/admin interaction paths, atomic cross-process crawl turns and leases, both outbox event types, capture-worker retry/idempotency, scheduler cadence/run history, legacy message compatibility, extractor behavior, user-agent fallback, both browser engines, OpenAPI shapes, and deployment contracts. `make test-final-image` separately builds the capture image and runs real Chromium through Selenium and Playwright against deterministic fixtures for JavaScript-rendered success, challenge classification, engine fallback, redirect-to-private blocking, and the hard process deadline under the exact container hardening profile.
