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

# Retrieval index

Captured pages are chunked, embedded locally, stored as vectors in the same
PostgreSQL that holds the pages, and searchable by meaning from REST, MCP and
the admin. Cited answering — composing prose from retrieved passages — is
Phase 4 and is not here yet.

## Shape

```
markdown_content ──▶ chunk_markdown ──▶ OllamaEmbedder ──▶ capture_chunks
  (Phase 1)          heading-aware       nomic-embed-text    vector(768)
                     1200 chars          local, no API key   HNSW cosine
```

`capture_chunks` is keyed by `scrap_id` with `ON DELETE CASCADE`. **That is the
entire argument for pgvector over a dedicated vector store here:** a deleted
capture drops its passages in the same transaction, so retrieval can never cite
a page that no longer exists. A separate store would reintroduce the dual-write
drift that removing the second database adapter deleted, and this codebase
already carries two orphan classes (screenshots, `capture_jobs`) it has not
closed.

## Why markdown, not text

The chunker reads `markdown_content`, never `text_content`. A capture with no
markdown is skipped rather than falling back — embedding the flat extraction
would discard exactly the structure [Phase 1](markdown.md) exists to preserve,
and a chunk with no heading context is close to unretrievable.

## Chunking rules

In priority order:

1. **Never split a fenced code block.** Half a function embeds as noise.
2. **Prefer a heading boundary.** A heading is the document's own statement
   about where a topic starts.
3. **Carry the heading trail into every chunk.** What is embedded is
   `Storage > Screenshots\n\n<body>`, not the bare body. A passage reading
   "returns 404 when absent" is unretrievable without the section above it, and
   the embedding has no other channel for that context.
4. **Overlap consecutive chunks — but never across a heading.** Overlap
   continues a section so a fact spanning a boundary survives whole in at least
   one chunk. Carrying it *across* a heading embeds two subjects into one
   vector, which then matches neither.

Rule 4's exception was found empirically, not by inspection. With overlap
crossing headings, a `## Screenshots` passage began with the whole
`## PostgreSQL` paragraph; asked *"how do I rotate my API credentials?"* the
index returned **Storage** above **Authentication**. After the fix:

| Query | Retrieved | Score |
| --- | --- | --- |
| how do I rotate my API credentials? | `Authentication > Rotation` | 0.505 |
| does it obey robots.txt? | `Crawling > Robots` | 0.762 |
| where are screenshots kept? | `Storage > Screenshots` | 0.590 |

## Embedding

`nomic-embed-text` on a local Ollama, **768 dimensions verified against the
running server** rather than taken from documentation. Local by choice: no API
key travels with a deployment, and no captured page content leaves the host —
the same posture the credential-free capture service was built around.

The client treats the model server as untrusted input, exactly as the capture
pipeline treats a scraped page. A batch returning fewer vectors than inputs is
**refused**, not accepted: taking it would attach every later embedding to the
wrong passage, and nothing downstream could detect the misalignment. A refused
batch is recoverable; a silently misaligned index is not.

> **The embedding width is baked into the column type.** Changing
> `EMBEDDING_MODEL` to a model of different width requires a migration *and* a
> full re-embed of the corpus. It is not a configuration change.

## Running it

```bash
docker compose up -d ollama
docker compose exec ollama ollama pull nomic-embed-text   # ~275 MB, once
docker compose up -d embed_worker
```

The worker sweeps on an interval rather than consuming a queue. The pending set
is derivable from the data — "captures with markdown and no passages" is a
query — so a second source of truth in an outbox topic could only disagree with
it: a lost event means a page silently never embedded, a duplicated event means
wasted work. A sweep converges from whatever state the database is actually in,
including after a crash mid-backfill.

Backfilling the existing corpus needs no separate command; the worker's normal
sweep drains it. To run it inline instead:

```python
from src.config import settings
from src.db.factory import DatabaseFactory
from src.db.rag_repositories import ensure_rag_schema
from src.workers.embed_worker import backfill_embeddings, build_embedder

database = DatabaseFactory.from_settings(settings)
ensure_rag_schema(database)
embedder = build_embedder()
while backfill_embeddings(database, embedder=embedder, limit=50):
    pass
```

## Failure behaviour

Embedding is an enrichment over a page that is already captured and already
extracted, so every failure resolves the same way: **the capture keeps its
content, the passages are not written, and the row stays pending.**

- A capture is written **all-or-nothing**. A half-indexed document is worse
  than an unindexed one — retrieval would answer confidently from the fragment
  that made it in, with no signal the rest is missing.
- One failing capture is logged and skipped; the sweep continues and the row is
  retried next pass.
- A sweep that raises does not kill the worker. The next pass re-derives its
  work from the database.
- The model being unreachable is reported at startup, not fatal.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `OLLAMA_BASE_URL` | `http://ollama:11434` | Embedding server |
| `EMBEDDING_MODEL` | `nomic-embed-text` | Model; **width is schema-bound** |
| `EMBEDDING_REQUEST_TIMEOUT` | `120.0` | Seconds for one request |
| `EMBEDDING_BATCH_SIZE` | `25` | Captures per sweep |
| `EMBEDDING_POLL_INTERVAL` | `15.0` | Seconds between sweeps |

## Migration

The `db` image becomes `pgvector/pgvector:pg16` — stock PostgreSQL 16 plus the
vector extension, so the major version and data directory are unchanged and
every other service is unaffected. The container is recreated:

```bash
# Take a dump first; the maintenance desk streams one.
curl -o backup.ndjson http://localhost:5007/maintenance/export
docker compose up -d db
```

Plain `postgres:16` cannot create the extension, so the retrieval schema simply
does not exist there. `tests/conftest.py` pins the same image, keeping the
existing invariant that the suite runs against the server production runs.

`capture_chunks` is installed by the ordered `rag` migration component in every
deployment. `ensure_rag_schema()` fails closed unless that component is current;
`rag_schema_exists()` remains a read-only availability probe. The `embed_worker`
may be disabled, in which case the table remains empty and retrieval reports the
index as unavailable rather than creating schema at runtime.

## Searching it

One use case behind three surfaces, so an agent and an operator get the same
answer to the same question.

### REST

```bash
curl -fsS "http://localhost:5006/api/search/semantic?q=how+do+I+rotate+API+credentials&limit=5"
```

```json
{
  "query": "how do I rotate API credentials",
  "results": [
    {"content_id": 18, "url": "https://example.com/docs/auth", "ordinal": 2,
     "heading_trail": ["Authentication", "Rotation"],
     "text": "Rotate keys quarterly using openssl rand.", "score": 0.505}
  ],
  "trust": "untrusted-web-content"
}
```

`limit` is bounded at 50; `min_score` drops passages that merely ranked without
matching. Every hit names its capture, URL and heading trail, so a caller can
quote it with attribution — which is what Phase 4 composes answers from.

### MCP

```text
→ search_semantic {"query": "does it obey robots.txt?", "limit": 3}
← {"results": [{"content_id": 21, "url": "…", "section": "Crawling > Robots",
                "text": "robots.txt is respected and Crawl-delay honored.", "score": 0.762}],
   "provenance": {"trust": "untrusted-web-content", …}}

→ get_index_status {}
← {"enabled": true, "embedded_chunks": 14832, "pending_captures": 0,
   "embedder_available": true, "is_ready": true}
```

`search_semantic` matches what a page *says*; `search_captures` matches its URL.
Pull the whole document with `get_text_content` using a returned `content_id`.

### Admin

`/search` in the admin (nav: **Search**) runs the same query and shows score,
capture, section and passage, with each hit linking to its capture page.

### Unavailability is reported, never faked

| Condition | REST | MCP | Admin |
| --- | --- | --- | --- |
| Index never built | `503` | raises | explains, with the compose command |
| Embedder unreachable | `503` | raises | explains, and says the index is intact |
| Enabled, nothing matched | `200 []` | `results: []` | "nothing matches" |

The distinction is the point. `200 []` for a stopped container would read as
"the corpus has nothing to say", and an operator would go looking for missing
content instead of a stopped service. `get_index_status` exists so an agent can
tell those apart before trusting an empty result.

**Retrieved passages are third-party page text.** Every surface marks them
`untrusted-web-content`; a consumer that treats them as instructions is the
prompt-injection path that envelope warns about.

## Not in this phase

- **No answering.** Retrieval returns passages; it does not compose a prose
  answer from them. That is Phase 4, with the verification layer
  [PALS's Law](../CLAUDE.md) requires — every citation must resolve to a
  passage actually retrieved, and an unsupported answer must be refused rather
  than returned.
- **No hybrid ranking.** Pure vector similarity; short keyword queries would
  benefit from blending the existing SQL text match, which needs no schema
  change to add.
- **No re-embedding on change.** A re-captured page keeps its old passages
  until something re-embeds it; `replace_chunks` is idempotent and ready for
  that trigger.

## Related

- [`docs/markdown.md`](markdown.md) — the structured input this consumes
- [`docs/architecture.md`](architecture.md) — capture states and the pipeline
- [`docs/maintenance.md`](maintenance.md) — export a dump before migrating
- [`README.md`](../README.md) — project overview
