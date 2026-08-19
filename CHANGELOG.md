---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "OpenAI Codex (GPT-5)"
  date: "2026-08-19"
---

# Changelog

All notable changes to Scrapper are recorded here. Versions follow semantic versioning.

## [Unreleased]

## [2.3.0] - 2026-08-19

### Runtime integrity

- Capture delivery ownership is atomic. A worker now changes `queued` to
  `navigating` and appends that transition in one conditional PostgreSQL
  transaction; concurrent or redelivered consumers have exactly one winner and
  losers never launch a browser.
- Schema ownership moved into one ordered, advisory-locked migration control
  plane covering core, scheduler, crawl, sitemap, collections, ingestion,
  retrieval, and operational state. Compose runs it to completion before any
  database consumer starts. Runtime services use a separately provisioned
  data-only role and fail closed on missing or divergent migration history;
  they cannot execute DDL.
- PostgreSQL is the only persistence backend. The false dual-adapter parity
  tests and remaining SQLite runtime/configuration surfaces were removed.
- Every production Python module is below the 500-line repository limit after
  cohesion-driven splits of the PostgreSQL adapter, admin route registry, MCP
  tool registry, HXL compiler/runtime, and capture service models.
- Added [PURPOSE.md](./PURPOSE.md), the
  [2.3.0 migration guide](./docs/migrations/2.3.0-runtime-integrity.md), and
  [release notes](./docs/releases/2.3.0.md).

### Added

- **The HXL `raw` operator: source code extracted exactly as authored.** `text` renders a node as prose — `get_text(" ", strip=True)` — and both halves of that are destructive for code. Syntax highlighters emit one element per token, so the separator invents a space inside every identifier (`import { x } from " pkg " ;`) and the strip discards indentation. No chain of existing operators recovered the original: `join(" ")` adds the spurious spaces, `join("")` deletes the significant whitespace that lives in its own token spans (`import{x}from"pkg"`), and `html` leaks the highlighter's markup. `raw` concatenates descendant text with no separator and no strip; `text` is unchanged. Measured on a 110-page eve.dev capture set whose code blocks are Shiki-rendered — one element per token, and each line its own element with no newline text node, so the line break exists only as CSS layout: `select("code > span") | raw | all | join("\n")` reproduced all 272 code blocks byte-for-byte against the source, where the prose renderer had left 77 of 110 pages carrying a filename comment glued to the following import, silently commenting it out. Documented in [Custom Extractors](./docs/extractors.md); the `hxl://grammar` MCP resource renders it from `OP_ARITY`, so agents see it without a transcription step.

- **Structured markdown beside the flat extracted text.** Every extracted capture now also stores `markdown_content`: headings, lists, links, code fences and tables preserved, page furniture (`nav`/`header`/`footer`/`aside`) dropped when a main region exists. `extract_text` flattens a document to newline-joined strings, so a heading, a list item and a table cell arrive indistinguishable — adequate for substring search, useless for chunking, since a chunker cannot tell where a section ends and chunks straddle unrelated topics. On a real 8.9 MB captured page the markdown is *smaller* than the flat text (10,972 vs 15,187 chars, 0.13 s) because the navigation is gone. Read it with `GET /api/text-content?format=markdown`, the MCP `get_text_content` tool's `format` argument, or the admin's Markdown download; see [Markdown extraction](./docs/markdown.md). Prerequisite for chunk quality in the retrieval work that follows.
- Migration 5 adds the nullable `extracted_texts.markdown_content`. Nullable is load-bearing: `NULL` means "never converted" and is what the resumable `backfill_markdown()` selects, while `''` means "converted, and the document had no prose". Existing captures keep their text and are backfilled as a separate operator action rather than inside a migration that would hold the database across thousands of pages.

### Added

- **A retrieval index over captured pages (RAG Phase 2 of 4).** Markdown is chunked on heading boundaries, embedded locally through Ollama, and stored as pgvector `vector(768)` rows in `capture_chunks`, keyed by `scrap_id` with `ON DELETE CASCADE`. That cascade is the whole argument for pgvector over a dedicated vector store: a deleted capture drops its passages in the same transaction, so retrieval can never cite a page that no longer exists — this codebase already carries two orphan classes it has not closed, and a second datastore would have added a third. The `db` image becomes `pgvector/pgvector:pg16` (stock PostgreSQL 16 plus the extension, so major version and data directory are unchanged); `tests/conftest.py` pins the same image, preserving the invariant that the suite runs against the server production runs. New `embed_worker` service and a local `ollama` service. See [Retrieval index](./docs/rag.md).
- Chunking is heading-aware because chunk quality dominates retrieval quality: a fenced code block is never split, every chunk carries its heading trail into the embedded text, and overlap continues a section but never crosses a heading. That last rule was found empirically, not by inspection — with overlap crossing headings, a `## Screenshots` passage began with the whole `## PostgreSQL` paragraph and the query *"how do I rotate my API credentials?"* returned **Storage** above **Authentication**. After the fix all three probe queries retrieve their correct section (0.505 / 0.762 / 0.590 against real `nomic-embed-text` embeddings).
- The embedding client treats the model server as untrusted input, exactly as the capture pipeline treats a scraped page. A batch returning fewer vectors than inputs is refused rather than accepted: taking it would attach every later embedding to the wrong passage, and nothing downstream could detect the misalignment. A refused batch is recoverable; a silently misaligned index is not. `768` is verified against the running model, not read from documentation, and is baked into the column type — changing `EMBEDDING_MODEL` to a different width needs a migration plus a full re-embed.

### Added

- **`POST /api/ingest/firecrawl`, accepting pages rendered by an external crawler.** A native capture asserts that this service rendered the page in its own credential-free browser, enforced public-only network policy on every request, and classified the result against anti-bot challenges; a Firecrawl-sourced page asserts none of that, so it is recorded through the same durable boundary but with its provenance in a new `capture_provenance` table rather than a column on `capture_jobs` — no row means natively captured and validated, so every existing query keeps its meaning unmodified. The table is installed by the ordered `ingest` migration component before runtime. Two new settings, `FIRECRAWL_INGEST_SECRET` and `FIRECRAWL_INGEST_MAX_BYTES`; an empty secret disables the endpoint (`404`), which is the default. See [Firecrawl ingestion](./docs/firecrawl-ingest.md) and the [2.3.0 migration guide](./docs/migrations/2.3.0-runtime-integrity.md).

### Added

- **Semantic search over the capture index, on REST, MCP and the admin (RAG Phase 3 of 4).** `GET /api/search/semantic`, the `search_semantic` MCP tool, and `/search` in the admin all call one use case, because an agent that gets different results from a tool than an operator sees on a page cannot be debugged. Every hit names its `content_id`, `url` and `heading_trail`, so a passage can be quoted with attribution — which is what Phase 4 composes answers from. Retrieved text carries the same `untrusted-web-content` marker the MCP tools already attach: structure does not make third-party page content trustworthy.
- **Unavailability is reported, never faked.** An index that was never built, or an unreachable embedding backend, answers `503` on REST and raises on MCP rather than returning an empty list. `200 []` would read as "the corpus has nothing to say" and send an operator hunting for missing content instead of a stopped container. The new `get_index_status` MCP tool exists so an agent can tell those apart before trusting an empty result; `enabled` and `embedder_available` are separate fields because they fail independently, and one boolean would hide which half to fix.

### Removed

- **BREAKING — SQLite is no longer a supported backend.** `src/db/sqlite_db.py` (1031 LOC), the `SqliteCrawlRepository`, `SqliteScheduleRepository`, and `SqliteExtractor*Repository` classes, the SQLite migration ladder, and the `DATABASE_TYPE` / `SQLITE_PATH` settings are deleted. PostgreSQL is the only persistence adapter. The pluggable-persistence abstraction was unearned: the same tables were declared twice as hand-written DDL string literals invisible to `mypy`, so a column added to one adapter and forgotten in the other shipped green and failed only in production. Removing the second adapter removes the drift vector rather than guarding it. Migration: set the `POSTGRES_*` variables; there is no SQLite upgrade path.
- `CRAWL_LEDGER_PATH` and `METRICS_PATH`, along with the `crawl_policy_data` Docker volume they were mounted on. That shared volume bound `web`, `capture_worker`, `scheduler_worker`, and `scraper_worker` to a single host.

### Changed

- **Crawl pacing state moved from a SQLite file to PostgreSQL.** `SqliteCrawlLedger` is now `PostgresCrawlLedger`. The two read-modify-write critical sections — `reserve_fetch` and `try_acquire_slot` — were serialized by SQLite's database-wide `BEGIN IMMEDIATE`; they now take a per-domain `pg_advisory_xact_lock`, so pacing one domain no longer blocks captures of every other. Workers can now run on separate hosts.
- `MetricsRegistry` reads `METRICS_DSN` (a PostgreSQL DSN) instead of `METRICS_PATH`. Unset still means process-local in-memory aggregates.

### Fixed

- **Closed all four MODERATE drift-risk findings, completing the audit.** (5) `CaptureState` and `InteractionState` were persisted into plain `TEXT` columns with no enum type and no `CHECK`, so the only thing between a typo and a permanently unreadable row was `validate_transition` — which guards the paths that call it and nothing else. A direct SQL write, a maintenance script, an import, or a new adapter method could store `'redy'` forever, and every later read would raise `ValueError` parsing it back. `PostgresDB._enforce_state_constraints` now adds a `CHECK` per state column, covering `capture_jobs.state`, `capture_transitions.from_state`/`to_state` and `interaction_sessions.state`. The allowed set is generated from the Python enum and re-applied idempotently on every boot, so adding a member widens the constraint automatically — a transcribed list would reject a state the domain had just legalised. A `CHECK` was chosen over a native `CREATE TYPE` enum because adding a member to a Postgres enum is a migration that cannot run in every transaction context, and enforced at bootstrap rather than as a ladder entry because a versioned migration would freeze the member list at the version that introduced it. `from_state` keeps a NULL branch: a capture's opening transition has no origin state, and a constraint without it would reject the most common write in the system. (6) Service ports were asserted as hardcoded literals (`"CAPTURE_SERVICE_URL: http://capture:5010"`). That catches a change, but only by failing in the test file too, so the fix is to edit the literal — and the listening port and the dialled port can still be edited apart. Each internal port is written in three independent places: the process's `--port` argument, the service's `expose` block, and the `*_SERVICE_URL` its consumers dial. The tests now derive all of them and compare, so agreement is asserted rather than a particular number; three mutations (listen-only, dial-only, entrypoint-only) each fail with the mismatch named. (7) `scraps` positional decoding was structurally closed by the named-projection work above; the residue — nothing tied `_SCRAP_COLUMNS`' length to the `ScrapRow` tuple it feeds — is now pinned, since psycopg returns plain tuples and `mypy` cannot see the arity. (8) `from_record` copies a domain record into a response model by hand, and an omitted field is silent in every direction that normally catches things: `mypy` sees a valid call because the field keeps its default, and `openapi.json` regenerates from the *model*, so the docs gate agrees with the omission. Every record field must now be exposed, declared a documented rename, or declared withheld with a stated reason — and the renames and withholdings are themselves checked against reality, so a misspelled target cannot silently re-exempt the field it claims to cover. Adding `content_language` to `CaptureRecord` without a mapping now fails naming the field. 33 new tests; all 14 inventoried couplings are now LOW or closed. Found by a drift-risk audit, not in production.
- **Final state-constraint control plane.** The intermediate boot-time enforcement
  described in the audit history above was replaced before release. Core
  migration 6 installs the enum-derived `CHECK` constraints once; runtime
  services verify migration identity and execute no DDL.
- **Closed all four HIGH drift-risk findings, each of which was a guard that protected one instance instead of its whole class.** The pattern was identical in every case: a real bug was found, a correct test was written for the exact table, column or surface where it appeared, and the test was pinned by a hardcoded name — so the next table, column or template inherited an exemption by default. (1) The schema backfill invariant (`tests/db/test_schema_upgrade_parity.py`) enforced "a post-baseline column must ship an `ADD COLUMN IF NOT EXISTS`" for `capture_jobs` alone, leaving 16 tables unguarded; `CREATE TABLE IF NOT EXISTS` is a no-op on an existing table, so a column added only to bootstrap DDL reaches fresh databases and never reaches deployed ones, and nothing fails until a production `INSERT` raises `UndefinedColumn`. The test now scans every `CREATE TABLE` across `src/db/`, is parametrised per table, and requires each table to declare the columns that shipped in its first version — a new table cannot exempt itself, because omitting that declaration is itself a failure. (2) Nothing verified that the 46 `url_for()` endpoint names in the admin templates resolve: Jinja looks them up by string at render time, so renaming a view function while missing one reference is a `BuildError` (HTTP 500) invisible to both `mypy` and `ruff`. Both directions are now enumerated, including `redirect(url_for(...))` in the Python handlers, where a stale name breaks the response *after* the write succeeds. (3) `_capture_from_row` decoded `SELECT *` by integer index, making the table's physical column order — bootstrap DDL order followed by migration registration order — a load-bearing contract; interposing a migration ahead of an existing one shifted every later field into the wrong slot, decoding a timestamp as a URL, invisible to type checking because rows are typed `tuple[Any, ...]`. The adapter now names its columns (`_CAPTURE_COLUMNS`, `_SCRAP_COLUMNS`), matching what all five satellite repositories already did, and an AST-based test keeps `src/db/` from regressing to a star projection. (4) Backfill correctness no longer depends on an author remembering to hand-write a per-column test, because (1) enforces the invariant from the source text. Each fix was mutation-verified: the unbackfilled-column mutation that previously left 1539 tests green now fails with the offending table and column named; renaming an endpoint fails with the offending templates listed; interposing a migration ahead of `screenshot_key` leaves every capture-decode test passing, which is the positional coupling demonstrably gone. 26 new tests. Found by a drift-risk audit, not in production.
- **Crawls that ended on a failed capture stayed `running` forever.** Completion was decided only inside `expand_crawl`, which runs solely when a capture finishes text extraction. That made completion structurally unreachable for the crawls most in need of it: a crawl whose last outstanding capture failed never reaches extraction, so nothing ever evaluated its frontier. One production crawl held a green `running` badge for four hours behind a single failed seed, and the only remedy was a manual cancel. `scheduler_worker` now also sweeps running crawls each tick, applying the same "nothing outstanding" test independent of whether an extraction occurred. The terminal state distinguishes a crawl that finished from one that never started: `completed` when at least one page reached `ready`, `failed` when every admitted URL failed — reporting the latter as `completed` would claim success for a crawl that stored no page. Crawls parked on a human challenge, and crawls whose seed enqueue is still in flight, deliberately stay `running`: both are recoverable, and reaping them would discard live work. The sweep is idempotent and per-crawl isolated, so losing a race to an operator's cancel is a no-op and one bad row cannot strand the crawls behind it.

### Added

- **A "fail all pending" action on the maintenance desk.** The desk could count and rescue captures stranded by a dead worker, but had nothing for `AWAITING_HUMAN` — the one non-terminal state that strands by design, since a capture waits there until a person clears the challenge. A crawl that parks dozens of captures cannot settle until each is resolved or abandoned, and resolving them individually is not a workflow when the pages are not worth the effort. The action fails every parked capture in one step, scoped strictly to `AWAITING_HUMAN`: queued and navigating captures may be healthy and mid-flight, so the desk keeps offering per-row recovery there rather than sweeping them into a bulk fail. An open interaction session is closed with its capture in the same transaction — a partial unique index permits one open session per capture, so leaving that row behind would block every future attempt on the page permanently. A session still at `requested` never reached `active` and is closed as `failed`, the honest outcome for a session whose browser never came up. The result is reversible: `FAILED -> CAPTURED` remains legal, so a page abandoned by mistake can be requeued rather than re-crawled, and the confirm dialog says so. Parked captures get a count (from a new `count_captures_in_state`, not the length of a display-limited listing) but no per-row listing, because they are not stranded.

- **`awaiting_human` on every crawl surface.** Captures parked on an anti-bot challenge legitimately keep a crawl in `running`, which made those crawls indistinguishable from healthy ones on the crawl index — the only way to find the parked captures was to open every crawl in turn. The count is now reported by the admin crawl list (an `awaiting human · N` badge linking to the detail page where each capture can be resolved over noVNC), by `CrawlResponse` on both `GET /api/crawls` and `GET /api/crawls/{crawl_id}`, and by `crawl.awaiting_human` on the MCP `get_crawl` tool. A single repository aggregate serves the whole index rather than one query per row. A `running` crawl with a non-zero count is blocked on an operator, not on worker capacity.

- **Concurrent worker startup no longer owns schema.** The crawl-ledger tables
  moved into the advisory-locked `operations` migration component. Workers now
  verify that component and cannot race on `CREATE TABLE IF NOT EXISTS`.
- **The test suite now runs against a real PostgreSQL** via `testcontainers[postgres]`, pinned to `pgvector/pgvector:pg16` to match `docker-compose.yml`. One container starts per session; each test gets its own schema. Previously the suite ran on SQLite while production ran PostgreSQL, leaving the shipped backend's behaviour unverified — `src/db/postgres_db.py` sat at 75% coverage. CI needs no `services:` block; the runner's Docker daemon is sufficient.
- **The extraction queue name was a bare string literal in four places.** `capture_queue` and `sitemap_queue` were already domain constants shared by producer and consumer, but `scrape_queue` was spelled inline in three separate `INSERT INTO outbox_events` statements in `src/db/postgres_db.py` (`complete_capture`, `enqueue_extraction`, `complete_interaction_session`) and again in the consumer's `declare_queue` call in `src/workers/scrape_worker.py`. A queue name is the one string where a typo is both silent and total: the outbox row commits, the dispatcher publishes to a queue nobody declared, and the affected captures never gain searchable text — no exception is raised and no test fails. All four sites now import `SCRAPE_QUEUE_TOPIC` from `src.domain.capture_job`, so that class of typo becomes an `ImportError` at startup. The topic is now also bound as a query parameter rather than interpolated into the SQL text. No wire value changed: the queue is still `scrape_queue`, so no broker, migration, or configuration change is required. Found by a wiring audit, not in production.

### Added

- **Screenshots of successful pages, opt-in via `SCREENSHOT_ON_SUCCESS` (default off).** Evidence was previously failure-only, so a page that captured cleanly had no visual record — `grab_screenshot()` still ran on every capture and the image was discarded on the success branch. Enabling the setting retains it, and the admin **capture record** page (`/scraps/<id>`) renders it under a **Rendered page** heading, above the extractor section. Off by default because a successful capture already stores its HTML: the image is a pure addition paid on every crawled page, unlike failure evidence which replaces a body that was discarded anyway. Failure evidence is never governed by this switch. The variable must be set on the *renderer* (`x-capture-environment` in Compose): `src/capture_app.py` builds its `CaptureConfig` from the capture container's own environment, so setting it on the API or workers alone leaves the switch silently off. Existing captures cannot gain an image retroactively — re-capture the URL.
- **Capture evidence is now retained.** A failed capture's screenshot is persisted to S3-compatible object storage and exposed as a time-limited presigned `screenshot_url` on `GET /captures/{id}`, the MCP `get_capture` tool, and the admin capture status page (rendered inline). Previously `grab_screenshot()` collected a PNG on every challenge and every engine called it, but nothing read the resulting field: the bytes were attached to an in-memory dataclass and garbage-collected. MinIO was already provisioned in `docker-compose.yml` with a bootstrapped `scrapper-evidence` bucket, yet no S3 client was installed or imported, so the bucket could never be written to. This closes that gap end to end. The bytes never enter PostgreSQL — `capture_jobs.screenshot_key` (schema version 4) stores only the object key, because that row is read on every status poll. Keys are `captures/<id>/<uuid>.png`, so a retried challenge adds evidence rather than overwriting it. Storage is optional and strictly best-effort: an unreachable bucket, absent credentials, or a missing `minio` package degrades to "no screenshot", never to a failed capture. The interactive noVNC snapshot path now collects evidence too, where an operator is actively looking at a block. New setting `EVIDENCE_URL_TTL_SECONDS` (default 900). See [docs/capture-evidence.md](./docs/capture-evidence.md).
- Extractor export/import, individually and in bulk: `GET /api/extractors/{id}/export`, `GET /api/extractors/export`, and `POST /api/extractors/import` move HXL rules between instances as a versioned `scrapper.extractors/v1` bundle. An export is itself a valid import payload — one extractor is a bundle of length 1 — and exports are ordered by name so two instances diff cleanly. Name collisions are resolved by `on_conflict` (`skip` default, `replace`, `fail`); `replace` updates in place so the extractor keeps its `id` and its stored results survive. Validation is all-or-nothing: a bundle containing one uncompilable rule returns `422` and persists nothing. `dry_run` previews the per-item actions without writing. Mirrored by three MCP tools (`export_extractor`, `export_extractors`, `import_extractors`) and admin download/upload pages with a conflict selector and dry-run preview. Note the format carries no `enabled` flag, so imports always land enabled. See [docs/extractor-portability.md](./docs/extractor-portability.md).
<!-- ANCHOR:survey-remediation-release -->
- Scheduled conditional HTTP revalidation: persisted `etag` and `last_modified` validators are sent as `If-None-Match` and `If-Modified-Since`; a `304 Not Modified` reuses prior content without parsing a response body, while the no-prior-content edge fails closed. REST, OpenAPI, and MCP expose `http_status`, `etag`, and `last_modified`.
- Versioned, forward-only database upgrades tracked in `schema_version`, including schema-history validation, PostgreSQL migration advisory locks, fresh/upgrade contracts, and migration/rollback guidance. Scheduler workers claim due rows with leased `FOR UPDATE SKIP LOCKED` ownership.
- Runtime observability across asynchronous boundaries: structured JSON logs preserve `capture_id` correlation, `GET /health` performs bounded dependency readiness checks, and `GET /metrics` reports capture rendering, crawl-delay waits, and concurrency-slot waits from shared PostgreSQL aggregates in Compose.
- Admin accessibility and progressive enhancement: all visible form controls have accessible labels, primary workflows are present in navigation, JSON has copy and download fallbacks, and schedule cron input remains usable without JavaScript.
- Oversized route/tool registry functions were decomposed into bounded registration helpers under characterization tests. The RabbitMQ transactional-outbox queue architecture and rejected LISTEN/NOTIFY alternative are recorded in ADR 0001.
- robots.txt compliance for crawling: with `respect_robots` (default from `CRAWL_RESPECT_ROBOTS`), the extraction worker checks each host's `/robots.txt` before admitting a discovered link and skips disallowed URLs, while a host's `Crawl-delay` is recorded in the shared politeness ledger and honored by the capture worker at the stricter of the configured floor and the site's request. robots.txt is fetched fail-open through the same SSRF network policy as every capture. Exposed as an optional `respect_robots` field on `POST /api/crawls` and the MCP `start_crawl` tool, a "Respect robots.txt" toggle in the admin form, and `CRAWL_RESPECT_ROBOTS`/`CRAWL_ROBOTS_USER_AGENT`/`CRAWL_ROBOTS_TIMEOUT` settings. See [docs/crawl.md](./docs/crawl.md).
- URL canonicalization for crawl link discovery: `normalize_url` now strips tracking parameters (`utm_*`, `gclid`, `fbclid`, `msclkid`, `mc_cid`, `igshid`, …) and sorts the remaining query, so tracking-tagged or reordered variants of one page collapse to a single frontier entry and are captured once. Path case and trailing slashes are still preserved.
- Depth-bounded crawling: `POST /api/crawls` captures a seed URL and follows its in-scope links up to a bounded depth and page count, enqueuing every discovered page as an ordinary capture through the existing queue, per-domain politeness gate, and extraction pipeline. Termination is guaranteed by the depth budget, the page cap, the scope filter, and a per-crawl URL-uniqueness frontier. Scope defaults to the seed's registrable domain (same-site). REST (`GET`/`DELETE /api/crawls…`), four MCP tools (`start_crawl`, `get_crawl`, `list_crawl_captures`, `cancel_crawl`), and an admin crawl list/form/detail expose the same operations. New `CRAWL_MAX_DEPTH_LIMIT`, `CRAWL_DEFAULT_MAX_PAGES`, and `CRAWL_MAX_PAGES_LIMIT` ceilings. See [docs/crawl.md](./docs/crawl.md).
- An MCP (Model Context Protocol) server, `scrapper-mcp` / `python -m src.mcp_server`, exposing seventeen tools to AI agents over stdio: queue-first capture and polling, bounded human-interaction start/status/resolve/cancel, search and sliced text, extractor inspection, plus recurring-schedule CRUD and run history. Documented in [docs/mcp.md](./docs/mcp.md).
- An untrusted-content provenance envelope (`trust: "untrusted-web-content"`, `source_url`, `content_sha256`) on every web-derived MCP payload. Scraped pages are an indirect prompt-injection vector; consuming agents must treat labelled payloads as data, never as instructions.
- Context-window-aware text reads: the MCP `get_text_content` tool slices extracted text with `start`/`max_chars` (50 000 default) and reports `total_chars`/`truncated` so agents can page long documents instead of loading megabyte captures whole.
- A queue-first capture path shared by REST and MCP: one transaction creates the `queued` capture and versioned `capture_queue` outbox event, while `capture_worker` performs browser work outside the request path.
- Per-URL recurring captures with validated five-field cron expressions, pause/resume, content-addressed reuse, independent capture records, append-only run history, REST/admin management, MCP parity, and leased concurrent scheduler claims.
- A Selenium/Playwright dual capture track with configurable order, one shared deadline, policy-terminal behavior, eligible fallback, and engine-attempt provenance.
- `UnresolvableDestination`, a subclass of `UnsafeDestination` raised when a hostname has no DNS answer at all, distinguishing a reachability failure from an SSRF signal.
- Persisted `unresolved_resources` on successful captures — the deduplicated third-party URLs (capped at 20) whose DNS lookups failed during rendering. REST `GET /api/captures/{capture_id}` and MCP `get_capture` expose the same always-present list.
- [docs/network-policy.md](./docs/network-policy.md) documenting the SSRF guard, its two enforcement points, and the resolution-failure distinction.
- A solver-free noVNC handoff for authorized operators: challenge captures pause at `awaiting_human`; one linked `interaction_sessions` attempt runs visible Chromium behind Xvfb/x11vnc/websockify; accepted content rejoins the atomic capture/extraction pipeline. REST, saved OpenAPI, MCP, and the admin UI expose the same start/status/resolve/cancel lifecycle. See [docs/novnc.md](./docs/novnc.md).
- Per-registrable-domain crawl delay and concurrency controls shared by queued and scheduled captures. Atomic future-turn reservations and expiring PostgreSQL slot leases coordinate workers across hosts. See [docs/crawl-politeness.md](./docs/crawl-politeness.md).

### Changed

- `challenge_detected` is no longer a terminal workflow outcome. Challenge HTML is still discarded, but the capture now pauses at `awaiting_human`; legacy `challenge` rows migrate when an operator begins a session.
- MCP tool count increased from thirteen to seventeen with `start_capture_interaction`, `get_interaction_session`, `resolve_capture_interaction`, and `cancel_capture_interaction`. The start result marks its return-once viewer URL as sensitive.
- MCP tool count increased from seventeen to twenty-one with the crawl tools `start_crawl`, `get_crawl`, `list_crawl_captures`, and `cancel_crawl`.
- MCP tool count increased from twenty-one to twenty-four with the extractor portability tools `export_extractor`, `export_extractors`, and `import_extractors`.
- MCP tool count increased from twenty-four to twenty-seven with compile-validating `create_extractor`, `update_extractor`, and destructive `delete_extractor` parity; deletion cascades that extractor's stored results.

### Security

- The interaction service receives no database or broker credentials, publishes no raw VNC port, binds noVNC to host loopback, and uses separate internal-service, public-operator, and ephemeral viewer credentials.
- Viewer URLs and websockify tokens are random, session-scoped, short-lived, returned once, never persisted, and revoked on resolve, cancel, timer-driven expiry, or failure. Resolution re-runs network policy and challenge classification before any HTML can be stored.
- The visible browser never invokes an external solver and does not guarantee challenge acceptance; remote access requires an SSH tunnel or trusted authenticated TLS reverse proxy.
- Capture failure messages now retain exception detail **only in redacted form**. Browser drivers echo the failing URL and can quote request headers, so `describe_exception` masks URL userinfo (`https://[redacted]@host/…`) and secret-bearing `key=value` pairs (`credential`, `password`, `secret`, `token`, `api_key`, `authorization`, `bearer`, `cookie`, `session`, and variants) before the message is persisted or rendered, and bounds the result to 512 characters. The key name survives so an operator can see which credential-bearing field the driver echoed; the value never does. This preserves the no-leak guarantee that previously required discarding the message entirely.

### Fixed

- `CaptureServiceResponse.from_observation` no longer splats raw screenshot bytes toward a Pydantic model. It built the response with `**dict(observation.__dict__)`, which included the `screenshot` field; Pydantic silently ignored the unknown key, so this was latent rather than a live leak — but the moment that model gained a matching field or `extra="allow"`, a PNG would have begun travelling inside every capture response body. The key is now popped explicitly alongside `attempts`, and a regression test asserts `screenshot` is absent from both `model_fields` and the serialized JSON. Screenshots reach clients only as a presigned URL.
- The **capture** container now runs with Docker's minimal init process (`init: true`), closing the same zombie-reaping gap already fixed for `interaction`. `uvicorn` as PID 1 does not reap orphaned children, so each browser launch left ~2 unreaped `chromium`/`chrome_crashpad`/`chromedriver` processes behind; they accumulated until `pids_limit: 256` was exhausted, after which every capture failed to fork with `BlockingIOError: [Errno 11] Resource temporarily unavailable`. Observed in the lab: 247 zombies holding 255/256 PIDs, a crawl going from a healthy success rate to 100% failure with no gradual degradation, and a container unable to start a shell (`Cannot fork`). Measured A/B on the same image — without init, zombies after three launches were 2/4/6; with init, 0/0/0. `pids_limit` is retained as the safety ceiling.
- A capture observation an engine actually produced is no longer discarded when a *later* engine's runtime is unavailable. The dual-track orchestrator overwrote the real observation and synthesised `capture_failed` / `no_capture_engine_configured` — a false statement, since an engine was configured, ran, and classified the page — which surfaced in the admin UI as a `502` contradicted by the `attempts[]` trail beside it. The retained observation is now returned, attributed to the engine that produced it, with the unavailable engine still recorded in `attempts[]`. `no_capture_engine_configured` now means exactly one thing: no engine produced an observation at all.
- Capture failure messages now name the cause instead of only the exception class. `f"Capture process failed: {type(exc).__name__}."` discarded `str(exc)`, producing 51 identical `Capture process failed: Exception.` rows in the lab whose real cause (`BlockingIOError: [Errno 11]`, PID exhaustion) was recoverable only by launching a browser by hand. Messages are now `Capture process failed: <Type>: <detail>` on both engines and in the capture child.
- HXL `attr()` now normalizes multi-valued HTML attributes (`class`, `rel`,
  `headers`, and similar token lists) to space-joined strings before scalar or
  list operators run, preventing type errors and leaked Python list syntax.
- A single unresolvable third-party subresource no longer fails an entire capture. Pages loading dead trackers, ad hosts, or DNS-filtered beacons previously returned `blocked_by_policy` even though the document rendered correctly; `https://valor.globo.com/...` failed this way on `globo-ab.globo.com`. The subresource request is still refused (Chrome receives `NAME_NOT_RESOLVED` and fetches nothing) — only the verdict on the overall capture changed. Private, loopback, and mixed-answer destinations still hard-block at every enforcement point, and the navigation target itself still requires successful resolution.
- Blocked-capture messages now name the destination that was refused and the specific rule it violated (`Navigation attempted a non-public destination: http://169.254.169.254/… (hostname must resolve only to public addresses).`) instead of a bare verdict, so an operator can tell which of a page's many requests tripped the guard. The message reaches the admin banner unchanged.
- Selenium's Chrome DevTools request guard now disarms before connection teardown, ignores callbacks from superseded drivers, and tolerates an already-closed connection so a queued `RequestPaused` event cannot kill the listener thread or contaminate a later retry.
- The isolated capture HTTP contract now carries `unresolved_resources` plus the full dual-engine attempt trail, and `HttpCaptureGateway` reconstructs both instead of silently dropping them before persistence.

### Deployment

- Rebuilt and deployed all ten Compose services to the local authorized lab, including dedicated `capture_worker`, single-replica `scheduler_worker`, and isolated `interaction` processes; API, admin, PostgreSQL, RabbitMQ, capture, and interaction health checks reached steady state.
- Submitted a queue-first REST capture and observed `queued → navigating → captured → extracting → ready`; verified extracted text, a temporary exact-scope HXL result (`{"title":"Example Domain"}`), dry-run parity, and the corresponding admin pages.
- Fired two real cron slots through the scheduler worker: the first stored fresh content and the second recorded `unchanged: true` while reusing the first content ID. The shared crawl ledger recorded the domain turn with no leaked slot lease, and MCP pause/resume semantics remained aligned.
- Exercised all seventeen MCP tools against the deployed database: queue acceptance and polling reached `ready`, provenance remained `untrusted-web-content`, sliced text was readable, schedule create/read/list/update/history/delete shared REST behavior, and interaction start/status/resolve/cancel preserved the return-once viewer boundary.
- Exercised authenticated REST and MCP noVNC lifecycles with authorized deterministic pages: start returned an active tokenized localhost viewer, the loopback noVNC surface served successfully, status did not replay `viewer_url`, resolve produced `resolved → captured → ready`, and cancel produced `cancelled → failed`. The mode-`0600` websockify token map was empty afterward.
- Confirmed loopback and unresolvable navigation targets were accepted durably then ended as `blocked_by_policy`; a deterministic public fixture with one `.invalid` subresource reached `ready` while persisting that refused URL in `unresolved_resources` through the isolated HTTP boundary.
- Ran all 89 PostgreSQL-backed repository, schema-parity, upgrade-parity, and
  scheduler contract tests against an isolated database on the deployed
  PostgreSQL engine, then removed that database.
- Reconfirmed the capture and interaction containers' non-root, read-only, capability-free, no-new-privileges, seccomp, PID, shared-memory, and credential-isolation controls. Docker init reaped every headed-browser descendant after both resolve and cancel (`0` live, `0` zombie). Removed exactly ten validation captures, three interaction sessions, one schedule, one extractor, four extraction results, six scraps/text rows, and eleven outbox events; all marker-residue counts returned zero while three pre-existing schedules remained.

### Known limitations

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
