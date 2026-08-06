---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "OpenAI Codex (GPT-5)"
  date: "2026-08-06"
---

# Scrapper

## Disclaimer

This work is subject to the methodological caveats and commitments described in [DISCLAIMER.md](./DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

Scrapper captures rendered web pages, stores accepted HTML, and extracts searchable text through a RabbitMQ worker. It includes a FastAPI service, SQLite and PostgreSQL adapters, and a small Flask admin interface for inspecting and managing captures.

## Lab posture

In this lab scenario, we are **assessing alternatives** for acquiring authorized test data and **validating behavior** at anti-bot, network-policy, and timeout boundaries. Scrapper detects challenge pages and records a sanitized terminal outcome; it does not solve or bypass CAPTCHAs. Run experiments only against systems you own or are explicitly authorized to test.

## What it provides

- Rendered-page capture with Selenium, bounded navigation retries, and a killable whole-capture deadline.
- Public-network enforcement before the initial request, on every browser HTTP(S) request, and on the final URL.
- Typed terminal outcomes that prevent challenge, blocked, empty, timed-out, or failed captures from being stored.
- Persisted capture state and append-only transitions from submission through extraction.
- Durable HTML storage in SQLite for local use or PostgreSQL for the full stack.
- A transactional outbox that retains extraction work while RabbitMQ is unavailable.
- An isolated, credential-free Chromium service with a read-only filesystem and constrained runtime.
- Paginated API search and text lookup by URL or capture ID.
- Custom HXL extractors scoped to an exact URL, a domain, or a URL pattern that turn
  matching captures into typed JSON records with per-field coverage diagnostics —
  see [Extractors](./docs/extractors.md).
- Admin dashboard, capture browser, deletion, re-queue, scrape submission, and
  extractor management (create/edit/toggle/delete plus dry-run preview with
  per-field coverage) at `/extractors`.
- An MCP server exposing capture, search, context-window-sliced text, and extractor
  tools to AI agents, with untrusted-content provenance envelopes on every
  web-derived payload — see [MCP server](./docs/mcp.md).
- Typed Python 3.12 code with Ruff, strict mypy, and a branch-aware 90% coverage gate.

## Architecture

| Component | Responsibility | Default port |
| --- | --- | --- |
| FastAPI (`src.app`) | Owns the public REST contract, capture state, persistence, and outbox transaction | `5006` |
| Capture service (`src.capture_app`) | Runs bounded Chromium capture without database or broker credentials | internal `5010` |
| Outbox worker (`src.workers.outbox_worker`) | Publishes committed extraction events with retry accounting | — |
| Worker (`src.workers.scrape_worker`) | Converts stored HTML into normalized visible text | — |
| Flask admin (`src.admin.app`) | Browses exact workflow state/history and durably requeues extraction | `5007` |
| MCP server (`src.mcp_server`) | Serves capture/search/text/extractor tools to AI agents over stdio | stdio |
| PostgreSQL / SQLite | Stores capture jobs, transitions, HTML, outbox events, and extracted text | `5432` / local file |
| RabbitMQ | Delivers already-committed extraction events to workers | `5672` |

For each submission, the API persists `queued`, advances to `navigating`, and calls the private capture service. That service has no database or RabbitMQ credentials. Browser startup rotates through a sampled pool of distinct Chrome-on-Linux user-agents from `fake-useragent`, rejects values that advertise headless mode, and falls back to a fixed compatible value if the pool cannot be built. Pool size is a ceiling, not a guarantee; shortfall is logged without failing capture. This normalizes the authorized lab fixture; it does not solve a challenge. A Chrome DevTools guard pauses each HTTP(S) request until its destination resolves only to public addresses; a subresource whose hostname has no DNS answer at all fails alone (it cannot reach a private network) and is reported in `unresolved_resources` rather than failing the capture. After navigation, the classifier emits one terminal observation. Rejected captures become `challenge` or `failed` without storing HTML.

For an accepted page, one database transaction stores the HTML, advances the job to `captured`, and inserts a versioned extraction event in `outbox_events`. The outbox worker publishes that event and marks it delivered only after broker acceptance. The extraction worker then advances `captured → extracting → ready`; a processing error ends at `failed`. Manual requeue uses the same state-plus-outbox transaction and never publishes directly from the admin request.

After visible-text extraction succeeds, the worker also runs every enabled [HXL extractor](./docs/extractors.md) whose scope matches the capture URL and upserts one structured-records row per (capture, extractor) pair. Extractor failures are logged and never block the text pipeline; requeue re-runs extractors idempotently.

See [Architecture](./docs/architecture.md) for the full boundary, state, failure, and deployment model.

### Capture outcomes

| Outcome | HTTP status | Stored or queued? | Meaning |
| --- | ---: | --- | --- |
| `captured` | `201` | Yes | A rendered document passed policy and challenge classification. |
| `blocked_by_policy` | `400` | No | The initial, subresource, redirect, or final destination resolved to a non-public address. A subresource whose hostname does not resolve at all fails on its own and is reported in `unresolved_resources` instead — see [Network policy](./docs/network-policy.md). |
| `challenge_detected` | `502` | No | A supported full-page anti-bot challenge signature was detected. |
| `navigation_failed` | `502` | No | Navigation was exhausted or the rendered document was empty. |
| `deadline_exceeded` | `504` | No | The process-group deadline expired and the browser tree was terminated. |
| `capture_failed` | `502` | No | An unexpected capture or child-process failure occurred. |

## Quick start with Docker

Prerequisites: Docker with Compose support.

```bash
cp .env.example .env
# Replace POSTGRES_PASSWORD and ADMIN_SECRET_KEY before shared deployment.
docker compose up --build
```

Then open:

- API documentation: <http://localhost:5006/docs>
- Health check: <http://localhost:5006/health>
- Admin interface: <http://localhost:5007>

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
```

The MCP server runs on stdio and is started by an MCP client rather than kept
running in a terminal:

```bash
claude mcp add scrapper -- uv run scrapper-mcp
```

SQLite is the default local database. Set `DATABASE_TYPE=postgres` and the `POSTGRES_*` variables to use PostgreSQL.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Liveness and application version |
| `POST` | `/api/scrape` | Capture a URL and enqueue text extraction |
| `GET` | `/api/captures/{capture_id}` | Read current persisted state and sanitized capture evidence |
| `GET` | `/api/search` | Search captures with pagination |
| `GET` | `/api/text-content` | Retrieve extracted text by `url` or `content_id` |
| `POST` | `/api/extractors` | Define an HXL extractor for a URL/domain/pattern scope |
| `GET` | `/api/extractors` | List extractor definitions |
| `GET` | `/api/extractors/{id}` | Read one extractor definition |
| `PUT` | `/api/extractors/{id}` | Update an extractor in place (rule re-validated) |
| `DELETE` | `/api/extractors/{id}` | Delete an extractor and its stored results |
| `POST` | `/api/extractors/{id}/test` | Dry-run an extractor against a stored capture |
| `GET` | `/api/extractions` | List structured records stored for a capture (`content_id`) |

Successful capture example:

```bash
curl -X POST http://localhost:5006/api/scrape \
  -H 'content-type: application/json' \
  -d '{"url":"https://example.com"}'
```

```json
{
  "content_id": 7,
  "capture_id": 17,
  "state": "captured",
  "url": "https://example.com/",
  "content": "<!doctype html>...",
  "capture": {
    "capture_id": 17,
    "state": "captured",
    "content_id": 7,
    "outcome": "captured",
    "requested_url": "https://example.com/",
    "final_url": "https://example.com/",
    "title": "Example Domain",
    "elapsed_seconds": 0.81,
    "content_sha256": "31cbda82ae6aaca6662eb6555637185cc8c40a4e6ec197f5f1ef73d9d7a20b24"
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
  "content_sha256": "31cbda82ae6aaca6662eb6555637185cc8c40a4e6ec197f5f1ef73d9d7a20b24"
}
```

Rejected challenge example (`HTTP 502`):

```json
{
  "detail": {
    "outcome": "challenge_detected",
    "requested_url": "https://example.com/",
    "final_url": "https://example.com/",
    "title": "Just a moment...",
    "elapsed_seconds": 1.24,
    "content_sha256": "31cbda82ae6aaca6662eb6555637185cc8c40a4e6ec197f5f1ef73d9d7a20b24",
    "error_code": "challenge_detected",
    "message": "An anti-bot challenge blocked capture."
  }
}
```

Timed-out captures use the same error envelope with `outcome` set to `deadline_exceeded`, `error_code` set to `capture_deadline_exceeded`, and status `504`. Runtime OpenAPI is available at `/openapi.json`; the reviewed release snapshot is committed at [`docs/api/openapi.json`](./docs/api/openapi.json).

RabbitMQ availability is no longer part of the HTTP commit boundary. A successful `201` means the capture, HTML, state transition, and extraction outbox event committed together. If RabbitMQ is down, the outbox worker records a sanitized failed attempt and retries the retained event on a later poll.

### Client surfaces

- REST/OpenAPI exposes capture submission plus `GET /api/captures/{capture_id}`, scoped extractor CRUD, dry-run coverage, and stored structured results.
- The MCP server (`scrapper-mcp`) exposes capture, search, sliced text, and extractor tools to AI agents over the same `capture_and_store` use case the REST API uses — see [MCP server](./docs/mcp.md).
- The admin displays exact workflow state, transition history, sanitized errors, transactional requeue, extractor management/dry-run screens, and matching extractor result status with JSON copy/download actions.
- The CLI reads already stored content and is unaffected by capture submission changes.
- No language SDK is shipped by this repository; REST and MCP are the two supported client surfaces and are kept in step.

See [CHANGELOG.md](./CHANGELOG.md) and the [2.2.0 migration guide](./docs/migrations/2.2.0-durable-capture.md) before upgrading an existing client.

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
| `APP_VERSION` | `2.2.0` | Reported service version; defaults to the installed package version |
| `DATABASE_TYPE` | `sqlite` | Persistence backend: `sqlite` or `postgres` |
| `SQLITE_PATH` | `scrapper.db` | SQLite database file path |
| `POSTGRES_DB` | `database` | PostgreSQL database name |
| `POSTGRES_USER` | `user` | PostgreSQL role name |
| `POSTGRES_PASSWORD` | `password` | PostgreSQL role password |
| `POSTGRES_HOST` | `db` | PostgreSQL host name |
| `POSTGRES_PORT` | `5432` | PostgreSQL TCP port |
| `RABBITMQ_URL` | `amqp://guest:guest@rabbitmq/` | AMQP connection URL |
| `OUTBOX_POLL_INTERVAL` | `1.0` | Seconds the outbox dispatcher waits between delivery batches |
| `OUTBOX_BATCH_SIZE` | `100` | Maximum pending outbox events attempted in one delivery batch |
| `SCRAPER_API_URL` | `http://web:5006/api` | Base URL the admin UI uses to reach the scraper API |
| `CAPTURE_SERVICE_URL` | `unset` | Private base URL for the isolated capture service; local capture when unset |
| `CAPTURE_SERVICE_REQUEST_TIMEOUT` | `100` | HTTP timeout for isolated capture requests; keep above capture deadline |
| `ADMIN_SECRET_KEY` | `change-me` | Flask session signing secret |
| `BROWSER_HEADLESS` | `true` | Run Chrome without a visible window |
| `BROWSER_PAGE_LOAD_TIMEOUT` | `20` | Page-load timeout in seconds |
| `BROWSER_CAPTURE_TIMEOUT` | `90` | Hard whole-capture deadline in seconds, including browser startup and teardown |
| `CAPTURE_ENGINE_TRACK` | `selenium` | Dual-track capture order: `selenium` tries Selenium then falls back to Playwright, `playwright` inverts it, and the `_only` tracks disable fallback |
| `NAVIGATION_RETRIES` | `3` | Maximum page-load attempts |
| `NAVIGATION_RETRY_DELAY` | `1.0` | Delay between navigation retries in seconds |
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

## Project layout

```text
src/api/       HTTP routes and schemas
src/admin/     Operational web interface and templates
src/db/        Persistence protocol and adapters
src/domain/    Capture state machine and extraction domain models
src/services/  Browser, navigation, extraction, and queue boundaries
src/mcp_server/ Model Context Protocol server for AI agents
src/application/ Use cases shared by the REST, admin, and MCP surfaces
src/workers/   RabbitMQ text-extraction worker
docs/          Architecture, MCP, network policy, OpenAPI snapshot, and migration guidance
tests/         Unit and in-process integration tests
```

## Troubleshooting

- Chrome fails in a container: rebuild the `capture` target, confirm 2 GB shared memory and the tmpfs mounts, and verify `docker/chromium-seccomp.json` is applied. Do not switch to `seccomp=unconfined` or add `--no-sandbox`.
- Capture returns `400`: inspect the typed outcome and do not retry a policy block unchanged.
- Capture returns `502` with `challenge_detected`: stop the unchanged retry loop and assess an authorized alternative.
- Capture returns `502` with `capture_service_unavailable`: inspect the private `capture` service health and logs; the public web image intentionally contains no browser.
- Capture returns another `502`: navigation or browser capture failed; inspect `error_code` before retrying.
- Capture returns `504`: raise `BROWSER_CAPTURE_TIMEOUT` only after confirming the target is authorized and normally needs more time.
- Extraction remains at `captured`: inspect `outbox_worker` delivery attempts and RabbitMQ health. The committed HTML and event remain in PostgreSQL for retry.
- Extraction remains at `extracting` or ends at `failed`: inspect `scraper_worker`; use the admin requeue action only after resolving the failure.
- Text lookup returns `404`: the worker may not have processed the capture yet; re-queue it from the admin interface.
- PostgreSQL connection fails: confirm `DATABASE_TYPE=postgres` and that all `POSTGRES_*` values match the database service.
