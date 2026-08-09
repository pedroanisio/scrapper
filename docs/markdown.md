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

# Markdown extraction

Every capture is stored twice after extraction: as flat text, and as structured
markdown. They are two representations, not two formattings of one.

| | `text_content` | `markdown_content` |
| --- | --- | --- |
| Shape | newline-joined visible strings | headings, lists, links, code fences, tables |
| Boilerplate | kept — nav and footer become lines | dropped when a main region exists |
| Good for | substring search, `LIKE` queries | chunking, embedding, feeding an LLM, reading |
| Nullable | no | **yes** — `NULL` means never converted |

## Why both

`extract_text` collapses a document to indistinguishable lines. A heading, a
list item and a table cell all arrive the same way, so a chunker cannot tell
where one section ends and the next begins, and chunks straddle unrelated
topics. Chunk quality is the dominant lever on retrieval quality — larger than
the choice of vector store — so the structure has to survive extraction.

Measured on a real 8.9 MB captured page from this corpus:

```
HTML 8,981,309  ->  markdown 10,972 chars in 0.13 s
                ->  flat text 15,187 chars in 0.09 s
markdown: 6 headings, 4 list items, 1 link, nav dropped
flat text: nav retained as bare lines (Research / Policy / Commitments / ...)
```

The markdown is *smaller* than the flat text because page furniture is gone.

## The `NULL` distinction

`markdown_content` is nullable, and the three states are load-bearing:

- **`NULL`** — never converted. A page captured before this feature, or one
  whose conversion failed. The backfill selects exactly these.
- **`''`** — converted, and the document genuinely had no prose (an empty shell
  or a pure-navigation page).
- **text** — converted successfully.

Collapsing `NULL` and `''` would either re-convert finished rows forever or
silently skip pages that need attention.

## Reading it

### REST

`format` selects the representation; the default is unchanged.

```bash
# Structured markdown
curl -fsS "http://localhost:5006/api/text-content?content_id=18&format=markdown"

# By URL
curl -fsS "http://localhost:5006/api/text-content?url=https://example.com/&format=markdown"

# Flat text (default, unchanged)
curl -fsS "http://localhost:5006/api/text-content?content_id=18"
```

```json
{
  "url": "https://example.com/",
  "text_content": "# Capture API\n\nSubmit a URL.\n\n## Parameters\n\n- `url`",
  "format": "markdown"
}
```

A capture with no markdown answers **404**, not the flat text. Silently serving
unstructured text as markdown would corrupt a downstream chunker, which cannot
tell the difference.

### MCP

```text
→ get_text_content {"content_id": 18, "format": "markdown"}
← {"content_id": 18, "url": "…", "text": "# Capture API…",
   "format": "markdown", "truncated": false,
   "provenance": {"trust": "untrusted-web-content", …}}
```

`format` defaults to `"text"`, so existing agents are unaffected. The
untrusted-content envelope applies exactly as before: markdown from a captured
page is still third-party text, and structure does not make it trustworthy.

### Admin

The capture detail page offers a **Markdown** download beside Text and HTML,
served from `/scraps/<id>/download/markdown` as `text/markdown`. The group is
hidden when no markdown exists rather than offering a link that 404s.

## Backfilling the existing corpus

Pages captured before this feature have `markdown_content IS NULL`. Conversion
is a separate operator action, not a migration step: the corpus is thousands of
pages, and a migration that converted them inline would hold the database while
it ran.

```python
from src.db.factory import DatabaseFactory
from src.config import settings
from src.workers.scrape_worker import backfill_markdown

database = DatabaseFactory.from_settings(settings)
while backfill_markdown(database, limit=500):
    pass          # resumable: each call converts the next batch
```

The backfill is resumable by construction — it selects on
`markdown_content IS NULL`, so an interrupted run continues where it stopped and
a run after the last row converts nothing and returns `0`.

## Conversion rules

- **Document region.** `main`, `article`, `[role=main]`, `#content`, `#main` in
  that order; falls back to `body`. Many captured pages have no `<main>`, and
  returning nothing for those would lose the capture.
- **Dropped always:** `script`, `style`, `noscript`, `template`, `svg`,
  `canvas`, `iframe`, `form`, `button`.
- **Dropped when something remains:** `nav`, `header`, `footer`, `aside`. A page
  that is *only* navigation still yields its navigation.
- **Escaping** applies to line-leading markdown syntax only, so a sentence
  containing an asterisk stays readable.
- **Code is verbatim** — whitespace inside `<pre>` is meaningful and is never
  collapsed.

## Failure behaviour

Markdown is an enrichment; extracted text is the contract. A conversion error
is logged and swallowed: the capture still reaches `ready` with its text, and
`markdown_content` stays `NULL` — which is exactly what the backfill looks for,
so the failure is retried rather than lost.

## Implementation

`src/services/markdown.py` — hand-written over BeautifulSoup rather than a
library dependency. It must be deterministic (the same HTML must always produce
the same markdown, or every re-extraction churns the corpus), typed under strict
mypy, and total (captured HTML is hostile; a converter that raises on a
truncated page would fail the capture that stored it).

Storage lives in `src/db/markdown_repositories.py`; the column is created by
migration 5.

## Related

- [`docs/architecture.md`](architecture.md) — capture states and the extraction pipeline
- [`docs/extractors.md`](extractors.md) — HXL extractors, the structured-field path
- [`docs/mcp.md`](mcp.md) — the agent-facing tool surface
- [`README.md`](../README.md) — project overview
