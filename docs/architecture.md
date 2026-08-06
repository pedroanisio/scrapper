---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "OpenAI Codex (GPT-5)"
  date: "2026-08-06"
last_verified: "2026-08-06"
release: "2.2.0"
---

# Scrapper architecture

## Purpose and lab boundary

Scrapper is a lab system for assessing authorized alternatives for rendered-page acquisition and validating network-policy, anti-bot classification, deadline, persistence, and delivery behavior. It detects and reports challenge pages; it does not solve or bypass CAPTCHAs. Experiments must target systems the operator owns or is explicitly authorized to test.

## Runtime topology

```text
client (HTTP)        AI agent (MCP, stdio)
  │                    │
  └────────┬───────────┘
           ▼
   shared capture use case
           │
           ▼
web API ──────► credential-free capture service ──────► public web destination
  │                         Chromium
  │ one DB transaction
  ▼
PostgreSQL: capture job + transition + HTML + outbox event
  │
  ▼
outbox worker ──────► RabbitMQ ──────► extraction worker
  │                                      │
  └── delivery attempt state             └── text + HXL results + terminal state
```

The public `web` image contains no Chromium. The private capture service contains Chromium but receives no PostgreSQL or RabbitMQ credentials and exposes no host port. The database is the source of truth for workflow state and pending work; RabbitMQ is a delivery mechanism, not the transaction boundary.

## Capture and extraction state machine

The persisted success path is `queued → navigating → captured → extracting → ready`.

| Current state | Allowed next state | Meaning |
| --- | --- | --- |
| `queued` | `navigating` | A durable capture identifier exists. |
| `navigating` | `captured`, `challenge`, `failed` | Browser execution is bounded and in progress. |
| `captured` | `extracting` | Accepted HTML and its extraction outbox event committed together. |
| `extracting` | `ready`, `failed` | A worker owns the current extraction delivery. |
| `ready` | `captured` | Text is available; an operator may durably requeue it. |
| `failed` | `captured` | The sanitized error is retained; an operator may durably requeue it. |
| `challenge` | none | Challenge HTML was rejected and no scrap exists to extract. |

Every transition is appended to `capture_transitions`. Invalid skipped, reversed, or unsupported edges fail before persistence. `GET /api/captures/{capture_id}` and the admin interface read the same current record; the admin also renders its transition history.

## Transaction and delivery boundaries

An accepted browser observation is committed by one adapter transaction:

1. Insert accepted HTML into `scraps` unless the URL-content digest already exists.
2. Advance the matching `capture_jobs` row from `navigating` to `captured`.
3. Append the state change to `capture_transitions`.
4. Insert a versioned `scrape_queue` event into `outbox_events`.

If any write fails, all four effects roll back. The API never deletes an accepted capture merely because RabbitMQ is unavailable.

The outbox worker reads unpublished events in ID order. It marks an event published only after broker acceptance; a failed publish increments `attempts`, stores only the exception class in `last_error`, and leaves the event pending. Delivery is therefore at least once. Extraction writes are idempotent upserts, and the worker accepts both the version 1 JSON envelope and legacy positive-integer messages during migration.

Manual admin requeue uses a second atomic state-plus-outbox transaction. The HTTP request does not contact RabbitMQ directly.

After visible-text extraction succeeds, the worker loads every enabled HXL extractor whose exact-URL, domain, or regex scope matches the captured URL. Each result is upserted by capture/extractor pair with its rule hash and diagnostics. One rule failure is logged and skipped without blocking visible text, message acknowledgement, or other matching rules. The REST and admin dry-run operations execute the same domain model without persisting a result.

## Browser isolation and network policy

The capture container runs as UID/GID `10001`, with a read-only root filesystem, all Linux capabilities dropped, `no-new-privileges`, a 256-process limit, 2 GB `/dev/shm`, and size-bounded tmpfs mounts for runtime profile data. It has no database or broker environment variables and no published host port.

Chromium keeps its own Linux namespace sandbox enabled. The repository profile is derived from the [Moby `seccomp/v0.2.1` default profile](https://github.com/moby/profiles/blob/seccomp/v0.2.1/seccomp/default.json), retains `SCMP_ACT_ERRNO` as the default action, and adds only `chroot`, `clone`, `clone3`, and `unshare`. Those syscalls are required by Chromium's documented [user, PID, and network namespace launcher](https://chromium.googlesource.com/chromium/src/+/refs/tags/151.0.7922.71/sandbox/linux/services/namespace_sandbox.cc). The deployment does not use `seccomp=unconfined` or `--no-sandbox`.

Browser startup rotates through a pool of distinct desktop Chrome-on-Linux user-agents sampled once from `fake-useragent`. Generated values containing a headless token are rejected. Pool size is a ceiling rather than a guarantee; shortfall is logged, and a fixed Chrome-on-Linux fallback keeps capture available when no pool can be built. This keeps the authorized lab request profile consistent; it does not solve or bypass a challenge, and challenge HTML is still classified and discarded.

Before navigation, the network policy resolves the requested host and rejects non-HTTP(S), credential-bearing, unresolved, private, loopback, link-local, and mixed public/private destinations. Chrome DevTools pauses every observed HTTP(S) request for the same validation, and the final URL is checked again. A hard parent-process deadline terminates the capture process group, including browser descendants.

The policy distinguishes two failure modes that carry different risk. A destination resolving to a private, loopback, link-local, or mixed answer is an SSRF signal and blocks at every enforcement point. A destination with no DNS answer at all raises `UnresolvableDestination`, a subclass of `UnsafeDestination`: the navigation target still refuses it (the capture cannot proceed), but a *subresource* in that state fails alone rather than condemning the capture. A name that resolves to nothing cannot reach a private network, and third-party pages routinely load dead trackers and DNS-filtered beacons. The refused request still fetches nothing — Chrome receives `NAME_NOT_RESOLVED` — and the host is recorded in `CaptureObservation.unresolved_resources` (deduplicated, capped at 20) for reporting. Blocked captures name the refused destination and the rule it violated so operators can identify which request tripped the guard. See [Network policy](./network-policy.md).

## Persistence and upgrades

Version 2.2.0 adds five tables without deleting existing rows:

- `capture_jobs`: current state plus sanitized capture evidence and the optional scrap ID.
- `capture_transitions`: append-only state history.
- `outbox_events`: pending and delivered broker events with attempt metadata.
- `extractors`: compile-validated scoped HXL definitions with enabled state.
- `extraction_results`: idempotent structured outputs and diagnostics per capture/extractor pair.

Adapter initialization backfills one job and initial transition for each legacy scrap. Rows with extracted text become `ready`; other legacy scraps become `captured`. The operation is idempotent because each scrap can reference at most one capture job and backfill queries exclude already represented rows.

## API and client surfaces

REST/OpenAPI and MCP are the two programmatic submission surfaces, and they share one implementation: both call `capture_and_store` in `src/application/capture_use_cases.py`, so a capture initiated over either transport leaves identical durable state, outbox events, and transition history. `POST /api/scrape` returns `capture_id`, current `state`, stored content metadata, and sanitized capture evidence. `GET /api/captures/{capture_id}` returns the latest persisted state independently of the initiating request. `/api/extractors` exposes definition CRUD, `/api/extractors/{id}/test` performs a non-persisting dry run, and `/api/extractions` reads stored structured results. The reviewed machine-readable contract is committed at `docs/api/openapi.json` and guarded by `make docs-check`.

The Flask admin reads the same repositories for state history, durable requeue, extractor management, enable/disable, deletion, and dry-run coverage previews. A scrap detail page also lists enabled extractors that currently match its URL, distinguishes stored from pending results, and exposes stored JSON for copy/download; producing a pending result still uses durable requeue. The admin does not define a separate data contract.

The MCP server (`src/mcp_server/`) serves AI agents over stdio with seven tools covering capture, search, sliced text reads, and extractor inspection. Three contracts distinguish it from REST: it never returns raw HTML (rendered pages routinely exceed a model's context window, so agents receive metadata plus a `content_id`); every web-derived payload carries an untrusted-content provenance envelope, because scraped pages are an indirect prompt-injection vector; and extractor mutation is deliberately absent, since changing extraction rules is an operator action rather than an agent one. See [MCP server](./mcp.md).

The CLI remains read-only over stored content. No language SDK is shipped. A future client must consume the saved OpenAPI document and preserve the state and error enums rather than inventing a parallel contract.

## Validation boundaries

The normal suite covers transition legality, adapter parity, rollback, outbox retry, legacy message compatibility, extractor domain/application/API/admin/worker/E2E behavior, user-agent fallback and browser wiring, API/OpenAPI shapes, and configuration/deployment contracts. `make test-final-image` separately builds the capture image and runs real Chromium against deterministic fixtures for JavaScript-rendered success, static challenge classification, redirect-to-private blocking, and the hard process deadline under the exact container hardening profile.
