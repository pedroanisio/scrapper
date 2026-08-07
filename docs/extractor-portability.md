---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 (claude-opus-5[1m]) via Claude Code"
  date: "2026-08-07"
---

# Extractor Export / Import — Specification

[← back to README](../README.md) · [Extractors](extractors.md)

Status: **implemented.** The endpoints, MCP tools, and admin pages below all
exist; `tests/test_extractor_portability.py` is the acceptance suite. Every
claim about behaviour is cited to a source file.

## Why

Extractors are authored by hand against a live capture and refined over
several dry-run cycles. Today the only copy lives in the `extractors` table
of one instance: there is no way to move a rule between dev and production,
review one in a pull request, or restore one after `DELETE /api/extractors/{id}`
(which cascades its stored results away — [extractors.md](extractors.md)
"Storage"). Export/import closes that gap and makes an extractor set a
reviewable, version-controllable artifact.

## Scope of this specification

| Concern | In scope |
| --- | --- |
| Export one extractor | yes — `GET /api/extractors/{id}/export` |
| Export all extractors | yes — `GET /api/extractors/export` |
| Import a bundle (1..N) | yes — `POST /api/extractors/import` |
| Admin UI affordances | yes — download / upload buttons |
| Stored extraction results | **no** — derived data, regenerable by requeue |
| Captures / scraps | **no** — a different subsystem |

---

## 1. File format

A single JSON object. The same envelope is returned by both export endpoints
and accepted by import, so an individual export is a valid import bundle —
the one-extractor case is a bundle of length 1, not a separate schema.

```json
{
  "format": "scrapper.extractors/v1",
  "exported_at": "2026-08-07T13:42:07Z",
  "source": "scrapper-web-1",
  "extractors": [
    {
      "name": "veja-article",
      "scope_kind": "domain",
      "scope_value": "veja.abril.com.br",
      "rule_source": "extract \"veja.article\" {\n  base \"https://veja.abril.com.br/\"\n  ...\n}"
    }
  ]
}
```

### Envelope fields

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `format` | string | yes | Format identifier **and** version. Import MUST reject any value it does not recognise (§4.1). |
| `exported_at` | RFC 3339 UTC | yes | When the file was produced. Informational; import ignores it. |
| `source` | string | no | Hostname/instance that produced the file. Informational; aids provenance when diffing two environments. |
| `extractors` | array | yes | 1..N definitions. An empty array is a valid file but a no-op import. |

### Per-extractor fields

Exactly the four fields that define an extractor's behaviour:

| Field | Type | Constraint |
| --- | --- | --- |
| `name` | string | 1..200 chars, unique within the bundle (§4.2) |
| `scope_kind` | enum | `exact` \| `domain` \| `pattern` — the three members of `ScopeKind` ([src/domain/scoping.py](../src/domain/scoping.py)) |
| `scope_value` | string | non-empty; validated per kind by `UrlScope.__post_init__` |
| `rule_source` | string | non-empty; must compile via `HxlRule` |

These mirror `ExtractorCreateRequest`
([src/api/extractor_schemas.py](../src/api/extractor_schemas.py)) exactly, so
one imported entry is precisely one create request.

### Deliberately excluded

- **`id`, `created_at`, `updated_at`** — instance-local. An id is meaningless
  on the target instance, and preserving timestamps would misrepresent when
  the row was actually written. Import assigns fresh values.
- **`enabled`** — every imported extractor lands **enabled**. Rationale: an
  import is an explicit operator action to make rules active; carrying a
  disabled flag silently produces rules that match nothing and are hard to
  diagnose. Operators disable afterwards via the existing
  `PUT /api/extractors/{id}` or the admin toggle. **This is a lossy
  round-trip**: exporting a disabled extractor and re-importing it yields an
  enabled one. Called out here because it is the one place the format is not
  faithful.
- **Extraction results** — derived from (capture, extractor); regenerable by
  requeue, and large enough to dominate the file.

---

## 2. Export

### 2.1 `GET /api/extractors/{extractor_id}/export`

Returns the envelope containing exactly one extractor.

- `200` — the bundle.
- `404` — no such extractor (`ExtractorNotFound`, already mapped in
  `run_translated` at [src/api/extractor_routes.py](../src/api/extractor_routes.py)).

Response sets:

```
Content-Type: application/json
Content-Disposition: attachment; filename="scrapper-extractor-<name>.json"
```

`<name>` is slugified (`[^a-zA-Z0-9._-]` → `-`) so a scope value or rule name
cannot inject a header or a path separator.

### 2.2 `GET /api/extractors/export`

Returns every stored extractor, enabled and disabled alike, ordered by `name`
ascending. Ordering is specified, not incidental: a stable order is what makes
two exports diffable, which is most of the point of the feature.

- `200` — the bundle; `extractors: []` when none exist (not a 404).
- Filename: `scrapper-extractors-<YYYYMMDD>.json`.

Export is read-only and never mutates state.

---

## 3. Import

### `POST /api/extractors/import`

```json
{
  "format": "scrapper.extractors/v1",
  "extractors": [ ... ],
  "on_conflict": "skip",
  "dry_run": false
}
```

`on_conflict` and `dry_run` are import-time controls. They may be sent in the
request body alongside the exported envelope — an unmodified export file is
therefore importable as-is, taking the defaults.

| Control | Values | Default | Meaning |
| --- | --- | --- | --- |
| `on_conflict` | `skip` \| `replace` \| `fail` | `skip` | What to do when `name` already exists |
| `dry_run` | bool | `false` | Validate and report; persist nothing |

### 3.1 Conflict policies

Conflict is determined **by `name`**, via the existing
`ExtractorRepository.get_by_name` ([src/domain/extraction/ports.py](../src/domain/extraction/ports.py)).
Name is the right key because it already carries a uniqueness constraint in
both adapters (`DuplicateExtractorName` is raised from
`sqlite3.IntegrityError` — [src/db/extractor_repositories.py](../src/db/extractor_repositories.py)).

| Policy | Behaviour on an existing name |
| --- | --- |
| `skip` | Leave the stored extractor untouched; report the incoming one as `skipped`. Makes re-importing your own export a safe no-op. |
| `replace` | Update the stored extractor in place (scope + rule), preserving its `id` and therefore its stored results and their FK relationships. Reports `replaced`. |
| `fail` | Abort the entire import; nothing persists. Reports `409`. |

`replace` updates in place rather than delete-then-create **specifically to
preserve `id`**: `extraction_results.extractor_id` is declared
`REFERENCES extractors(id) ON DELETE CASCADE` in both adapters
([sqlite_db.py:201](../src/db/sqlite_db.py#L201),
[postgres_db.py:101](../src/db/postgres_db.py#L101)), so a delete/create cycle
would silently destroy every stored result for that extractor. In-place update
also matches the existing edit semantics (decision dec-3,
`ExtractorDefinition.update`).

### 3.2 Atomicity — all-or-nothing

The import is a **two-phase operation**:

1. **Validate everything.** Parse the envelope, check `format`, check
   intra-bundle name uniqueness, then for each entry construct `UrlScope` and
   `HxlRule`. Both raise on invalid input (`InvalidUrlScope`, `InvalidHxlRule`)
   *before* anything is written — this is the existing
   "compile-validated at write time" invariant ([extractors.md](extractors.md)),
   applied to the whole bundle.
2. **Persist.** Only if phase 1 produced zero errors.

If any entry fails validation, the response is `422`, **nothing is persisted**,
and every error is reported with its index so a large file can be fixed in one
pass rather than one error per round-trip.

> **Implementation constraint — read this before building.**
> The current SQLite adapter commits per call: `add()` wraps its INSERT in
> `with self.connection:`, which commits on success
> ([src/db/extractor_repositories.py](../src/db/extractor_repositories.py)).
> There is no transaction spanning multiple repository calls, and
> `ExtractorRepository` exposes no transaction primitive
> ([src/domain/extraction/ports.py](../src/domain/extraction/ports.py)).
>
> Phase 1/phase 2 separation gives all-or-nothing against **validation**
> failures, which is the realistic case (a bad rule in the file). It does
> **not** protect against an infrastructure failure midway through phase 2 —
> a disk error or lost connection on entry 7 of 10 leaves 6 committed.
> Closing that hole requires widening the port with an explicit transaction
> boundary honoured by both the SQLite and PostgreSQL adapters. That is a
> real change to a shared persistence contract and is **out of scope here**;
> it is stated so the limitation is a known, decided trade-off rather than a
> surprise found in production.

### 3.3 Response

`200` on success (including an all-skipped import — nothing failed):

```json
{
  "dry_run": false,
  "created": 3,
  "replaced": 1,
  "skipped": 1,
  "total": 5,
  "items": [
    {"index": 0, "name": "veja-article",   "action": "created",  "id": 44},
    {"index": 1, "name": "veja-home",      "action": "replaced", "id": 43},
    {"index": 2, "name": "folha-article",  "action": "skipped",  "id": 41,
     "reason": "name already exists; on_conflict=skip"}
  ]
}
```

Per-item reporting is required, not decorative: with `on_conflict=skip` the
aggregate counts alone cannot tell an operator *which* rules failed to land,
which is exactly when a silent partial import becomes a debugging problem.

`dry_run: true` returns this identical shape with the actions that *would*
occur and `id: null` for prospective creates — so the operator can diff intent
against reality before committing.

---

## 4. Error contract

Reuses the status codes the extractor API already establishes
([src/api/extractor_routes.py](../src/api/extractor_routes.py)).

| Status | Condition |
| --- | --- |
| `200` | Import applied (or dry-run evaluated) |
| `400` | Malformed envelope — missing `format`, `extractors` not an array |
| `409` | `on_conflict=fail` and at least one name exists |
| `422` | Any invalid rule, scope, or duplicate name **within** the bundle |

### 4.1 Unknown format

An unrecognised `format` is rejected with `400`, never best-effort parsed:

```json
{"detail": "unsupported format 'scrapper.extractors/v2'; this instance accepts: scrapper.extractors/v1"}
```

Listing what *is* accepted turns a dead end into an actionable message.

### 4.2 Duplicate names inside one bundle

Two entries sharing a `name` is a `422`, detected in phase 1. This cannot be
resolved by `on_conflict` — that policy governs incoming-vs-stored, and the
file is self-contradictory regardless of which policy applies.

### 4.3 Invalid rule

Reported with the index and the compiler's line-level message, which
`InvalidHxlRule` already carries
([src/domain/extraction/model.py](../src/domain/extraction/model.py)):

```json
{"detail": {"errors": [
  {"index": 2, "name": "veja-home", "error": "line 7: unknown operator 'frobnicate'"}
]}}
```

---

## 5. Admin UI

Extends the existing pages ([src/admin/app.py](../src/admin/app.py)):

| Page | Addition |
| --- | --- |
| `/extractors` | "Export all" download button; "Import" file-upload form |
| `/extractors/<id>` row | Per-row "Export" download link |
| `/extractors/import` | Upload form: file picker, `on_conflict` radio, "Dry run first" checkbox |

The import page renders the §3.3 report as a table before applying, mirroring
how `/extractors/new` re-renders a failed compile with its line-annotated error
and the operator's input preserved. Dry-run-then-apply is the intended default
path through the UI.

---

## 6. Security

Import accepts a file that becomes **executable extraction logic**, so it is a
privileged operation, not a data upload.

- **HXL is not a code-execution vector.** The language is deliberately
  Turing-incomplete with no arbitrary evaluation ([extractors.md](extractors.md)
  "Limitations"), and every rule is compile-validated before storage. An
  imported rule cannot do anything a hand-authored one cannot.
- **The surface is unauthenticated**, matching the rest of the extractor API
  and the project's stated lab posture ([extractors.md](extractors.md)). Import
  meaningfully raises the stakes of that decision: it is bulk, and it can
  overwrite existing rules under `on_conflict=replace`. **Do not expose these
  endpoints outside a trusted network.** If the API is ever exposed, import
  should be the first endpoint placed behind authentication.
- **Bundle size must be bounded** to prevent a trivial memory-exhaustion DoS:
  reject payloads over a configured limit (suggested: 5 MB / 500 extractors)
  with `413` before parsing.
- **`Content-Disposition` filenames are slugified** (§2.1) so a rule name
  cannot inject header content or traverse a path.
- **A `pattern`-scope rule is a regex** evaluated against every captured URL
  (`re.search` — [src/domain/scoping.py](../src/domain/scoping.py)). A
  catastrophically backtracking pattern from an untrusted bundle is a plausible
  ReDoS vector against the worker. Reviewing pattern scopes before importing a
  bundle from an untrusted source is advised.

---

## 7. Testing requirements

Per the project's TDD standard and 90 % coverage floor
([CLAUDE.md](../CLAUDE.md)):

**Round-trip (the load-bearing property)**
- Export all → import into an empty instance → exported set is identical.
- Export one → re-import into the same instance with `skip` → no change.
- Export a *disabled* extractor → import → asserts it lands **enabled**,
  pinning the known lossy behaviour so it cannot regress silently.

**Conflict policies** — one test per policy: `skip` leaves the original
untouched; `replace` changes scope/rule **and preserves `id`**; `fail` returns
409 and persists nothing.

**Atomicity** — a bundle of 3 valid + 1 invalid rule returns 422 and leaves the
extractor count unchanged.

**Format** — unknown `format` → 400; missing `extractors` → 400; empty array →
200 no-op; duplicate names within a bundle → 422.

**Dry run** — reports the same actions as a real run and persists nothing.

**Adapter parity** — the conflict and atomicity suites must run against both
SQLite and PostgreSQL, matching how the existing repository tests are
structured (`tests/db/`).

---

## 8. Deliberately not specified

- **Merge / three-way diff.** `replace` is whole-definition. Field-level
  merging of two edited rules needs a conflict UI that does not exist.
- **Cross-version migration.** `v1` is the only format. A future `v2` needs an
  explicit upgrade path; §4.1 exists so `v1` importers reject it loudly.
- **Signing / provenance verification.** `source` is informational and
  trivially forgeable. Real supply-chain verification is a separate concern.
- **Transactional multi-write.** See the constraint box in §3.2.
