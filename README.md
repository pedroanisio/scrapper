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

Scrapper captures rendered web pages, stores their HTML, and extracts searchable text through a RabbitMQ worker. It includes a FastAPI service, SQLite and PostgreSQL adapters, and a small Flask admin interface for inspecting and managing captures.

## What it provides

- Rendered-page capture with Selenium and bounded navigation retries.
- Durable HTML storage in SQLite for local use or PostgreSQL for the full stack.
- Asynchronous visible-text extraction through RabbitMQ.
- Paginated API search and text lookup by URL or capture ID.
- Admin dashboard, capture browser, deletion, re-queue, and scrape submission.
- Typed Python 3.12 code with Ruff, strict mypy, and a branch-aware 90% coverage gate.

## Architecture

| Component | Responsibility | Default port |
| --- | --- | --- |
| FastAPI (`src.app`) | Validates requests, captures pages, persists HTML, queues extraction | `5006` |
| Worker (`src.workers.scrape_worker`) | Converts stored HTML into normalized visible text | — |
| Flask admin (`src.admin.app`) | Browses captures and performs operational actions | `5007` |
| PostgreSQL / SQLite | Stores captures and extracted text | `5432` / local file |
| RabbitMQ | Connects capture submission to text extraction | `5672` |

The API stores a capture before publishing its ID to `scrape_queue`. The worker consumes that ID, removes non-visible elements, normalizes whitespace, and upserts the extracted text.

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
```

SQLite is the default local database. Set `DATABASE_TYPE=postgres` and the `POSTGRES_*` variables to use PostgreSQL.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Liveness and application version |
| `POST` | `/api/scrape` | Capture a URL and enqueue text extraction |
| `GET` | `/api/search` | Search captures with pagination |
| `GET` | `/api/text-content` | Retrieve extracted text by `url` or `content_id` |

Example:

```bash
curl -X POST http://localhost:5006/api/scrape \
  -H 'content-type: application/json' \
  -d '{"url":"https://example.com"}'
```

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
| `APP_VERSION` | `2.0.0` | Reported service version; defaults to the installed package version |
| `DATABASE_TYPE` | `sqlite` | Persistence backend: `sqlite` or `postgres` |
| `SQLITE_PATH` | `scrapper.db` | SQLite database file path |
| `POSTGRES_DB` | `database` | PostgreSQL database name |
| `POSTGRES_USER` | `user` | PostgreSQL role name |
| `POSTGRES_PASSWORD` | `password` | PostgreSQL role password |
| `POSTGRES_HOST` | `db` | PostgreSQL host name |
| `POSTGRES_PORT` | `5432` | PostgreSQL TCP port |
| `RABBITMQ_URL` | `amqp://guest:guest@rabbitmq/` | AMQP connection URL |
| `SCRAPER_API_URL` | `http://web:5006/api` | Base URL the admin UI uses to reach the scraper API |
| `ADMIN_SECRET_KEY` | `change-me` | Flask session signing secret |
| `BROWSER_HEADLESS` | `true` | Run Chrome without a visible window |
| `BROWSER_PAGE_LOAD_TIMEOUT` | `20` | Page-load timeout in seconds |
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
```

Pytest measures all of `src`, including branches, and fails below 90% total coverage.

## Project layout

```text
src/api/       HTTP routes and schemas
src/admin/     Operational web interface and templates
src/db/        Persistence protocol and adapters
src/services/  Browser, navigation, extraction, and queue boundaries
src/workers/   RabbitMQ text-extraction worker
tests/         Unit and in-process integration tests
```

## Troubleshooting

- Chrome fails in a container: rebuild the image and confirm shared memory settings are available.
- Capture returns `503`: verify RabbitMQ is reachable through `RABBITMQ_URL`.
- Text lookup returns `404`: the worker may not have processed the capture yet; re-queue it from the admin interface.
- PostgreSQL connection fails: confirm `DATABASE_TYPE=postgres` and that all `POSTGRES_*` values match the database service.
