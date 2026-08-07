---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 (1M context) via Claude Code"
  date: "2026-08-07"
status: "proposed"
---

# doc-ray Oracle Pin — v0.1.0

## Disclaimer

This work is subject to the methodological caveats and commitments described in [@DISCLAIMER.md](../../../DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

← Back to [README.md](../../../README.md)

---

## What this is

An **oracle pin** binds one concern in a codebase to a cited region of a
document in a [doc-ray](https://github.com/) corpus, together with the evidence
that licenses the binding and an explicit statement of what the source does
*not* cover.

An *instance* is a dated, reproducible survey: a set of pins for one repository
at one commit, plus the corpus blind spots found while surveying, plus any
earlier judgements the survey retracts.

| Artifact | Path |
|---|---|
| Schema (Zod, TypeScript) | [`oracle-pin.schema.ts`](./oracle-pin.schema.ts) |
| Instance for this repo | [`instances/scrapper.oracle-pin.v0.1.0.json`](./instances/scrapper.oracle-pin.v0.1.0.json) |
| Canonical URI | `https://xaai.ai/schemas/doc-ray-oracle-pin/0.1.0/oracle-pin.schema.json` |

---

## The problem it solves

Asking "which documents in this corpus could improve codebase X" produces a
ranked list of plausible titles. **That list is not evidence.** Two failure
modes are routine, and neither is visible in a title or a rank:

1. **Title match, thin content.** A book whose "Security aspects" section turns
   out to cover *consuming* MCP servers in an editor, not hardening a server you
   publish — and which admits it is "a bare minimum." Ranking cannot detect
   this; only reading can.
2. **Confirmation search.** Querying only for gaps you already believe in
   returns support for those beliefs and silence about everything else. The
   strongest source in this corpus surfaced only from a query unrelated to any
   gap on the list.

The schema makes three things mandatory that a bare citation omits:

- **`evidence`** — the doc-ray operations run, the queries verbatim, the ordinal
  ranges actually read, and verified (not candidate) occurrence counts. A pin
  asserts *"I read this"*, not *"this ranked highly."*
- **`coverage.excludes`** — required, minimum one entry. Naming what a source
  does not cover is the cheapest guard against over-application.
- **`blindSpots`** — corpus-level absences, recorded as findings. Silence
  becomes a result rather than an omission the next reader rediscovers.

## Design commitments

**A pin is an epistemic object, not a recommendation.** `recommendation` is
optional and subordinate; a pin with evidence and no recommendation is complete.

**Strength grades the source, not the priority.** A `reference` pin on a minor
concern outranks an `anecdotal` pin on a critical one *for deciding what to
believe*. Prioritisation is a separate judgement.

**Absence is representable.** `strength: "absent"` and the `blindSpots` array
let a survey record "searched, not found" so it is not mistaken for "not
searched."

**Retraction is first-class.** The `retractions` array keeps a survey auditable
instead of silently self-correcting between revisions.

**Machine-checked invariants.** Per PALS's LAW, every field an LLM could
fabricate is constrained or paired with a re-derivable query. The schema
enforces:

| Invariant | Rationale |
|---|---|
| `rank_only` evidence cannot yield `reference`/`substantive` strength | Ranking is not reading |
| `absent` pins carry no `recommendation` | Cannot recommend from absence |
| `absent` pins are `monitor` or `reject` only | No other disposition is coherent |
| `anecdotal`/`illustrative` cannot be `adopt` | A thin source cannot license unmodified adoption |
| `ordinalEnd >= ordinalStart` | Citation handles must be well-formed |
| `paths` repo-relative, no `..` | Pins address this repo, not the filesystem |
| `dependsOn` must resolve to a known pin id | No dangling ordering constraints |
| pin ids unique within an instance | |
| `recommendation.verification` required | An unverifiable recommendation is an architectural omission |

## Usage

```bash
npm install zod tsx
```

```ts
import { readFileSync } from "fs";
import { OraclePinInstanceSchema } from "./oracle-pin.schema";

const raw = JSON.parse(readFileSync("instances/scrapper.oracle-pin.v0.1.0.json", "utf8"));
const result = OraclePinInstanceSchema.safeParse(raw);
if (!result.success) {
  for (const issue of result.error.issues) {
    console.error(issue.path.join("."), "→", issue.message);
  }
  process.exit(1);
}
```

Validated against **Zod 4.4.3**. The schema is standalone — no imports beyond
`zod` — so it can be copied into any repo that consumes a doc-ray corpus.

### Verifying a pin

The point of the evidence block is that a reader can replay it:

1. Take `documentId` and a citation's `ordinalStart`/`ordinalEnd`.
2. Call `read_document_sentences` with that range.
3. Compare the text against the citation's `supports` claim.

For counts, re-run the `evidence.queries` through `term_frequency` or
`search_sentences`. `verifiedOccurrences` must always come from doc-ray's
boundary-verified count (`occurrenceSentences` under `surface_word_v1`), never
from a candidate/substring count — the latter includes false positives, and a
candidate count presented as verified is precisely the plausible-but-wrong
number this schema exists to catch.

### Keeping an instance honest

`target.currentBehavior` and `target.verifiedAt` are the drift detector. A pin
whose `currentBehavior` no longer matches the tree is stale and must be
re-verified, retracted, or superseded — not quietly trusted.

This is not hypothetical. In this instance, `pin-robots-scheduler` supersedes a
pin written one day earlier that claimed robots.txt was entirely absent; another
agent implemented [`src/services/robots.py`](../../../src/services/robots.py) in
the interim, and only the scheduler path remained uncovered. See `retractions`.

## Extending

Instances are versioned independently of the schema (`_meta.instanceVersion`
vs `_meta.schemaVersion`), both semver per CLAUDE.md. Schema version paths are
immutable once published, per the xaai.ai URI policy: a breaking change to the
pin shape means `v0.2.0/`, not an edit here.

## Known limitations

- **Single-corpus.** A pin names one `documentId`; a claim supported by two
  documents needs two pins. Deliberate — it keeps each pin independently
  verifiable — but it makes corroboration implicit rather than modelled.
- **No cross-instance identity.** Pin ids are unique within an instance only,
  so tracking one concern across surveys relies on `supersedes` by convention.
- **`quote` can drift.** Ordinals are authoritative; a stored quote is a
  convenience that is not re-verified on load.
- **Strength and confidence are author judgements.** The schema constrains their
  *combinations*, not their correctness.
