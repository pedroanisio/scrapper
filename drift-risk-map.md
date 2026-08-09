---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
    This report was produced by static heuristic analysis of a codebase
    snapshot. Every coupling and risk assessment is a hypothesis derived
    from file-pattern matching, structural inference, and targeted mutation
    experiments - not from formal proof. Validate all CRITICAL and HIGH
    findings manually before acting on them.
  generated_by: "Claude Opus 5 (1M context) via Claude Code"
  date: "2026-08-09"
---

# Drift-Risk Map — Scrapper

**Generated**: 2026-08-09T11:35:00Z
**Scope**: Full repository
**Commit / ref**: `79f76f9` + working tree (concurrent agents held uncommitted work during the scan; see Methodology)

> **This report supersedes the 2026-08-06 edition.** That map was written against
> `8dee815`, 45 commits ago, when SQLite was still a supported backend. Its
> findings #1, #2 and #4 (SQLite/PostgreSQL DDL parity, `IDatabase` dual-adapter
> conformance, "no migration tool") describe artifacts that **no longer exist** -
> `src/db/sqlite_db.py` was deleted and a versioned migration ladder was added.
> Those rows are obsolete, not resolved-by-guard, and are not carried forward.

## P1 remediation status — all four HIGH findings closed (2026-08-09)

The findings below are preserved as written so the original risk assessment stays
auditable. All four were remediated the same day and verified by mutation; the
risk labels in the inventory and the SVG describe the **pre-fix baseline**, not
the current tree.

| Baseline finding | Implemented guard | Verification |
| --- | --- | --- |
| #1 backfill invariant covered only `capture_jobs` | Scans every `CREATE TABLE` in `src/db/`, parametrised per table; a new table must declare its first-version baseline or fail | `tests/db/test_schema_upgrade_parity.py` — the mutation that previously left 1539 tests green now names the table and column |
| #2 no enumeration guard on `url_for` | Both directions enumerated: template targets and `redirect(url_for(...))` handlers against the live `app.url_map` | `tests/test_admin_templates.py::TestEveryUrlForTargetResolves` — renaming `collections_list` fails with the 3 offending templates listed |
| #3 `SELECT *` positional decoding | `_CAPTURE_COLUMNS` / `_SCRAP_COLUMNS` named projections; AST-based test forbids a star projection anywhere in `src/db/` | `tests/db/test_schema_upgrade_parity.py::test_no_adapter_query_uses_select_star` — interposing a migration ahead of `screenshot_key` now leaves every capture-decode test passing |
| #4 per-column backfill tests written by hand | Subsumed by #1: the invariant is enforced from the source text, so no per-column test is required | Same as #1 |

Net effect: **1587 → 1613 tests** (+26), coverage 95.13% → 95.14%, zero
regressions, verified in a clean worktree isolated from concurrent agents.
`test_screenshot_evidence.py::test_screenshot_key_is_the_last_capture_column` was
replaced rather than kept — its premise (a positional contract) is what #3
removed, so continuing to assert it would have re-pinned the coupling.

## P2 remediation status — all four MODERATE findings closed (2026-08-09)

| Baseline finding | Implemented guard | Verification |
| --- | --- | --- |
| #5 `CaptureState` in an unconstrained `TEXT` column | `PostgresDB._enforce_state_constraints` adds a `CHECK` per state column, generated from the enum and re-applied idempotently on every boot; covers `capture_jobs.state`, `capture_transitions.from_state`/`to_state`, `interaction_sessions.state` | `TestStateColumnsAreConstrainedByTheDatabase` — a direct SQL write of `'not_a_real_state'` now raises `CheckViolation`; adding a member to `CaptureState` widens the constraint with no DDL edit (both mutation-verified) |
| #6 ports asserted as hardcoded literals | `TestServicePortsAgreeAcrossEveryDeclaration` derives the listen side (Compose `--port`, interaction entrypoint) and the dial side (`*_SERVICE_URL`) and compares them, plus `expose` and the Dockerfile `CMD` | Three mutations each caught with precise diagnostics: listen-only change, dial-only change, entrypoint-only change |
| #7 `scraps` positional decoding | Structurally closed by the P1 named-projection work (`_SCRAP_COLUMNS`); the remaining gap — nothing tied the projection's *length* to the `ScrapRow` tuple — is now pinned | `test_scrap_projection_matches_the_scraprow_arity` — adding a 7th column to a 6-tuple projection fails |
| #8 `from_record` field mappings | `tests/test_response_field_parity.py` requires every domain-record field to be exposed, declared a documented rename, or declared withheld *with a reason*; renames and withholdings are themselves validated against reality | Adding `content_language` to `CaptureRecord` without a response mapping now fails naming the field |

Net effect: **1687 → 1720 tests** (+33), coverage 94.97% → 94.98%, zero
regressions, verified in a clean worktree isolated from concurrent agents.
`test_enum_surface_parity.py::test_state_column_has_no_database_level_constraint`
was replaced rather than kept — it existed to assert the gap was still real and
instructed its own replacement once a constraint landed.

Finding #5 is enforced at bootstrap rather than as a versioned migration on
purpose: the allowed set is derived from the Python enum, so it must be
re-evaluated whenever the enum changes rather than frozen at the ladder version
that introduced it.

**All 14 inventoried couplings are now at LOW, or closed.**

## Executive Summary

**14 couplings** inventoried across 8 of the 9 coupling domains.
**0 CRITICAL, 4 HIGH, 4 MODERATE, 6 LOW.**

**Top-3 drift vectors:**

1. **Bootstrap DDL to deployed-database backfill, for every table except
   `capture_jobs`** — `tests/db/test_schema_upgrade_parity.py:99` enforces the
   backfill invariant for `capture_jobs` alone. The other 16 tables have no such
   enforcement. **Mutation-verified**: adding an unbackfilled column to
   `crawl_jobs` leaves the full suite green.
2. **Jinja `url_for` targets to registered Flask endpoints** — 46 targets across
   18 templates, resolved by name at render time. No test enumerates them; a
   renamed endpoint is a runtime 500 on any page whose render is not asserted.
3. **`SELECT *` positional row decoding** — `_capture_from_row` decodes by integer
   index against `SELECT *`, so physical column *order* is load-bearing. Guarded
   for `capture_jobs` by a single hardcoded index assertion; nothing prevents the
   next `SELECT *` decoder from being added unguarded.

**Overall posture**: Genuinely strong, and stronger than the previous edition -
this is not flattery, it is what the mutation experiments showed. The repo has
purpose-built derivation guards that most codebases lack entirely:
`test_docs_surface_parity.py` iterates the *live* MCP tool registry and FastAPI
route table rather than hardcoded lists; `test_enum_surface_parity.py` iterates
enum members so a new member forces a documentation update;
`test_admin_api_contract.py` asserts every admin-to-API call targets a real path
with the right method; `make docs-check` regenerates `.env.example`, the README
config table and `openapi.json` and fails on drift. Config coupling - normally the
top source of silent production breakage - is effectively closed: all 46 env keys
reconcile across `Settings`, `.env.example`, and `docker-compose.yml`.

The residual risk is not in the core contracts; it is **concentrated in the
generalization of guards that already exist**. Three of the four HIGH findings are
the same structural weakness: a correct, well-reasoned guard was written for the
one table, column, or surface where a bug was actually found, and pinned by a
hardcoded name rather than by enumeration. That is precisely the failure mode
`test_enum_surface_parity.py` was written to fix - the repo already learned this
lesson in the enum domain and has not yet applied it in the schema and template
domains. Nothing here is on fire; the work is to convert per-instance guards into
per-class guards before the next table or template is added.

> A visual overview of this coupling topology is available in
> `drift-risk-map.svg` (generated alongside this report).

## Coupling Inventory

| # | Source Artifact | Dependent Artifact(s) | Coupling Mechanism | Consistency Guard | Propagation Mode | Drift Risk |
|---|---|---|---|---|---|---|
| 1 | Bootstrap DDL for the 16 non-`capture_jobs` tables (`src/db/postgres_db.py`, `crawl_repositories.py`, `collection_repositories.py`, `sitemap_repositories.py`, `schedule_repositories.py`) | Databases deployed before each column existed | manual-mirror | **CLOSED 2026-08-09**: generalized to every table, parametrised (was: NONE, `capture_jobs` only) | silent | **HIGH** (baseline) |
| 2 | Flask endpoint names (`src/admin/app.py`, `src/admin/maintenance.py`) | 46 `url_for()` targets in 18 templates under `src/admin/templates/` | manual-mirror (string lookup) | **CLOSED 2026-08-09**: `TestEveryUrlForTargetResolves` enumerates both directions (was: NONE) | runtime-error | **HIGH** (baseline) |
| 3 | `capture_jobs` column *order* (DDL + migration registration order) | `PostgresDB._capture_from_row` (`src/db/postgres_db.py:262`), 4 `SELECT *` sites | manual-mirror (positional index) | **CLOSED 2026-08-09**: named projections + AST guard forbidding `SELECT *` (was: one hardcoded index assert) | silent | **HIGH** (baseline) |
| 4 | The convention "a late column ships an `ADD COLUMN IF NOT EXISTS`" | Hand-authored per-column tests, e.g. `tests/db/test_crawl_repository.py:71` | contract-test (one instance per column) | **CLOSED 2026-08-09**: subsumed by #1's source-text invariant (was: NONE for new columns) | silent | **HIGH** (baseline) |
| 5 | `src/domain/capture_job.py` `CaptureState` | `capture_jobs.state` plain `TEXT` column (no DB enum or CHECK) | runtime-validation + **DB CHECK constraint** | **CLOSED 2026-08-09**: generated `CHECK` per state column (was: no DB-level constraint) | runtime-error | MODERATE (baseline) |
| 6 | `src/config.py` service ports | `docker-compose.yml` port maps, `Dockerfile` CMDs | manual-mirror | **CLOSED 2026-08-09**: listen/dial/expose/CMD derived and compared (was: hardcoded literals) | runtime-error | MODERATE (baseline) |
| 7 | `scraps` column order | `ScrapRow` decoding via 3 `SELECT *` sites (`postgres_db.py:1104`+) | **named projection** (was positional) | **CLOSED 2026-08-09**: `_SCRAP_COLUMNS` + arity pinned to `ScrapRow` | silent | MODERATE (baseline) |
| 8 | Domain records (`CaptureRecord`, `CrawlJob`, ...) | API response models' `from_record` (`src/api/*_schemas.py`) | manual-mirror (field-by-field) | **CLOSED 2026-08-09**: every record field must be exposed, renamed, or withheld-with-reason | silent | MODERATE (baseline) |
| 9 | `src/config.py` `Settings` (48 fields) | `.env.example` (46 keys), README config table | codegen | `make docs-check` in CI (`scripts/gen_config_docs.py --check`) | build-error | LOW |
| 10 | FastAPI app schema (`src/app.py` + 6 routers) | `docs/api/openapi.json` | codegen | `make docs-check` in CI (`scripts/gen_openapi.py --check`) | build-error | LOW |
| 11 | Live MCP tool registry (34 tools, `src/mcp_server/server.py`) | `docs/mcp.md` tool table | contract-test | `test_docs_surface_parity.py:79`, `test_deployment.py:469` (enumerated, both directions) | test-failure | LOW |
| 12 | Registered FastAPI route table | `README.md` API table, `/api/...` paths cited in `docs/*.md` | contract-test | `test_deployment.py:508`, `test_docs_surface_parity.py:121` | test-failure | LOW |
| 13 | `src/services/capture.py` `CaptureOutcome`, `CaptureState` | `README.md` outcome list | contract-test | `test_enum_surface_parity.py` (iterates enum members) | test-failure | LOW |
| 14 | Queue topic constants (`CAPTURE_QUEUE_TOPIC`, `SCRAPE_QUEUE_TOPIC`, `SITEMAP_QUEUE_TOPIC`) | 3 producers + 3 consumers across `db/` and `workers/` | shared-import | `mypy` strict + `tests/test_queue_topology.py` | type-error | LOW |

### Coupling mechanism legend

- **codegen**: Dependent is machine-generated from the source.
- **shared-import**: Dependent imports the value directly; the interpreter enforces it.
- **manual-mirror**: Dependent restates information by hand. No automated enforcement.
- **contract-test**: A dedicated test asserts agreement between source and dependent.
- **runtime-validation**: Inconsistency is caught at runtime, not at build or test time.
- **none**: No known enforcement mechanism.

### Propagation mode legend

**build-error** to **type-error** to **test-failure** to **runtime-error** to
**silent**, ordered loudest to quietest.

## CRITICAL Findings

**None.** No coupling combines a total absence of guards with fully silent
propagation *and* a present-tense defect. Findings #1, #3 and #4 propagate
silently but each has a partial guard covering the highest-traffic table, and #1
was verified to be *currently* consistent - every existing late column does ship a
backfill. The risk is prospective (the next column added), not live.

## HIGH Findings

### Finding #1: The backfill invariant is enforced for one table out of seventeen

**Source**: Bootstrap `CREATE TABLE IF NOT EXISTS` statements - `src/db/postgres_db.py` (8 tables), `src/db/crawl_repositories.py:128`, `src/db/collection_repositories.py`, `src/db/sitemap_repositories.py`, `src/db/schedule_repositories.py`
**Dependent**: Any database created before a given column was introduced
**Mechanism**: manual-mirror
**Guard**: `tests/db/test_schema_upgrade_parity.py:99` - `test_postgres_late_columns_have_add_column_backfills`. Correct and well-reasoned, but scoped by a hardcoded `_BASELINE_CAPTURE_JOB_COLUMNS` constant and a regex matching `CREATE TABLE IF NOT EXISTS capture_jobs` specifically.

**Gap**: `CREATE TABLE IF NOT EXISTS` is a no-op against an existing table. A
column added only to bootstrap DDL is therefore received by fresh databases and
never by deployed ones. The guard proves this cannot happen to `capture_jobs`; 16
other tables - including `crawl_jobs`, `refetch_schedules`, `collections`,
`sitemap_documents` - are unprotected.

**Mutation-verified**: I added `priority INTEGER NOT NULL DEFAULT 0` to the
`crawl_jobs` bootstrap DDL with no `ADD COLUMN` migration. Result: **1539 passed**,
`ruff` clean, `mypy` clean over 93 files. `test_schema_upgrade_parity.py` and
`test_crawl_repository.py` both passed (22/22). A production database would now be
missing a `NOT NULL` column that every `INSERT` in the new code expects.

The inverse mutation - *deleting* the existing `respect_robots` backfill - **was**
caught, by `tests/db/test_crawl_repository.py:71`. That is the shape of the
problem: each existing column is protected by a bespoke hand-written test, while
the *class* of error is not.

**Upgrade path (to LOW)**: Generalize the existing test. Replace the
`capture_jobs`-specific regex with an iteration over every
`CREATE TABLE IF NOT EXISTS (\w+)` across `src/db/*.py`, and assert that each
table's declared columns minus a per-table declared baseline is a subset of the
columns receiving `ADD COLUMN IF NOT EXISTS`. Hold the baselines in one dict so
adding a table forces an explicit entry. Roughly a 30-line change to a test that
already does 90% of the work.

---

### Finding #2: No enumeration guard on `url_for` endpoint names

**Source**: Flask endpoint function names in `src/admin/app.py` and `src/admin/maintenance.py:171`+ (47 registered endpoints)
**Dependent**: 46 distinct `url_for('<name>')` targets across 18 Jinja templates in `src/admin/templates/`
**Mechanism**: manual-mirror - Jinja resolves the endpoint by string at render time
**Guard**: NONE. `tests/test_admin_templates.py` has 17 tests, but all assert accessibility, copy, and layout properties. None enumerates `url_for` targets against `app.url_map`.

**How drift manifests**: Renaming a view function (or its route decorator) while
missing one template reference raises `BuildError`, producing an HTTP 500 when
that page renders. Because the coupling is a string lookup, neither `mypy` nor
`ruff` can see it. Tests exercise 24 admin GET paths against 18 templates, so
coverage is good but not total - a `url_for` inside a conditional branch, or in a
table row that a fixture never populates, is never evaluated.

I verified the current state is consistent: all 46 targets resolve against the 47
registered endpoints. This is a guard gap, not a live defect.

**Upgrade path (to LOW)**: Add one test that regex-extracts every
`url_for\(\s*'([a-z_]+)'` from `src/admin/templates/*.html`, builds the app, and
asserts the target set is a subset of `{r.endpoint for r in app.url_map.iter_rules()}`.
Roughly 10 lines, and it closes the entire class. The reverse direction (unused
endpoints) is worth reporting but not asserting.

---

### Finding #3: `SELECT *` makes column order a silent contract

**Source**: `capture_jobs` physical column order - determined by bootstrap DDL plus the *registration order* of migrations in `CORE_POSTGRES_MIGRATIONS` (`src/db/migrations.py:55`)
**Dependent**: `PostgresDB._capture_from_row` (`src/db/postgres_db.py:262`), reached from 4 `SELECT * FROM capture_jobs` sites
**Mechanism**: manual-mirror (integer index)
**Guard**: `tests/test_screenshot_evidence.py:387` asserts `columns["screenshot_key"] == 17`. Real, but pins exactly one column at one index.

**Gap**: If a future migration adds a column *before* `screenshot_key` in
registration order, that assertion fails - good. But if a migration adds a column
*after* index 17, or adds to a different `SELECT *` table, nothing checks that
`_capture_from_row`'s index map still matches. Every field after an inserted
column would decode from the wrong slot: a `TEXT` value read as a state enum, a
timestamp read as a URL. Type checking cannot see it because `row` is typed
`tuple[Any, ...]`.

Notably, every *satellite* repository already avoids this by construction -
`_CRAWL_COLUMNS`, `_SCHEDULE_COLUMNS`, `_DOCUMENT_COLUMNS`, `_EXTRACTOR_COLUMNS`
and `_RESULT_COLUMNS` are explicit column lists, with zero `SELECT *` across all
four modules. `postgres_db.py` is the sole holdout, with 7 `SELECT *` uses.

**Upgrade path (to LOW)**: Replace `SELECT *` with an explicit `_CAPTURE_COLUMNS`
constant, matching the pattern the satellite repositories already use. This
converts the coupling from positional to nominal and makes the finding structural
rather than test-dependent. A follow-up grep-based test forbidding `SELECT *` in
`src/db/` would prevent regression.

---

### Finding #4: Backfill correctness relies on remembering to write a bespoke test

**Source**: The convention "a late column ships an `ADD COLUMN IF NOT EXISTS`"
**Dependent**: Hand-authored per-column tests such as `tests/db/test_crawl_repository.py:71` (`test_existing_crawl_jobs_without_the_column_are_migrated`) and `tests/test_screenshot_evidence.py:173`
**Mechanism**: contract-test, one instance per column
**Guard**: The tests that exist are effective - I confirmed by mutation that removing the `crawl_jobs` backfill fails `test_crawl_repository.py`. The gap is that nothing requires the *next* column to get such a test.

**Gap**: This is finding #1 viewed from the test side, and it is why #1 is HIGH
rather than MODERATE. Two independent things must be remembered by a future
author: add the backfill, and add a test proving it. Neither is enforced. The
migration mechanism is also inconsistent - `schedule_repositories.py` routes
through the versioned ladder (`apply_postgres_migrations`), while
`crawl_repositories.py` executes raw `ALTER TABLE` inline at bootstrap. A
contributor has no single pattern to copy.

**Upgrade path (to MODERATE or LOW)**: Fixing #1 subsumes this - a generalized
source-text invariant removes the need for per-column tests entirely. Separately,
consolidating satellite-table migrations onto `apply_postgres_migrations` would
yield one auditable ladder instead of five ad-hoc bootstrap paths.

## MODERATE Findings (summary)

- **#5 `CaptureState` to `TEXT` column**: no DB-level enum or `CHECK`, so the
  database accepts any string. `validate_transition` guards paths that call it,
  and `test_enum_surface_parity.py` pins the transition graph to the enum.
  Residual risk is a direct SQL write bypassing the domain layer.
- **#6 Ports**: `test_deployment.py` asserts specific literals
  (`http://capture:5010`, `"5020"`). A port change updates code and compose but
  leaves the hardcoded test string stale, so the test fails loudly - this is
  self-correcting, just noisy.
- **#7 `scraps` column order**: same positional pattern as #3, but `scraps` has
  had no late columns and no backfills - its shape is baseline-stable, which
  lowers likelihood without removing the mechanism.
- **#8 `from_record` serializers**: 12 hand-written field mappings between domain
  records and API response models. A new domain field silently omitted from a
  response model is invisible, and because `openapi.json` regenerates from the
  *model*, the docs gate agrees with the bug rather than catching it.

## Methodology Notes

### What was inspected

- `src/` - all 93 modules (domain, db, api, application, services, workers, admin, mcp_server).
- `tests/` - 1574 tests. Guard tests read in full: `test_deployment.py` (33 tests),
  `test_docs_surface_parity.py`, `test_enum_surface_parity.py`,
  `test_admin_api_contract.py`, `test_queue_topology.py`,
  `db/test_schema_upgrade_parity.py`, `db/test_crawl_repository.py`.
- CI and build: `.github/workflows/ci.yml`, `Makefile`, `pyproject.toml`,
  `scripts/gen_config_docs.py`, `scripts/gen_openapi.py`.
- Infra: `docker-compose.yml`, `Dockerfile`, `docker/`, `.env.example`, `.mcp.json`.
- Docs: `README.md`, `docs/*.md` (11 files), `docs/api/openapi.json`, `CHANGELOG.md`.

### Verification performed beyond pattern matching

Three findings were tested by **mutation**, not inferred:

1. Added an unbackfilled `priority` column to the `crawl_jobs` bootstrap DDL -
   full suite green (1539 passed), `ruff` and `mypy` clean. **Confirms #1 and #4.**
2. Removed the existing `respect_robots` backfill - `test_crawl_repository.py`
   failed. **Confirms the per-column guards work, and that the gap is generality,
   not absence.**
3. Extracted all 46 template `url_for` targets and diffed them against the live
   `app.url_map` (47 endpoints) - currently consistent. **Confirms #2 is a guard
   gap, not a live defect.**

All mutations were reverted and the reverts verified with `git diff --quiet`.

Config reconciliation was computed, not eyeballed: 48 `Settings` fields against 46
`.env.example` keys against 34 compose env keys. The two unmatched fields are
`app_version` (deliberately not env-driven) and one regex artifact. Zero compose
keys are undeclared.

### What was NOT inspected

- **Runtime behavior** - no application was started, and no live database was
  migrated from an old snapshot.
- **The 2026-08-06 report's claims** were not re-verified; that report's baseline
  no longer exists.
- **`build/`, `dist/`, `.venv/`, `_ingest/`, `.repo/`** - build output and vendored content.
- **Cross-repo coupling** - MCP client consumers of `.mcp.json` live outside this repository.

### Known limitation: a moving tree

Several other agents held uncommitted work in this repository during the scan
(`src/admin/portability.py`, `src/admin/maintenance.py`, template edits). One
full-suite run showed 41 failures in `tests/test_admin_portability.py` that
resolved to 29 passed when that file ran in isolation minutes later - a transient
mid-edit state, not a finding. Mutation experiments were therefore scoped to the
specific test modules relevant to each invariant. This report reflects committed
code at `79f76f9` plus files read directly.

An earlier write of this report was overwritten by a concurrent agent (likely a
stray `git checkout`); both output files are now lock-held under the
`.agent-tasks/` protocol while being written.

### Heuristic limitations

Static analysis cannot detect couplings mediated by reflection or metaprogramming;
cannot judge semantic equivalence between two differently written definitions; and
cannot establish that a `test-failure` propagation mode is real without confirming
the test covers the relevant path. Where the propagation mode determined a risk
tier here, it was confirmed by mutation rather than assumed.
