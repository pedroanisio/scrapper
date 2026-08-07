---
document_token_budget: 300
in_href: ['CLAUDE.md']
out_href: ['DOC-RAY.md']
---

This codebase is leveraged by oracle documents (via doc-ray and document pins).

Full explanation: `DOC-RAY.md`. Schema contract:
schemas/doc-ray-oracle-pin/v0.3.0/README.md (v0.1.0–v0.2.0 superseded).

Three artifacts, three decay rates:

- **catalogue** — durable, repo-independent. Decays when the corpus changes.
- **survey** — perishable, valid at `.subject.commit`. Decays when the code changes.
- **rulebook** — standing rules. Stateless: obligation, never compliance.

Instance filenames carry no version; the version lives in `_meta`.

```bash
cd schemas/doc-ray-oracle-pin/v0.3.0/instances
npx tsx ../validate.ts doc-ray.catalogue.json scrapper.survey.json \
  --rulebook scrapper.rulebook.json

# pins the code has outrun ('-' reads stdin)
git diff --name-only $(jq -r .subject.commit scrapper.survey.json)..HEAD |
  npx tsx ../validate.ts doc-ray.catalogue.json scrapper.survey.json --changed-paths -

jq -r '.rules[]|"\(.force) \(.id) [\(.enforcement.kind)]"' scrapper.rulebook.json
jq -r '.pins[]|"\(.id) \(.strength)/\(.disposition) \(.documentRef)"' scrapper.survey.json
jq -r '.documents[]|"\(.ref) \(.title)"' doc-ray.catalogue.json
```
