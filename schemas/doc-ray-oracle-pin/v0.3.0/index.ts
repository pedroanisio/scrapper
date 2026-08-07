import type { Catalogue } from "./catalogue.schema";
import type { Survey } from "./survey.schema";
import type { Rulebook } from "./rulebook.schema";

export * from "./catalogue.schema";
export * from "./survey.schema";
export * from "./rulebook.schema";

// ============================================================================
// CROSS-FILE VALIDATION
// ============================================================================
//
// Each artifact validates alone: a catalogue is self-contained, and a survey
// bounds its own ordinals using `documentSentenceCount`. That is what makes the
// split usable — a repo can validate its survey in CI without fetching a
// catalogue it does not own.
//
// Pairing them enables the checks neither can do alone: do the refs resolve,
// and has a referenced document been re-ingested since the survey was written?
// ============================================================================

export type Severity = "error" | "warning";

export interface CrossFileIssue {
  severity: Severity;
  pinId?: string;
  documentRef?: string;
  message: string;
}

/**
 * Check a survey against the catalogue it claims to reference.
 *
 * Errors are structural (a ref that does not resolve, a citation outside the
 * document). Warnings are drift signals: the survey is still internally sound,
 * but a human should re-verify before acting.
 */
export function validateAgainstCatalogue(survey: Survey, catalogue: Catalogue): CrossFileIssue[] {
  const issues: CrossFileIssue[] = [];
  const byRef = new Map(catalogue.documents.map((d) => [d.ref, d]));

  if (survey.catalogue.corpusName !== catalogue.corpus.name) {
    issues.push({
      severity: "error",
      message:
        `Survey targets corpus '${survey.catalogue.corpusName}' but this catalogue ` +
        `describes '${catalogue.corpus.name}'.`,
    });
  }

  if (survey.catalogue.version !== catalogue._meta.catalogueVersion) {
    issues.push({
      severity: "warning",
      message:
        `Survey was built against catalogue ${survey.catalogue.version}; this is ` +
        `${catalogue._meta.catalogueVersion}. Entries may have been revised — the ` +
        "per-document checks below are the authority.",
    });
  }

  const refs = new Set<string>();
  for (const pin of survey.pins) {
    refs.add(pin.documentRef);
    const doc = byRef.get(pin.documentRef);
    if (!doc) {
      issues.push({
        severity: "error",
        pinId: pin.id,
        documentRef: pin.documentRef,
        message: `documentRef '${pin.documentRef}' is not in the catalogue.`,
      });
      continue;
    }

    // Re-ingestion detector. If the document changed length, ordinals recorded
    // against the old extraction may now point at different sentences — the
    // citation could still validate numerically while citing the wrong text.
    if (doc.corpusFacts.sentenceCount !== pin.documentSentenceCount) {
      issues.push({
        severity: "error",
        pinId: pin.id,
        documentRef: pin.documentRef,
        message:
          `'${pin.documentRef}' now reports ${doc.corpusFacts.sentenceCount} sentences; ` +
          `the survey recorded ${pin.documentSentenceCount}. The document was re-ingested, ` +
          "so every ordinal cited against it must be re-verified.",
      });
    }

    if (doc.extractionQuality !== pin.extractionQualityAtSurvey) {
      issues.push({
        severity: "warning",
        pinId: pin.id,
        documentRef: pin.documentRef,
        message:
          `extractionQuality changed ('${pin.extractionQualityAtSurvey}' → ` +
          `'${doc.extractionQuality}'). Re-check whether this pin's evidence is still admissible.`,
      });
    }

    // Enforced again here because the catalogue is the authority on quality.
    if (doc.extractionQuality === "mangled" && pin.evidence.method.includes("outline")) {
      issues.push({
        severity: "error",
        pinId: pin.id,
        documentRef: pin.documentRef,
        message: `Outline evidence is inadmissible: catalogue marks '${doc.ref}' as mangled.`,
      });
    }

    if (doc.identityVerification === "asserted") {
      issues.push({
        severity: "error",
        pinId: pin.id,
        documentRef: pin.documentRef,
        message: `Catalogue entry '${doc.ref}' is unverified ('asserted'); pins on it are provisional.`,
      });
    }
  }

  for (const bs of survey.blindSpots) {
    if (bs.nearMissDocumentRef) {
      refs.add(bs.nearMissDocumentRef);
      if (!byRef.has(bs.nearMissDocumentRef)) {
        issues.push({
          severity: "error",
          documentRef: bs.nearMissDocumentRef,
          message: `nearMissDocumentRef '${bs.nearMissDocumentRef}' is not in the catalogue.`,
        });
      }
    }
  }

  // Deliberately NOT an issue: catalogue entries this survey never references.
  // That coupling is exactly what the v0.3.0 split removes — an unreferenced
  // entry is a document this repo has not needed, and other repos may.

  return issues;
}

/**
 * Check a rulebook against the catalogue that grounds its rules.
 *
 * A rule cites ordinals in a document it cannot see; the same re-ingestion
 * hazard applies as for surveys, so the ordinal bound is re-checked here.
 * Unlike a survey, a rulebook has no `commit` to go stale against — rules are
 * evaluated against the corpus, not the code.
 */
export function validateRulebookAgainstCatalogue(
  rulebook: Rulebook,
  catalogue: Catalogue,
): CrossFileIssue[] {
  const issues: CrossFileIssue[] = [];
  const byRef = new Map(catalogue.documents.map((d) => [d.ref, d]));

  if (rulebook.catalogue.corpusName !== catalogue.corpus.name) {
    issues.push({
      severity: "error",
      message:
        `Rulebook targets corpus '${rulebook.catalogue.corpusName}' but this catalogue ` +
        `describes '${catalogue.corpus.name}'.`,
    });
  }

  // Mirrors the survey check. Without it a rulebook can silently fall behind a
  // catalogue while the survey alongside it reports drift — which is exactly
  // what happened at rulebookVersion 0.1.0.
  if (rulebook.catalogue.version !== catalogue._meta.catalogueVersion) {
    issues.push({
      severity: "warning",
      message:
        `Rulebook was written against catalogue ${rulebook.catalogue.version}; this is ` +
        `${catalogue._meta.catalogueVersion}. Grounding citations may have moved — the ` +
        "per-rule ordinal checks below are the authority.",
    });
  }

  for (const rule of rulebook.rules) {
    const doc = byRef.get(rule.grounding.documentRef);
    if (!doc) {
      issues.push({
        severity: "error",
        pinId: rule.id,
        documentRef: rule.grounding.documentRef,
        message: `Rule '${rule.id}' is grounded in '${rule.grounding.documentRef}', which is not catalogued.`,
      });
      continue;
    }
    const max = doc.corpusFacts.sentenceCount - 1;
    for (const ord of rule.grounding.ordinals) {
      if (ord > max) {
        issues.push({
          severity: "error",
          pinId: rule.id,
          documentRef: doc.ref,
          message: `Rule '${rule.id}' cites ordinal ${ord}, beyond '${doc.ref}' sentenceCount-1 (${max}).`,
        });
      }
    }
    if (doc.identityVerification === "asserted") {
      issues.push({
        severity: "error",
        pinId: rule.id,
        documentRef: doc.ref,
        message: `Rule '${rule.id}' rests on unverified catalogue entry '${doc.ref}'.`,
      });
    }
    // A binding rule grounded in a superseded document is not wrong, but the
    // normative source should be consulted before the rule is relied upon.
    if ((rule.force === "MUST" || rule.force === "MUST_NOT") && doc.supersededBySpec?.length) {
      issues.push({
        severity: "warning",
        pinId: rule.id,
        documentRef: doc.ref,
        message:
          `Rule '${rule.id}' is binding but grounded in '${doc.ref}', which is superseded by ` +
          `${doc.supersededBySpec.join(", ")}. Confirm the rule still follows from the current spec.`,
      });
    }
  }
  return issues;
}

/**
 * Rules whose enforcement is nominal — nothing mechanical would catch a breach.
 *
 * Not an error: most rules in most repos are manual. Surfacing the count keeps a
 * rulebook from quietly becoming decorative.
 */
export function unenforcedRules(rulebook: Rulebook): string[] {
  return rulebook.rules
    .filter((r) => r.enforcement.kind === "manual-review" || r.enforcement.kind === "unenforced")
    .map((r) => r.id);
}

/**
 * Which pins a code change puts in doubt.
 *
 * A survey decays when the code moves, so the re-verification trigger is a path
 * intersection rather than an age. Feed it `git diff --name-only <commit>..HEAD`.
 */
export function stalePins(survey: Survey, changedPaths: readonly string[]): string[] {
  const changed = new Set(changedPaths);
  return survey.pins
    .filter((p) => p.target.paths.some((path) => changed.has(path)))
    .map((p) => p.id);
}
