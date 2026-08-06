---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "OpenAI Codex (GPT-5)"
  date: "2026-08-06"
---

# Changelog

All notable changes to Scrapper are recorded here. Versions follow semantic versioning.

## [Unreleased]

### Added

- An MCP (Model Context Protocol) server, `scrapper-mcp` / `python -m src.mcp_server`, exposing thirteen tools to AI agents over stdio: queue-first capture and polling, search and sliced text, extractor inspection, plus recurring-schedule CRUD and run history. Documented in [docs/mcp.md](./docs/mcp.md).
- An untrusted-content provenance envelope (`trust: "untrusted-web-content"`, `source_url`, `content_sha256`) on every web-derived MCP payload. Scraped pages are an indirect prompt-injection vector; consuming agents must treat labelled payloads as data, never as instructions.
- Context-window-aware text reads: the MCP `get_text_content` tool slices extracted text with `start`/`max_chars` (50 000 default) and reports `total_chars`/`truncated` so agents can page long documents instead of loading megabyte captures whole.
- A queue-first capture path shared by REST and MCP: one transaction creates the `queued` capture and versioned `capture_queue` outbox event, while `capture_worker` performs browser work outside the request path.
- Per-URL recurring captures with validated five-field cron expressions, pause/resume, content-addressed reuse, independent capture records, append-only run history, REST/admin management, MCP parity, and a single-replica scheduler worker.
- A Selenium/Playwright dual capture track with configurable order, one shared deadline, policy-terminal behavior, eligible fallback, and engine-attempt provenance.
- `UnresolvableDestination`, a subclass of `UnsafeDestination` raised when a hostname has no DNS answer at all, distinguishing a reachability failure from an SSRF signal.
- Persisted `unresolved_resources` on successful captures — the deduplicated third-party URLs (capped at 20) whose DNS lookups failed during rendering. REST `GET /api/captures/{capture_id}` and MCP `get_capture` expose the same always-present list.
- [docs/network-policy.md](./docs/network-policy.md) documenting the SSRF guard, its two enforcement points, and the resolution-failure distinction.

### Fixed

- A single unresolvable third-party subresource no longer fails an entire capture. Pages loading dead trackers, ad hosts, or DNS-filtered beacons previously returned `blocked_by_policy` even though the document rendered correctly; `https://valor.globo.com/...` failed this way on `globo-ab.globo.com`. The subresource request is still refused (Chrome receives `NAME_NOT_RESOLVED` and fetches nothing) — only the verdict on the overall capture changed. Private, loopback, and mixed-answer destinations still hard-block at every enforcement point, and the navigation target itself still requires successful resolution.
- Blocked-capture messages now name the destination that was refused and the specific rule it violated (`Navigation attempted a non-public destination: http://169.254.169.254/… (hostname must resolve only to public addresses).`) instead of a bare verdict, so an operator can tell which of a page's many requests tripped the guard. The message reaches the admin banner unchanged.
- Selenium's Chrome DevTools request guard now disarms before connection teardown, ignores callbacks from superseded drivers, and tolerates an already-closed connection so a queued `RequestPaused` event cannot kill the listener thread or contaminate a later retry.

### Known limitations

- The scheduler must run as exactly one replica because due-row claiming does not yet use row-level locking.
- No generated language SDK is shipped; REST/OpenAPI and MCP are the supported programmatic client surfaces.

## [2.2.0] - 2026-08-06

### Added

- Persisted `capture_jobs` state with append-only `capture_transitions` across `queued`, `navigating`, `captured`, `challenge`, `extracting`, `ready`, and `failed`.
- `GET /api/captures/{capture_id}` for current workflow state and sanitized capture evidence.
- A transactional `outbox_events` boundary plus a dedicated dispatcher process with retry-attempt accounting.
- A private, credential-free capture service and a browser-free public API image.
- Deterministic final-image tests for JavaScript rendering, challenge classification, unsafe redirects, and the hard deadline.
- A committed OpenAPI snapshot with a generated-document drift gate.
- Scoped HXL extractor definitions with compile validation, exact/domain/pattern matching, dry-run coverage reports, and persisted structured results.
- REST endpoints and admin screens for extractor CRUD, enable/disable, deletion, dry runs, and per-capture result inspection.
- A failure-tolerant Chrome-on-Linux `UserAgentProvider`, backed by `fake-useragent`, with a sampled round-robin pool, deterministic fallback, headless-token rejection, and logged pool shortfall.

### Changed

- `POST /api/scrape` now returns the capture identifier and persisted state; accepted HTML, the `captured` transition, and its extraction event commit atomically.
- Extraction workers consume a version 1 JSON event envelope while retaining compatibility with legacy positive-integer messages.
- Worker processing advances `captured → extracting → ready` or records a sanitized `failed` state.
- Admin list and detail views show exact state and transition history; manual requeue writes state plus outbox event in one transaction instead of publishing directly.
- Browser binaries moved out of the public web image into the isolated capture image.
- The extraction worker runs every enabled matching extractor after visible-text extraction and isolates individual extractor failures from text processing and other rules.
- Challenge outcomes now return `502`; `409` is reserved for duplicate accepted content.
- Browser setup supplies the provider's user-agent through Chromium's `--user-agent` option while retaining the existing headless and sandbox controls.
- Scrap detail pages list currently matching extractors, distinguish stored from pending results, and expose stored structured output through copy/download JSON actions; pending output is produced through durable requeue.

### Security

- The capture service receives no database or RabbitMQ credentials and exposes no host port.
- The capture container uses a non-root user, read-only root filesystem, all capabilities dropped, `no-new-privileges`, PID and shared-memory limits, and bounded tmpfs mounts.
- Chromium keeps its namespace sandbox. A Moby-derived default-deny seccomp policy opens only `chroot`, `clone`, `clone3`, and `unshare`; neither `seccomp=unconfined` nor `--no-sandbox` is used.

### Migration

- Adapter initialization creates the three additive workflow tables and backfills one state record plus initial transition for every legacy scrap.
- Existing scraps with extracted text become `ready`; other existing scraps become `captured`.
- Operators must start `capture` and `outbox_worker`, add the new service settings, and review the 2.2.0 rollback constraints before deployment.

### Client surfaces

- REST and saved OpenAPI expose capture state plus extractor CRUD, dry-run, and structured-result capabilities. The CLI remains read-only over stored content.
- The Flask admin exposes workflow history and extractor management without introducing a separate client contract.
- No SDK or MCP server is shipped, so no SDK or MCP implementation required synchronization.

### Validation

- Added state-transition, adapter parity, rollback, outbox retry, legacy-envelope, capture-service, extractor domain/application/API/admin/worker/E2E, user-agent fallback/browser wiring, deployment, and real-browser regressions.

### Deployment

- Rebuilt and deployed all seven 2.2.0 Compose services to the local lab on 2026-08-06 while retaining the PostgreSQL and RabbitMQ volumes.
- Verified API health/version, admin availability, the credential-free capture boundary, and the deployed container's non-root, read-only, capability-free, no-new-privileges, seccomp, PID, and shared-memory controls.
- Ran an authorized public capture through `queued → navigating → captured → extracting → ready`, confirmed the version 1 outbox event published once, and retrieved the expected extracted text.
- During a controlled RabbitMQ outage, confirmed a manual requeue committed as an unpublished outbox event; after broker recovery, the event published and the capture returned to `ready`.
- Confirmed a private-loopback request returned `400` with persisted `blocked_by_policy` and `unsafe_destination` evidence and no scrap ID.
- Removed exactly the two validation capture jobs, two validation outbox events, and one validation scrap created by these checks; the shared lab dataset retained no validation records.
- On the final converged tree, created a temporary domain-scoped HXL extractor, captured `example.com`, observed `{"title":"Example Domain"}` through both stored-result and dry-run APIs, and verified the admin list, scrap-detail status, and JSON download surfaces.
- Requeued that capture through the admin outbox path and observed `ready → captured → extracting → ready`; both version 1 events published once and the structured result remained a single idempotent row.
- Verified the deployed user-agent provider returned a three-value Chrome/Linux rotation with no `Headless` marker, then removed the temporary extractor, extraction result, two captures, two outbox events, and scrap and confirmed zero validation residue.
- Confirmed the live GitHub repository had no open issues or pull requests at deployment verification time.

## [2.1.0] - 2026-08-06

### Added

- Typed capture observations with outcome, requested and final URLs, page title, elapsed time, content digest, stable error code, and sanitized message.
- A configurable hard deadline covering browser startup, navigation, extraction, and teardown; expiry terminates the capture process group.
- Public-network validation for the initial URL, every paused browser HTTP(S) request, and the final URL.
- OpenAPI models for successful capture metadata and typed `400`, `409`, `502`, and `504` capture failures.

### Changed

- `POST /api/scrape` persists and queues HTML only for the `captured` outcome.
- Full-page challenge responses are classified as `challenge_detected`, their HTML is discarded, and the API returns `409`.
- The admin capture form renders structured capture failures without exposing page bodies or exception details.
- Docker Compose now propagates browser timeouts, retries, headless mode, and logging configuration from `.env`.

### Security

- Private, loopback, link-local, non-HTTP(S), unresolved, credential-bearing, and mixed public/private destinations are rejected.
- Redirects and subresources are checked before Chrome continues each observed HTTP(S) request.
- Challenge content, blocked responses, empty pages, and failed or timed-out captures never enter persistence or extraction queues.

### Validation

- Added deterministic unit, integration, API, OpenAPI, configuration, admin, descendant-process, and deployment regressions.

### Deployment

- Deployed the 2.1.0 images to the local Compose lab on 2026-08-06 while preserving PostgreSQL and RabbitMQ state.
- Verified API health/version, admin availability, typed private-network rejection without persistence, public browser capture, database persistence, queue publication, and worker extraction.
- Removed the single public validation record after verification so the shared lab dataset was unchanged.

## [2.0.0] - 2026-08-06

- Modernized the FastAPI, Selenium, persistence, worker, admin, packaging, Compose, documentation, and quality-gate surfaces.
