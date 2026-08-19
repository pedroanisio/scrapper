---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 (claude-opus-5[1m]) via Claude Code"
  date: "2026-08-07"
---

# Custom Extractors (HXL)

[← back to README](../README.md)

Scrapper can turn captured pages into **typed JSON records** using HXL
(HTML eXtraction Language) — a declarative, Turing-incomplete rule
language. An *extractor* binds one HXL rule to a **URL scope**; whenever a
capture's URL falls inside that scope, the worker runs the rule and stores
the resulting records next to the capture.

This is built on a general scoping foundation (`src/domain/scoping.py`):
the same exact-URL / domain / pattern model is intended to carry any
future per-site configuration, extractors being the first consumer.

## Concepts

| Term | Meaning |
| --- | --- |
| Extractor | Named, enabled/disabled definition: `scope` + HXL `rule_source` |
| Scope kind `exact` | Matches one URL by string equality |
| Scope kind `domain` | Matches a hostname and all its subdomains (`estadao.com.br` matches `www.estadao.com.br`, not `evilestadao.com.br`) |
| Scope kind `pattern` | Matches when a regex searches successfully anywhere in the URL |
| Result | One row per (capture, extractor): JSON records, diagnostics, and the rule's content hash for provenance |

Rules are **compile-validated at write time**: an extractor whose HXL does
not compile is rejected with line-level errors and never reaches storage.

## Execution model

- Every enabled extractor whose scope matches runs — there is no
  precedence; results are stored per (capture, extractor) pair.
- Extractors run in the worker **after** visible-text extraction, and a
  failing extractor is logged and skipped: it never blocks text
  extraction, message acknowledgement, or other extractors.
- Re-queueing a capture re-runs its extractors; results upsert
  idempotently per pair.
- A scrap detail page lists every currently matching enabled extractor.
  Stored results can be copied or downloaded as JSON; a missing result is
  shown as pending and must be produced through durable requeue.
- Editing a rule updates it in place; each stored result carries the
  SHA-256 `rule_hash` of the rule text that produced it, so provenance
  survives edits.

## HXL in one page

```text
extract "estadao.article" {
  base "https://www.estadao.com.br/"

  field title  = $("h1") | text | collapse | required
  field url    = $("meta[property='og:url']") | attr("content")
  field body   = $("div.news-body p") | reject("p.ads-placeholder-label")
               | text | collapse | nonempty | all | join("\n\n") | required

  block byline = $("div.authors a") {
    field name    = @self | text | collapse
    field profile = @self | attr("href") | absolute
  }

  keep title matches ".{4,}"
  expect byline min 1 max 5
}
```

- A `field` is a pipeline: a source (`$("css")`, `@self`, `^parent`)
  piped through operators.
- A `block` emits one nested record per matched anchor node.
- `keep <field> exists|matches "re"` drops records failing the guard.
- `expect <block> min N [max M]` asserts how many records a block should
  yield (either bound alone is valid). A violation is reported as a
  **cardinality error** and never drops data — it means the rule no longer
  fits the page, not that a record is bad. Counts are taken *after*
  `keep` guards run, so they describe the rule's actual yield.
  Use `max` to catch over-matching: a selector like
  `.list:first-of-type .card` looks precise but `:first-of-type` is scoped
  per-parent, so it silently matches every sibling list on the page. Such a
  rule still emits well-formed records, which is why only a count catches it.
- Operators: `text raw html attr trim collapse absolute lower upper replace
  match default split join int all first unique required optional
  closest parent select reject has nonempty`.
- `text` renders a node as prose: descendant text joined with a single space
  and the ends stripped. `raw` is its verbatim counterpart — descendant text
  concatenated with **no separator and no strip**. Prefer `raw` for source
  code: syntax highlighters emit one element per token, so `text` invents a
  space inside every identifier and discards indentation. Highlighters that
  also drop the newline between lines (rendering each as its own element)
  need the lines selected and rejoined explicitly:

  ```text
  field source = @self | select("code > span") | raw | all | join("\n")
  ```
- `default("v")` is a fallback for **any** absent value: an empty selection,
  an empty string, or a `None` produced upstream by an `attr`/`match`/`int`
  miss. It never shadows a value that was genuinely extracted.
- `attr("name")` always yields a scalar string when present. HTML attributes
  that BeautifulSoup models as token lists, such as `class`, `rel`, and
  `headers`, are normalized with one space between tokens before any later
  operator runs; rules never receive or serialize a Python list representation.
- Evaluation produces per-field **coverage diagnostics** (hits/total,
  `OK`/`WARN`/`DEAD` flags) returned by the dry-run endpoint.

## API walkthrough

Create an extractor (422 with line-level detail if the rule is invalid,
409 if the name is taken):

```bash
curl -X POST http://localhost:5006/api/extractors \
  -H 'content-type: application/json' \
  -d '{
        "name": "estadao-article",
        "scope_kind": "domain",
        "scope_value": "estadao.com.br",
        "rule_source": "extract \"a\" { field title = $(\"h1\") | text | collapse | required }"
      }'
```

Dry-run it against an existing capture — returns records **and** the
coverage report, persisting nothing:

```bash
curl -X POST 'http://localhost:5006/api/extractors/1/test?content_id=7'
```

```json
{
  "records": {"title": "Example Domain"},
  "errors": [],
  "dropped": 0,
  "rule_hash": "9f2b...",
  "coverage_report": "field coverage (hits/total):\n  [  OK] a.title ..."
}
```

Manage definitions:

```bash
curl http://localhost:5006/api/extractors            # list
curl http://localhost:5006/api/extractors/1          # read
curl -X PUT http://localhost:5006/api/extractors/1 \
  -H 'content-type: application/json' -d '{"enabled": false}'
curl -X DELETE http://localhost:5006/api/extractors/1
```

### Export and import

Move rules between instances, review them in a pull request, or restore one
after a delete. The full contract is in
[Extractor export/import](extractor-portability.md).

```bash
# one extractor, or all of them (ordered by name so exports diff cleanly)
curl -O -J http://localhost:5006/api/extractors/1/export
curl -O -J http://localhost:5006/api/extractors/export
```

An export is a valid import payload — preview with `dry_run`, then apply:

```bash
curl -X POST http://localhost:5006/api/extractors/import \
  -H 'content-type: application/json' \
  -d @scrapper-extractors-20260807.json
```

```json
{"dry_run": false, "created": 2, "replaced": 0, "skipped": 1, "total": 3,
 "items": [{"index": 0, "name": "veja-article", "action": "created", "id": 44},
           {"index": 2, "name": "folha-article", "action": "skipped", "id": 41,
            "reason": "name already exists; on_conflict=skip"}]}
```

Add `"on_conflict"` (`skip` default, `replace`, `fail`) and `"dry_run": true`
to the body to control behaviour. Validation is all-or-nothing: a bundle with
one uncompilable rule returns `422` and persists nothing, so a failed import
never leaves a half-populated set. `replace` updates in place and keeps the
extractor's `id`, so its stored results survive.

Read structured records stored by the worker for a capture:

```bash
curl 'http://localhost:5006/api/extractions?content_id=7'
```

The full request/response contract is in the generated OpenAPI document
(`/docs` on a running instance, or [docs/api/openapi.json](./api/openapi.json)).

## Admin UI

The Flask admin (default `http://localhost:5007`) manages extractors without
touching the API directly:

| Page | What it does |
| --- | --- |
| `/extractors` | List with scope, enabled state, and per-row actions |
| `/extractors/new` | Create form; failed compiles re-render with the line-annotated error and your input preserved |
| `/extractors/<id>/edit` | Edit in place; rule and scope changes re-validate before saving |
| `/extractors/<id>/toggle` · `/delete` | Enable/disable, or delete with its stored results |
| `/extractors/export` · `/extractors/<id>/export` | Download all, or one, as a portable bundle |
| `/extractors/import` | Upload a bundle: conflict policy, dry-run preview, per-item report |
| `/extractors/<id>/test` | Dry-run against any stored capture: rendered records, the coverage report (`OK`/`WARN`/`DEAD` per field), and required-field errors — nothing persisted |

The dry-run page lists recent captures so you can grab a `content_id` without
leaving the screen.

## MCP surface

Extractors are fully manageable by AI agents over
[MCP](mcp.md) — `create_extractor`, `update_extractor`, and
`delete_extractor` sit alongside the read tools (`list_extractors`,
`dry_run_extractor`, `get_extraction_results`) and the portability tools
(`export_extractor`, `export_extractors`, `import_extractors`).

This is a deliberate change of posture. Mutation was previously withheld from
MCP on the reasoning that agents consume extraction output while humans own the
rules. That boundary was not actually enforced: `import_extractors` already
created and replaced rules through a bundle, so the documented guarantee was
false. Rather than keep a boundary the code did not honour, the write surface
is now explicit and consistent across REST, admin, and MCP.

Two consequences follow, and neither is hypothetical:

- **An agent-authored rule runs automatically.** A created extractor is enabled
  immediately and executes against every future capture whose scope matches, with
  no human review step.
- **`delete_extractor` is destructive.** `extraction_results` cascades on
  extractor deletion, so removing a rule discards every structured record it ever
  produced. There is no undo; restore the rule from an export and requeue the
  affected captures to regenerate results.

The same safety properties as REST still hold: rules are compile-validated
before storage, invalid scopes are rejected, and duplicate names return a
conflict. The API and MCP surfaces are unauthenticated (matching the project's
lab posture), so treat extractor management as trusted-network functionality.

## Storage

Two PostgreSQL tables are installed by the ordered `core` migration component:
`extractors` (definitions) and `extraction_results` (one row per
capture-extractor pair, with `records`/`errors` stored as JSONB). Foreign keys
cascade rows away with their capture or extractor. Runtime services verify the
component version and never create these tables.

## Limitations

- No bulk backfill: creating an extractor does not process historical
  captures. The scrap detail page shows the missing result; requeue the
  capture to run the current matching set. This applies to imported
  extractors too — importing a bundle does not retroactively extract.
- Import always produces **enabled** extractors; the bundle format carries no
  `enabled` flag, so exporting a disabled rule and re-importing it yields an
  enabled one. See [Extractor export/import](extractor-portability.md) §1.
- HXL is deliberately not Turing-complete; there is no arbitrary code
  execution in rules.
- The API and admin surfaces are unauthenticated (matching the project's
  existing lab posture) — treat extractor management as trusted-network
  functionality.
