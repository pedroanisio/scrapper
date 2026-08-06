---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Fable 5 via Claude Code"
  date: "2026-08-06"
---

# MCP Server

Scrapper exposes its capture, search, text, and extractor surface to AI
agents through a [Model Context Protocol](https://modelcontextprotocol.io)
server. The MCP surface mirrors the REST API: both transports run the same
`capture_and_store` use case (`src/application/capture_use_cases.py`), so a
capture initiated over MCP leaves exactly the same durable state, outbox
event, and state-transition history as one initiated over HTTP.

[← back to root README](../README.md)

## Running

```bash
scrapper-mcp                        # console script (stdio transport)
python -m src.mcp_server            # equivalent module form
```

Configuration is identical to the API service: the server reads the same
environment variables (`DATABASE_TYPE`, `SQLITE_PATH`, `POSTGRES_*`, capture
gateway settings) via `src/config.py`. No MCP-specific settings exist.

Register with an MCP client, e.g. Claude Code:

```bash
claude mcp add scrapper -- python -m src.mcp_server
```

or in `.mcp.json`:

```json
{
  "mcpServers": {
    "scrapper": {
      "command": "python",
      "args": ["-m", "src.mcp_server"],
      "cwd": "/path/to/scrapper"
    }
  }
}
```

## Tools

| Tool | Arguments | Returns |
|---|---|---|
| `scrape_url` | `url` | Capture metadata + `content_id` + `unresolved_resources` (never raw HTML) |
| `get_capture` | `capture_id` | Durable workflow state and sanitized evidence |
| `search_captures` | `url_contains?`, `page?`, `per_page?` | Paginated capture summaries (no content) |
| `get_text_content` | `content_id`, `start?`, `max_chars?` | Sliced extracted text in a provenance envelope |
| `list_extractors` | — | Configured HXL extractors and their URL scopes |
| `get_extraction_results` | `content_id` | Stored structured extraction records |
| `dry_run_extractor` | `extractor_id`, `content_id` | One extractor executed without persisting |

### Design contracts

- **No raw HTML in tool results.** Rendered pages routinely exceed a model's
  context window (captures above 1 M characters are normal). `scrape_url`
  returns metadata plus a `content_id`; agents pull extracted text through
  `get_text_content`, which slices with `start`/`max_chars` (default
  50 000 characters) and reports `total_chars`/`truncated` for paging.
- **Untrusted-content envelope.** Every web-derived payload carries
  `provenance: {trust: "untrusted-web-content", source_url, …}`. Scraped
  pages are an indirect prompt-injection vector; consuming agents must treat
  payloads with this label as data, never as instructions. The server's MCP
  `instructions` string repeats this contract to clients.
- **Typed failure outcomes.** `scrape_url` never raises for upstream
  failures — it returns `status` ∈ {`captured`, `challenge_detected`,
  `blocked_by_policy`, `navigation_failed`, `deadline_exceeded`,
  `capture_failed`, `duplicate_content`} with `error_code`/`message`, the
  same taxonomy the REST API maps to HTTP status codes.

## Example session

```text
→ scrape_url {"url": "https://www.estadao.com.br/"}
← {"status": "captured", "content_id": 15, "capture_id": 23,
   "state": "captured", "content_sha256": "5a301dc5…",
   "unresolved_resources": [],
   "provenance": {"trust": "untrusted-web-content",
                  "source_url": "https://www.estadao.com.br/", …}}

→ scrape_url {"url": "https://valor.globo.com/carreira/noticia/…"}
← {"status": "captured", "content_id": 16, …,
   "unresolved_resources": ["https://globo-ab.globo.com/v2/selected-alternatives"]}
   # the page captured; that third-party host simply does not resolve
   # (see docs/network-policy.md)

→ get_text_content {"content_id": 15, "max_chars": 4000}
← {"text": "Estadão | As Últimas Notícias…", "start": 0,
   "returned_chars": 4000, "total_chars": 15900, "truncated": true,
   "provenance": {"trust": "untrusted-web-content", …}}

→ get_extraction_results {"content_id": 15}
← {"results": [{"extractor_id": 3, "records": {…}, "errors": []}], …}
```

## Testing

`tests/test_mcp_server.py` exercises every tool end-to-end through
`FastMCP.call_tool` against a temporary SQLite database and a fake capture
gateway; `tests/test_capture_use_cases.py` covers the shared capture
workflow both transports depend on.

## Relationship to the REST API

| Concern | REST | MCP |
|---|---|---|
| Capture workflow | `POST /scrape` | `scrape_url` (same use case) |
| Capture state | `GET /captures/{id}` | `get_capture` |
| Search | `GET /search` (returns content) | `search_captures` (summaries only) |
| Extracted text | `GET /text-content` (whole document) | `get_text_content` (sliced, enveloped) |
| Extractors | `/extractors` CRUD + dry-run | read-only list, results, dry-run |

Extractor **mutation** (create/update/delete) is deliberately not exposed
over MCP: agents consume extraction output; changing extraction rules stays
a human/operator action in the admin UI or REST API.

## See also

- [Network policy (SSRF guard)](network-policy.md) — how capture targets and
  sub-resources are validated, and what `unresolved_resources` means.
