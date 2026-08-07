/**
 * Validate a catalogue, a survey, and their pairing.
 *
 *   npx tsx validate.ts <catalogue.json> <survey.json> [--changed-paths <file>]
 *
 * Exit codes: 0 clean (warnings allowed) · 1 schema or cross-file error.
 *
 * The three stages are deliberately separable — a repo can run stage 2 alone in
 * CI without owning the catalogue.
 */
import { readFileSync } from "fs";
import { CatalogueSchema } from "./catalogue.schema";
import { SurveySchema } from "./survey.schema";
import { RulebookSchema } from "./rulebook.schema";
import {
  validateAgainstCatalogue,
  validateRulebookAgainstCatalogue,
  unenforcedRules,
  stalePins,
} from "./index";

// Positional args only — everything after a flag belongs to that flag.
const FLAGS = ["--rulebook", "--changed-paths"];
const argv = process.argv.slice(2);
const positional: string[] = [];
for (let i = 0; i < argv.length; i++) {
  if (FLAGS.includes(argv[i])) i++; // skip the flag's value
  else positional.push(argv[i]);
}

if (positional.length < 2) {
  console.error(
    "usage: validate.ts <catalogue.json> <survey.json> [--rulebook <file>] [--changed-paths <file>]",
  );
  process.exit(2);
}

// A shell glob that matched several files would otherwise be silently truncated
// to argv[2..3], validating against whichever sorted first. Instances are
// versioned in `_meta`, not in their filenames, so a multi-match means the caller
// has more than one catalogue or survey and must say which.
if (positional.length > 2) {
  console.error(
    `Refusing an ambiguous invocation: ${positional.length} paths given where 2 were expected.\n` +
      `  ${positional.join("\n  ")}\n` +
      "A glob matched more than one file. Name the catalogue and survey explicitly.",
  );
  process.exit(2);
}

const [cataloguePath, surveyPath] = positional;

const read = (p: string) => JSON.parse(readFileSync(p, "utf8"));
let failed = false;

// ── 1. Catalogue alone ──────────────────────────────────────────────────────
const cat = CatalogueSchema.safeParse(read(cataloguePath));
if (!cat.success) {
  failed = true;
  console.error("CATALOGUE INVALID:");
  for (const i of cat.error.issues) console.error("  ", i.path.join("."), "→", i.message);
} else {
  console.log(`catalogue OK — ${cat.data.documents.length} documents, v${cat.data._meta.catalogueVersion}`);
}

// ── 2. Survey alone (no catalogue needed) ───────────────────────────────────
const sur = SurveySchema.safeParse(read(surveyPath));
if (!sur.success) {
  failed = true;
  console.error("SURVEY INVALID:");
  for (const i of sur.error.issues) console.error("  ", i.path.join("."), "→", i.message);
} else {
  console.log(
    `survey OK    — ${sur.data.pins.length} pins, ${sur.data.blindSpots.length} blind spots, ` +
      `${sur.data.retractions.length} retractions @ ${sur.data.subject.commit}`,
  );
}

// ── 3. The pairing ──────────────────────────────────────────────────────────
if (cat.success && sur.success) {
  const issues = validateAgainstCatalogue(sur.data, cat.data);
  const errors = issues.filter((i) => i.severity === "error");
  const warnings = issues.filter((i) => i.severity === "warning");
  if (!issues.length) console.log("pairing OK   — all refs resolve, no document drift");
  for (const w of warnings) console.warn("  WARN ", w.pinId ?? w.documentRef ?? "-", "→", w.message);
  for (const e of errors) {
    failed = true;
    console.error("  ERROR", e.pinId ?? e.documentRef ?? "-", "→", e.message);
  }

  // Documents catalogued but unused by this survey — informational only.
  // Under v0.2.0 this was an error; the split makes it expected.
  const used = new Set([
    ...sur.data.pins.map((p) => p.documentRef),
    ...sur.data.blindSpots.map((b) => b.nearMissDocumentRef).filter(Boolean),
  ]);
  const unused = cat.data.documents.filter((d) => !used.has(d.ref)).map((d) => d.ref);
  if (unused.length) console.log(`  note: ${unused.length} catalogue entr(ies) unused here: ${unused.join(", ")}`);

  // ── 3b. Optional rulebook ─────────────────────────────────────────────────
  const rbFlag = process.argv.indexOf("--rulebook");
  if (rbFlag !== -1 && process.argv[rbFlag + 1]) {
    const rb = RulebookSchema.safeParse(read(process.argv[rbFlag + 1]));
    if (!rb.success) {
      failed = true;
      console.error("RULEBOOK INVALID:");
      for (const i of rb.error.issues) console.error("  ", i.path.join("."), "→", i.message);
    } else {
      console.log(
        `rulebook OK  — ${rb.data.rules.length} rules, ${rb.data.repealed.length} repealed, ` +
          `v${rb.data._meta.rulebookVersion}`,
      );
      const rIssues = validateRulebookAgainstCatalogue(rb.data, cat.data);
      for (const w of rIssues.filter((i) => i.severity === "warning")) {
        console.warn("  WARN ", w.pinId ?? "-", "→", w.message);
      }
      for (const e of rIssues.filter((i) => i.severity === "error")) {
        failed = true;
        console.error("  ERROR", e.pinId ?? "-", "→", e.message);
      }
      const soft = unenforcedRules(rb.data);
      if (soft.length) {
        console.log(
          `  note: ${soft.length}/${rb.data.rules.length} rule(s) rely on human review: ${soft.join(", ")}`,
        );
      }
    }
  }

  // ── 4. Optional staleness check ───────────────────────────────────────────
  const flag = process.argv.indexOf("--changed-paths");
  if (flag !== -1 && process.argv[flag + 1]) {
    // Accept "-" for stdin. Bash process substitution (<(...)) yields a
    // /proc/self/fd pipe that readFileSync cannot reopen (ENXIO), so a pipe into
    // `-` is the working equivalent of the obvious-looking `<(git diff ...)`.
    const src = process.argv[flag + 1];
    const raw = src === "-" ? readFileSync(0, "utf8") : readFileSync(src, "utf8");
    const changed = raw.split("\n").map((s) => s.trim()).filter(Boolean);
    const stale = stalePins(sur.data, changed);
    if (stale.length) {
      console.warn(`  STALE: ${stale.length} pin(s) touch changed paths — re-verify: ${stale.join(", ")}`);
    } else {
      console.log("  staleness OK — no pinned path was modified");
    }
  }
}

process.exit(failed ? 1 : 0);
