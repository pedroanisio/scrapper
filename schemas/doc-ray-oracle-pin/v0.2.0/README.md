---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 (1M context) via Claude Code"
  date: "2026-08-07"
status: "proposed"
supersedes: "v0.1.0"
---

# doc-ray Oracle Pin — v0.2.0

## Disclaimer

This work is subject to the methodological caveats and commitments described in [@DISCLAIMER.md](../../../DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

← Back to [README.md](../../../README.md) · Previous version: [v0.1.0](../v0.1.0/README.md)

---

## What changed from v0.1.0 — documents are pinned first

**This is a breaking change.** v0.1.0 pinned only concern→document *edges*. A
document existed as two loose fields (`documentId`, `documentTitle`) repeated on
every pin that used it, so a document was never pinned in its own right.

Three defects followed, all observed in the v0.1.0 instance of this repo:

| Defect | Consequence | v0.2.0 fix |
|---|---|---|
| Identity re-asserted, never established | A hallucinated UUID validated cleanly; nothing recorded whether an id had been confirmed | `documentPins[]` with required `identityVerification`; `asserted` is refused outright |
| Document facts had nowhere to live | Ordinals could not be bounds-checked; edition risk unrecordable | `corpusFacts` copied verbatim from `get_document`; every citation validated against `sentenceCount` |
| Load-bearing sources hid in prose | The SKIP LOCKED remedy lived in a free-text `note`, invisible to validation | Any cited document must be a document pin; refs are checked |

```
documentPins[]  ← corpus-facing: this document exists, was verified, here is what it is
      ▲
      │ documentRef (validated: must resolve)
      │
pins[]          ← codebase-facing: this concern maps to that document,
                  with citations bounded by the document's real length
```

A document pin is meaningful **alone**: *"this document is in the corpus, it is
about X, we verified it on date D."* That makes `pins` optional — a survey that
pins documents before mapping any concern is valid and honest.

## Artifacts

| Artifact | Path |
|---|---|
| Schema (Zod, TypeScript) | [`oracle-pin.schema.ts`](./oracle-pin.schema.ts) |
| Instance for this repo | [`instances/scrapper.oracle-pin.v0.2.0.json`](./instances/scrapper.oracle-pin.v0.2.0.json) |
| Canonical URI | `https://xaai.ai/schemas/doc-ray-oracle-pin/0.2.0/oracle-pin.schema.json` |

Current instance: **8 document pins · 7 concern pins · 18 citations · 7 blind
spots · 4 retractions**, against commit `1056858`.

## The problem the schema solves

A ranked list of plausible titles is not evidence. Two failure modes are
routine and neither is visible in a title or a rank:

1. **Title match, thin content.** A book whose "Security aspects" section covers
   *consuming* MCP servers in an editor, not hardening a server you publish —
   and which admits it is "a bare minimum."
2. **Confirmation search.** Querying only for gaps you already believe in
   returns support for those beliefs and silence about everything else.

The schema therefore requires `evidence` (queries + ordinals actually read),
`coverage.excludes` (**minimum one entry**), and corpus-level `blindSpots`.

## Machine-checked invariants

Per PALS's LAW, every field an LLM could fabricate is constrained by a
cross-check or paired with a re-derivable query.

**Document pins**

| Invariant | Rationale |
|---|---|
| `identityVerification: "asserted"` is rejected | An unconfirmed id validates cleanly — the exact hallucination to catch |
| `documentId` unique across pins | One document, one pin; reference it from many concerns |
| `ref` unique, lowercase slug | Readable, checkable references |

**Concern pins**

| Invariant | Rationale |
|---|---|
| `documentRef` must resolve to a document pin | Pin the document first |
| Citation ordinals ≤ `sentenceCount - 1` of the referenced document | A citation outside the document cannot be replayed |
| `outline` evidence forbidden against a `mangled` document | Its headings are noise |
| `rank_only` cannot yield `reference`/`substantive` strength | Ranking is not reading |
| `absent` pins carry no recommendation, and are `monitor`/`reject` only | Cannot recommend from absence |
| `anecdotal`/`illustrative` cannot be `adopt` | A thin source cannot license unmodified adoption |
| `recommendation.verification` required | An unverifiable recommendation is an architectural omission |
| `dependsOn` must resolve; pin ids unique | No dangling ordering constraints |

**Instance**

| Invariant | Rationale |
|---|---|
| No orphan document pins | A pinned document nothing references is dead weight or a dropped finding |
| `nearMissDocumentRef` must resolve | "We looked and it was thin" should name the thing that was thin |

The orphan rule earned its place immediately: it caught a real omission while
this instance was being written. The mangled Playwright copy had been pinned as
a hazard but referenced by nothing — the rule forced it into the blind spot that
records the misjudgement it caused.

## Usage

```bash
npm install zod tsx
```

```ts
import { readFileSync } from "fs";
import { OraclePinInstanceSchema } from "./oracle-pin.schema";

const raw = JSON.parse(readFileSync("instances/scrapper.oracle-pin.v0.2.0.json", "utf8"));
const result = OraclePinInstanceSchema.safeParse(raw);
if (!result.success) {
  for (const issue of result.error.issues) console.error(issue.path.join("."), "→", issue.message);
  process.exit(1);
}
```

Validated against **Zod 4.4.3**; schema passes `tsc --strict`. No imports beyond
`zod`, so it can be copied into any repo consuming a doc-ray corpus.

### Pinning a document

1. `get_document(id)` — confirm the id resolves and copy `docType`, `status`,
   `language`, `sentenceCount`, `charCount`, `authors`, `tags` verbatim into
   `corpusFacts`. Set `identityVerification: "get_document"`.
2. `read_document_outline(id)` — judge `extractionQuality`. Noise headings mean
   `mangled`, which disables outline-based evidence for that document.
3. Write `authority` **in the document's own terms**, not this codebase's, so
   the pin stays reusable for a different repo.
4. Record `edition` / `publicationEra` / `supersededBySpec` where a reader needs
   to know when to leave the corpus for a normative spec.

### Verifying a pin

Take a citation's `documentRef` → the document pin's `documentId`, then the
`ordinalStart`/`ordinalEnd` → `read_document_sentences`. Compare against the
citation's `supports` claim. Re-run `evidence.queries` for counts.

`verifiedOccurrences` must come from doc-ray's boundary-verified count
(`occurrenceSentences` under `surface_word_v1`), never a candidate/substring
count — the latter includes false positives, and a candidate count presented as
verified is precisely the plausible-but-wrong number this schema exists to catch.

### Keeping an instance honest

`target.currentBehavior` + `target.verifiedAt` are the drift detector. A pin
whose `currentBehavior` no longer matches the tree is stale and must be
re-verified, retracted, or superseded — never quietly trusted.

Not hypothetical: `pin-robots-scheduler` supersedes a pin written one day
earlier claiming robots.txt was entirely absent. Another agent implemented
[`src/services/robots.py`](../../../src/services/robots.py) in the interim, so
the claim was narrowed to the one path still uncovered.

## Migrating from v0.1.0

1. For each distinct `documentId`, create one `documentPins[]` entry; run
   `get_document` to populate `corpusFacts`.
2. Replace each pin's `documentId`/`documentTitle` with `documentRef`.
3. Promote any document cited only in prose to a real document pin.
4. Add `nearMissDocumentRef` to blind spots whose near miss is pinned.
5. Validate — orphan and ordinal checks will surface what step 3 missed.

## Known limitations

- **One document per concern pin.** A claim corroborated by two documents needs
  two pins. Deliberate — it keeps each pin independently verifiable — but
  corroboration remains implicit rather than modelled.
- **No cross-instance identity.** Pin ids are unique within an instance only;
  tracking a concern across surveys relies on `supersedes` by convention.
- **`quote` can drift.** Ordinals are authoritative; a stored quote is not
  re-verified on load.
- **Ordinals are bounds-checked, not content-checked.** The schema proves a
  citation *could* be replayed, never that the text says what `supports` claims.
- **Strength and confidence are author judgements.** The schema constrains their
  *combinations*, not their correctness.
