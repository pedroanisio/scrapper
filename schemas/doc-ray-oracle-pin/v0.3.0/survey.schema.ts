import { z } from "zod";
import { DocumentRef, NonEmptyString, ShortText, LongText, ISODate, SemVer } from "./catalogue.schema";

// ============================================================================
// DOC-RAY ORACLE — SURVEY (v0.3.0)
// ============================================================================
//
// The **perishable half**. A survey maps one repository's concerns to documents
// in a catalogue, at one commit, on one date.
//
// Lifecycle — this is the point of the split
// ------------------------------------------
// A survey decays when the CODE changes, not on a calendar. Every concern pin
// carries `target.paths` and `target.currentBehavior`, so the re-verification
// trigger is mechanical:
//
//     git diff --name-only <survey.subject.commit>..HEAD \
//       | grep -Ff <(jq -r '.pins[].target.paths[]' survey.json)
//
// Any hit means those pins are suspect. That is a CI check, not a chore. This
// is not hypothetical: a pin in the predecessor artifact was falsified within
// 24 hours by another agent shipping a file it claimed was absent.
//
// Cross-file integrity
// --------------------
// A survey references documents it cannot see. Three fields make that safe:
//
//   • `catalogue.ref` + `catalogue.version` — which catalogue this was built
//     against, so a stale pairing is detectable.
//   • `documentSentenceCount` on each pin — the sentenceCount the author
//     believed at survey time. A cross-file validator compares it to the
//     catalogue's current value; a mismatch means the document was re-ingested
//     and every ordinal cited against it is suspect.
//   • `extractionQualityAtSurvey` — so the "no outline evidence from a mangled
//     document" rule can be enforced without loading the catalogue.
//
// These are deliberate, checkable redundancy — not denormalisation for
// convenience. Each exists so a survey can be validated ALONE, and validated
// AGAIN more strictly when paired with its catalogue.
// ============================================================================

export const Ordinal = z.number().int().nonnegative();

export const RepoPath = z
  .string()
  .trim()
  .min(1)
  .refine((p) => !p.startsWith("/") && !p.includes(".."), {
    message: "Must be a repo-relative path with no parent traversal.",
  });

export const OracleStrengthEnum = z
  .enum(["reference", "substantive", "illustrative", "anecdotal", "absent"])
  .meta({
    description:
      "Evidential strength of the SOURCE for this concern — not the concern's " +
      "importance. Prioritisation is a separate judgement.",
  });

export const PinDispositionEnum = z
  .enum(["adopt", "adapt", "contextualize", "contradict", "monitor", "reject"])
  .meta({
    description:
      "adopt — apply as written; adapt — apply with stated modification; " +
      "contextualize — background only; contradict — the source disagrees with " +
      "current design and that disagreement is the finding; monitor — revisit " +
      "on a condition; reject — evaluated and deliberately not applied.",
  });

export const EvidenceMethodEnum = z.enum([
  "read",
  "phrase_search",
  "substring_search",
  "term_frequency",
  "outline",
  "rank_only",
]);

export const ConfidenceEnum = z.enum(["high", "medium", "low"]);
export const ComplexityEnum = z.enum(["XS", "S", "M", "L", "XL"]).meta({
  description: "Complexity class per CLAUDE.md — never a time estimate.",
});

export const CitationSchema = z
  .object({
    ordinalStart: Ordinal,
    ordinalEnd: Ordinal.optional(),
    quote: LongText.optional().meta({
      description: "Optional: the ordinal is authoritative; a quote can drift from the source.",
    }),
    supports: ShortText.meta({ description: "The specific claim this citation licenses." }),
  })
  .strict()
  .refine((c) => c.ordinalEnd === undefined || c.ordinalEnd >= c.ordinalStart, {
    message: "ordinalEnd must be >= ordinalStart.",
    path: ["ordinalEnd"],
  });

export const EvidenceSchema = z
  .object({
    method: z.array(EvidenceMethodEnum).min(1),
    queries: z.array(NonEmptyString).min(1).meta({
      description: "Verbatim queries, so the search can be replayed.",
    }),
    verifiedOccurrences: z.number().int().nonnegative().optional().meta({
      description:
        "Boundary-verified count (occurrenceSentences under surface_word_v1). " +
        "Never populate from a candidate/substring count.",
    }),
    ordinalRangesRead: z.array(z.object({ from: Ordinal, to: Ordinal }).strict()).optional(),
    citations: z.array(CitationSchema).min(1),
  })
  .strict();

export const CoverageSchema = z
  .object({
    includes: z.array(ShortText).min(1),
    excludes: z.array(ShortText).min(1).meta({
      description:
        "What the source does NOT address for this concern. Required — an unstated " +
        "boundary is how a thin source gets over-applied.",
    }),
    staleness: ShortText.optional(),
  })
  .strict();

/**
 * The repo-coupled half of a pin. This is what decays.
 */
export const TargetSchema = z
  .object({
    concern: ShortText,
    subsystem: ShortText,
    paths: z.array(RepoPath).min(1).meta({
      description: "Drives the re-verification trigger — see the module header.",
    }),
    symbols: z.array(ShortText).optional(),
    currentBehavior: LongText.meta({
      description: "What the code does TODAY, stated so drift invalidates the pin loudly.",
    }),
    verifiedAt: ISODate,
  })
  .strict();

export const RecommendationSchema = z
  .object({
    action: LongText,
    complexity: ComplexityEnum,
    dependsOn: z.array(NonEmptyString).optional(),
    constraints: z.array(ShortText).optional(),
    verification: LongText.meta({
      description:
        "How to prove the change worked. Required: an unverifiable recommendation " +
        "is an architectural omission (PALS's LAW).",
    }),
  })
  .strict();

export const ConcernPinSchema = z
  .object({
    id: NonEmptyString,
    documentRef: DocumentRef.meta({
      description: "Must resolve in the paired catalogue. Checked by validateAgainstCatalogue.",
    }),
    documentSentenceCount: z.number().int().positive().meta({
      description:
        "The catalogue's sentenceCount at survey time. Bounds this pin's ordinals " +
        "standalone, and detects re-ingestion when compared to the live catalogue.",
    }),
    extractionQualityAtSurvey: z.enum(["clean", "coarse", "mangled", "unassessed"]).meta({
      description: "Carried so the mangled-outline rule is enforceable without the catalogue.",
    }),
    target: TargetSchema,
    strength: OracleStrengthEnum,
    disposition: PinDispositionEnum,
    confidence: ConfidenceEnum,
    evidence: EvidenceSchema,
    coverage: CoverageSchema,
    recommendation: RecommendationSchema.optional(),
    supersedes: z.array(NonEmptyString).optional(),
    note: LongText.optional(),
  })
  .strict()
  .superRefine((pin, ctx) => {
    const max = pin.documentSentenceCount - 1;
    pin.evidence.citations.forEach((c, j) => {
      const hi = c.ordinalEnd ?? c.ordinalStart;
      if (hi > max) {
        ctx.addIssue({
          code: "custom",
          path: ["evidence", "citations", j],
          message: `Ordinal ${hi} exceeds documentSentenceCount-1 (${max}); it cannot be replayed.`,
        });
      }
    });
    (pin.evidence.ordinalRangesRead ?? []).forEach((r, j) => {
      if (r.to > max) {
        ctx.addIssue({
          code: "custom",
          path: ["evidence", "ordinalRangesRead", j],
          message: `Range end ${r.to} exceeds documentSentenceCount-1 (${max}).`,
        });
      }
    });
    if (pin.extractionQualityAtSurvey === "mangled" && pin.evidence.method.includes("outline")) {
      ctx.addIssue({
        code: "custom",
        path: ["evidence", "method"],
        message:
          "Outline evidence is not admissible against a 'mangled' document — its " +
          "headings are noise.",
      });
    }
    const reading = ["read", "phrase_search", "substring_search", "outline"];
    if (
      !pin.evidence.method.some((m) => reading.includes(m)) &&
      ["reference", "substantive"].includes(pin.strength)
    ) {
      ctx.addIssue({
        code: "custom",
        path: ["strength"],
        message:
          "strength 'reference'/'substantive' requires evidence beyond ranking — " +
          "read the source first.",
      });
    }
    if (pin.strength === "absent") {
      if (pin.recommendation) {
        ctx.addIssue({
          code: "custom",
          path: ["recommendation"],
          message: "An 'absent' pin records a blind spot and must not carry a recommendation.",
        });
      }
      if (pin.disposition !== "monitor" && pin.disposition !== "reject") {
        ctx.addIssue({
          code: "custom",
          path: ["disposition"],
          message: "An 'absent' pin may only be 'monitor' or 'reject'.",
        });
      }
    }
    if (["anecdotal", "illustrative"].includes(pin.strength) && pin.disposition === "adopt") {
      ctx.addIssue({
        code: "custom",
        path: ["disposition"],
        message:
          "A thin source cannot license 'adopt'; use 'adapt' or 'contextualize' and " +
          "state the gap in coverage.excludes.",
      });
    }
  });

export const BlindSpotSchema = z
  .object({
    concern: ShortText,
    paths: z.array(RepoPath).optional(),
    queriesRun: z.array(NonEmptyString).min(1).meta({
      description: "Queries run before concluding absence — makes the negative reproducible.",
    }),
    strongestNearMiss: ShortText.optional(),
    nearMissDocumentRef: DocumentRef.optional().meta({
      description: "If the near miss is catalogued, reference it by ref.",
    }),
    consequence: ShortText,
  })
  .strict();

/**
 * A survey. Short-lived, repo-specific, re-issued when the code moves.
 */
export const SurveySchema = z
  .object({
    _meta: z
      .object({
        schema: z.literal("doc-ray-oracle-survey"),
        schemaVersion: SemVer,
        schemaUri: z.string().url(),
        surveyVersion: SemVer,
        generatedBy: NonEmptyString,
        date: ISODate,
        disclaimer: LongText,
      })
      .strict(),
    /** Which catalogue this survey's refs resolve against. */
    catalogue: z
      .object({
        ref: NonEmptyString.meta({ description: "Catalogue identifier or path." }),
        version: SemVer.meta({
          description:
            "catalogueVersion this survey was built against. A newer catalogue " +
            "does not invalidate the survey, but warrants a drift check.",
        }),
        corpusName: NonEmptyString,
      })
      .strict(),
    subject: z
      .object({
        repo: NonEmptyString,
        commit: NonEmptyString.meta({
          description: "The commit pins were verified against — the re-verification baseline.",
        }),
        treeState: ShortText.optional(),
      })
      .strict(),
    pins: z.array(ConcernPinSchema).default([]),
    blindSpots: z.array(BlindSpotSchema).default([]),
    retractions: z
      .array(
        z
          .object({
            claim: ShortText,
            reason: ShortText,
            correctedBy: NonEmptyString.optional(),
          })
          .strict(),
      )
      .default([]),
  })
  .strict()
  .superRefine((s, ctx) => {
    const ids = s.pins.map((p) => p.id);
    const dup = ids.filter((v, i) => ids.indexOf(v) !== i);
    if (dup.length) {
      ctx.addIssue({
        code: "custom",
        path: ["pins"],
        message: `Duplicate pin ids: ${[...new Set(dup)].join(", ")}`,
      });
    }
    const known = new Set(ids);
    s.pins.forEach((pin, i) => {
      for (const dep of pin.recommendation?.dependsOn ?? []) {
        if (!known.has(dep)) {
          ctx.addIssue({
            code: "custom",
            path: ["pins", i, "recommendation", "dependsOn"],
            message: `dependsOn references unknown pin id '${dep}'.`,
          });
        }
      }
    });
    // Same document must not be described with two different sentence counts.
    const byRef = new Map<string, number>();
    s.pins.forEach((pin, i) => {
      const seen = byRef.get(pin.documentRef);
      if (seen !== undefined && seen !== pin.documentSentenceCount) {
        ctx.addIssue({
          code: "custom",
          path: ["pins", i, "documentSentenceCount"],
          message:
            `Pins disagree about '${pin.documentRef}' sentenceCount (${seen} vs ` +
            `${pin.documentSentenceCount}). At most one can be current.`,
        });
      } else byRef.set(pin.documentRef, pin.documentSentenceCount);
    });
  })
  .meta({
    description:
      "Perishable, repo-specific mapping of concerns to catalogued documents at one commit.",
  });

export type ConcernPin = z.infer<typeof ConcernPinSchema>;
export type BlindSpot = z.infer<typeof BlindSpotSchema>;
export type Survey = z.infer<typeof SurveySchema>;
