---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 (1M context) via Claude Code"
  date: "2026-08-07"
status: "proposed"
supersedes: "v0.2.0"
---

# doc-ray Oracle — v0.3.0 (split: catalogue + survey)

## Disclaimer

This work is subject to the methodological caveats and commitments described in [@DISCLAIMER.md](../../../DISCLAIMER.md).
> No statement or premise not backed by a real logical definition or verifiable reference should be taken for granted.

← Back to [README.md](../../../README.md) · Previous: [v0.2.0](../v0.2.0/README.md) · [v0.1.0](../v0.1.0/README.md)

---

## What changed — one artifact became two

v0.2.0 held document pins and concern pins in one file with one lifecycle. They
have **different decay clocks**, and mixing them meant the whole artifact aged at
the rate of its fastest-rotting part.

| | Decays when | Observed on this project |
|---|---|---|
| **Catalogue** — `documents[]` | The *corpus* changes: a document is re-ingested or re-extracted | Effectively never. `sentenceCount: 6535` for HTTP is the same number next year. |
| **Survey** — `pins[]` | The *code* changes | **Falsified within 24 hours.** A pin claiming `robots.txt` was absent was superseded when another agent shipped `src/services/robots.py`. |

Worse, v0.2.0's orphan rule — *every document pin must be referenced by some
concern* — actively coupled them. Dropping a concern pressured you to drop a
perfectly good document entry. That rule is right within one file and wrong
across the split, so **it is gone**: an unreferenced catalogue entry is a
document you have not needed yet, and another repo may.

```
doc-ray.catalogue.json          durable · repo-independent · append-mostly
  documents[]                   ├─ corpusFacts (verbatim from get_document)
        ▲                       └─ authority (in the DOCUMENT's own terms)
        │ documentRef
        │ + documentSentenceCount  ← checkable redundancy
<repo>.survey.json              perishable · one repo · one commit
  pins[] · blindSpots[] · retractions[]
```

## Artifacts

| Artifact | Path |
|---|---|
| Catalogue schema | [`catalogue.schema.ts`](./catalogue.schema.ts) |
| Survey schema | [`survey.schema.ts`](./survey.schema.ts) |
| Cross-file validation | [`index.ts`](./index.ts) |
| CLI validator | [`validate.ts`](./validate.ts) |
| Catalogue instance | [`instances/doc-ray.catalogue.v0.1.0.json`](./instances/doc-ray.catalogue.v0.1.0.json) — 8 documents |
| Survey instance | [`instances/scrapper.survey.v0.1.0.json`](./instances/scrapper.survey.v0.1.0.json) — 7 pins, 7 blind spots, 4 retractions |

```bash
npx tsx validate.ts instances/doc-ray.catalogue.v0.1.0.json instances/scrapper.survey.v0.1.0.json
# catalogue OK — 8 documents, v0.1.0
# survey OK    — 7 pins, 7 blind spots, 4 retractions @ 1056858
# pairing OK   — all refs resolve, no document drift
```

## Each half validates alone

This is what makes the split usable rather than merely tidy. **A repo can
validate its survey in CI without owning the catalogue.** Ordinals are bounded
by `documentSentenceCount`, carried on each pin.

That field is deliberate, checkable redundancy — not denormalisation for
convenience. Paired with a catalogue it becomes a **re-ingestion detector**: if
doc-ray now reports a different `sentenceCount`, every ordinal cited against
that document may point at different sentences. A citation can still validate
numerically while citing the wrong text, so this is an **error**, not a warning.

| Cross-file check | Severity |
|---|---|
| `documentRef` not in catalogue | error |
| `sentenceCount` differs from survey's record (re-ingestion) | error |
| Outline evidence against a `mangled` document | error |
| Catalogue entry is `asserted` (unverified) | error |
| Corpus name mismatch | error |
| `catalogueVersion` newer than the survey's | warning |
| `extractionQuality` changed | warning |
| Catalogue entries unused by this survey | *informational* |

## When to update which

**Catalogue — rarely.** Append when you pin a new document. Revise an entry only
when `contentFingerprint` no longer matches what doc-ray reports. Bump
`catalogueVersion`; surveys keep working and the pairing check reports drift.

**Survey — when the code moves, not on a calendar.** The trigger is mechanical:

```bash
git diff --name-only $(jq -r .subject.commit survey.json)..HEAD > /tmp/changed.txt
npx tsx validate.ts catalogue.json survey.json --changed-paths /tmp/changed.txt
# STALE: 1 pin(s) touch changed paths — re-verify: pin-robots-scheduler
```

`stalePins()` is exported for use in a CI job. A hit does not mean a pin is
wrong — it means nobody has checked it since the code moved, which is the honest
state to surface.

## Writing a catalogue entry

1. `get_document(id)` — confirm the id resolves; copy `docType`, `status`,
   `language`, `sentenceCount`, `charCount`, `authors`, `tags` **verbatim**.
   Set `identityVerification: "get_document"` (`"asserted"` is refused).
2. `read_document_outline(id)` — judge `extractionQuality`. Noise headings mean
   `mangled`, which requires a `note` and disables outline evidence everywhere.
3. Write `authority` **in the document's own terms**. Mentioning a consuming
   codebase here is what makes a catalogue non-portable.
4. Set `contentFingerprint` so re-ingestion is cheap to detect.

## Migrating from v0.2.0

The v0.2.0 instance splits mechanically — no hand-transcription:

```bash
# catalogue
jq '{_meta: {...}, corpus: .corpus,
     documents: [.documentPins[] | . + {contentFingerprint: "sentences=\(.corpusFacts.sentenceCount);chars=\(.corpusFacts.charCount)"}]}' \
  v0.2.0-instance.json > catalogue.json

# survey — injects each pin's document facts from the same source
jq '([.documentPins[] | {key:.ref, value:{sc:.corpusFacts.sentenceCount, eq:.extractionQuality}}] | from_entries) as $d
    | {_meta:{...}, catalogue:{...}, subject:.subject,
       pins: [.pins[] | . + {documentSentenceCount: $d[.documentRef].sc,
                             extractionQualityAtSurvey: $d[.documentRef].eq}],
       blindSpots:.blindSpots, retractions:.retractions}' \
  v0.2.0-instance.json > survey.json
```

Then validate both. Earlier versions stay immutable per the xaai.ai URI policy.

## Known limitations

- **Two files must travel together to get full checking.** A survey alone cannot
  prove its refs resolve. Mitigated by making standalone validation genuinely
  useful, but it is a real cost of the split.
- **`documentSentenceCount` is duplicated.** Intentional — it buys standalone
  validation and re-ingestion detection — but it is state that can go stale, and
  only the pairing check catches it.
- **One document per concern pin.** Corroboration across two documents needs two
  pins; it remains implicit rather than modelled.
- **Ordinals are bounds-checked, not content-checked.** The schema proves a
  citation *could* be replayed, never that the text says what `supports` claims.
- **Catalogue versioning is manual.** Nothing forces `catalogueVersion` to bump
  when `documents[]` changes.
