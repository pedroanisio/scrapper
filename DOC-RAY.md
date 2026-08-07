---
document_token_budget: 600
in_href: ['REPO.md']
out_href: []
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 (1M context) via Claude Code"
  date: "2026-08-07"
---

# doc-ray oracles

This codebase is grounded in a doc-ray corpus. Three artifacts record that
grounding, in `schemas/doc-ray-oracle-pin/v0.3.0/instances/` — separate files
because they **rot at different rates**. Merged, the whole would age at the speed
of its fastest-decaying part.

| Artifact | Decays when | Re-verify when |
|---|---|---|
| `doc-ray.catalogue.json` | The corpus changes | `contentFingerprint` stops matching |
| `scrapper.survey.json` | The **code** changes | A pinned `target.path` is modified |
| `scrapper.rulebook.json` | A rule is **repealed** | Never, otherwise |

**Catalogue.** `corpusFacts` is verbatim from `get_document`, so `sentenceCount`
bounds every citation ordinal anywhere. Written in each document's *own* terms, so
one catalogue serves many repos; an unreferenced entry is a document not yet
needed, not an error.

**Survey.** A pin states what the code does today plus the source bearing on it.
One was falsified within 24 hours when another agent shipped the file it claimed
was missing — expected, and `retractions[]` records it.

**Rulebook.** A survey *recommendation* is a one-time action that gets consumed
("wire X into Y"); a rule never completes ("every fetch must consult robots.txt"),
binding on code nobody has written yet. It records **obligation, never
compliance** — there is no `status` field and the schema *refuses* one.
`enforcement` names the checker, and that checker is the sole authority on whether
the rule holds now. Rules relying on `manual-review` say so.

## Verify

```bash
cd schemas/doc-ray-oracle-pin/v0.3.0/instances
npx tsx ../validate.ts doc-ray.catalogue.json scrapper.survey.json \
  --rulebook scrapper.rulebook.json

# which pins the code has outrun ('-' reads stdin; <(...) will not work)
git diff --name-only $(jq -r .subject.commit scrapper.survey.json)..HEAD |
  npx tsx ../validate.ts doc-ray.catalogue.json scrapper.survey.json --changed-paths -
```

Each artifact validates **alone** — a survey bounds its own ordinals via
`documentSentenceCount` — so CI can check one without the others. Pairing adds
ref resolution and re-ingestion detection. A staleness hit does not mean a pin is
wrong; it means nobody has re-checked it since the code moved.

Every attribution is replayable: a pin's `documentRef` → the catalogue's
`documentId`, then its ordinals → `read_document_sentences`. Ordinals are
bounds-checked, **not** content-checked — the tooling proves a citation *could* be
replayed; only a reader proves it says what was claimed.

Instance filenames carry no version (instances mutate in place; the version is in
`_meta`). Schema *directories* are immutable. Schema contract, invariants and
migration notes: `schemas/doc-ray-oracle-pin/v0.3.0/README.md`.
