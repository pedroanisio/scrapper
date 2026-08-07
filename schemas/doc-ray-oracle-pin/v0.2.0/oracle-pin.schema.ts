import { z } from "zod";

// ============================================================================
// DOC-RAY ORACLE PIN — v0.2.0
// ============================================================================
//
// BREAKING CHANGE FROM v0.1.0 — documents are now pinned first.
//
// v0.1.0 pinned only concern→document *edges*. A document existed solely as
// two loose fields (`documentId`, `documentTitle`) repeated on every pin that
// used it. Three defects followed, all observed in the v0.1.0 instance:
//
//   1. **Identity was re-asserted, never established.** Nothing stopped two
//      pins from carrying the same id under different titles, and nothing
//      recorded whether the id had ever been confirmed against the corpus.
//      A hallucinated UUID validated cleanly.
//   2. **Document facts had nowhere to live.** doc-ray reports authors,
//      docType, sentenceCount, tags and status per document. None were
//      modelled, so ordinals could not be bounds-checked and edition risk
//      (e.g. an Early Release) could not be recorded.
//   3. **Load-bearing sources hid in prose.** The v0.1.0 instance cited a
//      seventh document (PostgreSQL: Up and Running) for its SKIP LOCKED
//      remedy inside a free-text `note`, where no validator could see it.
//
// v0.2.0 makes the document the primary pinned entity:
//
//      documentPins[]  ← the corpus-facing assertion: this document exists,
//                        was verified, and here is what it is
//            ▲
//            │ documentRef (validated: must resolve)
//            │
//      pins[]          ← the codebase-facing assertion: this concern maps to
//                        that document, with citations bounded by its length
//
// A document pin is meaningful alone: "this document is in the corpus, it is
// about X, we verified it on date D." A concern pin without a resolvable
// document ref is now a schema error, not prose.
//
// PALS's LAW: every field an LLM could fabricate is either constrained by a
// cross-check (ordinals vs sentenceCount, refs vs document pins) or paired
// with the query needed to re-derive it.
// ============================================================================

// ── Scalars ─────────────────────────────────────────────────────────────────

export const NonEmptyString = z.string().trim().min(1).meta({
  description: "A non-empty string, trimmed of leading/trailing whitespace.",
});

export const ShortText = z.string().trim().min(1).max(300).meta({
  description: "Short free-text field (1–300 characters), trimmed.",
});

export const LongText = z.string().trim().min(1).max(10000).meta({
  description: "Long free-text field (1–10 000 characters), trimmed.",
});

export const ISODate = z.iso.date().meta({
  description: "ISO 8601 date string (e.g. 2026-08-07).",
});

export const SemVer = z
  .string()
  .regex(/^\d+\.\d+\.\d+$/, "Must be semantic version major.minor.patch")
  .meta({ description: "Semantic version, per CLAUDE.md schema conventions." });

export const DocumentId = z
  .string()
  .uuid()
  .meta({ description: "doc-ray document id (UUID), as returned by list_documents." });

export const DocumentRef = z
  .string()
  .trim()
  .regex(/^[a-z][a-z0-9-]*$/, "Must be a lowercase slug, e.g. 'http-definitive-guide'.")
  .meta({
    description:
      "Human-stable handle for a document pin. Used by concern pins instead of a " +
      "raw UUID so the instance stays readable and refs are checkable.",
  });

export const Ordinal = z.number().int().nonnegative().meta({
  description: "A doc-ray sentence ordinal — the citation handle for a claim.",
});

export const RepoPath = z
  .string()
  .trim()
  .min(1)
  .refine((p) => !p.startsWith("/") && !p.includes(".."), {
    message: "Must be a repo-relative path with no parent traversal.",
  })
  .meta({ description: "Repo-relative path, e.g. src/services/crawl_policy.py." });

// ── Enums ───────────────────────────────────────────────────────────────────

/**
 * Evidential strength of a source for a concern.
 *
 * WARNING — grades the SOURCE, not the concern's importance. A `reference` pin
 * on a minor concern outranks an `anecdotal` pin on a critical one *for
 * deciding what to believe*. Prioritisation is a separate judgement.
 */
export const OracleStrengthEnum = z
  .enum(["reference", "substantive", "illustrative", "anecdotal", "absent"])
  .meta({ description: "Evidential strength of the cited source for this concern." });

export const PinDispositionEnum = z
  .enum(["adopt", "adapt", "contextualize", "contradict", "monitor", "reject"])
  .meta({
    description:
      "adopt — apply as written; adapt — apply with stated modification; " +
      "contextualize — background only; contradict — source disagrees with " +
      "current design and that disagreement is the finding; monitor — revisit " +
      "when a condition changes; reject — evaluated and deliberately not applied.",
  });

export const EvidenceMethodEnum = z
  .enum(["read", "phrase_search", "substring_search", "term_frequency", "outline", "rank_only"])
  .meta({ description: "The doc-ray operation that produced this evidence." });

export const ConfidenceEnum = z
  .enum(["high", "medium", "low"])
  .meta({ description: "Confidence that this source genuinely addresses this concern." });

export const ComplexityEnum = z
  .enum(["XS", "S", "M", "L", "XL"])
  .meta({ description: "Complexity class per CLAUDE.md — never a time estimate." });

/**
 * How a document pin's corpus identity was established. `asserted` means the
 * id was written down but never confirmed — the v0.1.0 failure mode, now
 * explicit and downgradeable rather than invisible.
 */
export const IdentityVerificationEnum = z
  .enum(["get_document", "list_documents", "search_result", "asserted"])
  .meta({
    description:
      "How the document id was confirmed to resolve in the corpus. " +
      "`asserted` = unverified; treat any pin resting on it as provisional.",
  });

/**
 * Structural quality of the document as doc-ray extracted it. Recorded because
 * a mangled outline caused a real misjudgement in v0.1.0: a Playwright book was
 * dismissed on the strength of one badly-extracted copy.
 */
export const ExtractionQualityEnum = z
  .enum(["clean", "coarse", "mangled", "unassessed"])
  .meta({
    description:
      "clean — headings reflect real structure; coarse — uniform/heuristic split; " +
      "mangled — headings are noise, treat outline as unusable; unassessed — not checked.",
  });

// ── Document pin ────────────────────────────────────────────────────────────

/**
 * Corpus facts, copied verbatim from doc-ray's get_document.
 *
 * These are not editorial. They are the numbers a verifier compares against
 * when replaying the pin, and `sentenceCount` bounds every citation ordinal in
 * the instance.
 */
export const CorpusFactsSchema = z
  .object({
    docType: NonEmptyString.meta({ description: "e.g. epub, pdf." }),
    status: NonEmptyString.meta({ description: "doc-ray extraction status, e.g. 'extracted'." }),
    language: NonEmptyString,
    sentenceCount: z.number().int().positive().meta({
      description:
        "Total sentences. Every citation ordinal in this instance is validated " +
        "against the sentenceCount of the document it cites.",
    }),
    charCount: z.number().int().positive().optional(),
    authors: z.array(NonEmptyString).default([]).meta({
      description: "As doc-ray reports them; often empty, which is itself informative.",
    }),
    tags: z.array(NonEmptyString).default([]),
  })
  .strict()
  .meta({ description: "Verbatim corpus metadata — the replay baseline." });

/**
 * A **document pin**: the primary entity. Asserts that a document exists in the
 * corpus, records what it is, how its identity was verified, and what it is
 * authoritative about — independently of any codebase concern.
 */
export const DocumentPinSchema = z
  .object({
    ref: DocumentRef,
    documentId: DocumentId,
    title: NonEmptyString.meta({
      description: "Title exactly as doc-ray reports it — a human check on the id.",
    }),
    corpusFacts: CorpusFactsSchema,
    identityVerification: IdentityVerificationEnum,
    verifiedAt: ISODate.meta({ description: "Date identity and facts were confirmed." }),
    extractionQuality: ExtractionQualityEnum,
    authority: LongText.meta({
      description:
        "What this document is authoritative ABOUT, in its own terms — not in " +
        "terms of this codebase. Written so the pin stays useful for a different repo.",
    }),
    edition: ShortText.optional().meta({
      description: "Edition/printing, e.g. 'Fourth Edition, Early Release'.",
    }),
    publicationEra: ShortText.optional().meta({
      description:
        "Publication vintage and its currency risk, e.g. 'RFC 2616 era; superseded " +
        "by RFC 9110'. Distinct from per-pin coverage.staleness.",
    }),
    supersededBySpec: z.array(ShortText).optional().meta({
      description:
        "Normative sources that now outrank this document, so a reader knows when " +
        "to leave the corpus entirely.",
    }),
    note: LongText.optional(),
  })
  .strict()
  .superRefine((doc, ctx) => {
    // An unverified identity cannot also claim its corpus numbers are verbatim.
    if (doc.identityVerification === "asserted") {
      ctx.addIssue({
        code: "custom",
        path: ["identityVerification"],
        message:
          "Refusing an 'asserted' document pin: confirm the id with get_document " +
          "or list_documents before pinning. An unconfirmed id validates cleanly " +
          "and is exactly the hallucination this schema exists to catch.",
      });
    }
  })
  .meta({ description: "A corpus document, pinned in its own right." });

// ── Evidence ────────────────────────────────────────────────────────────────

export const CitationSchema = z
  .object({
    ordinalStart: Ordinal,
    ordinalEnd: Ordinal.optional().meta({ description: "Omit for a single-sentence citation." }),
    quote: LongText.optional().meta({
      description:
        "Verbatim excerpt. Optional: the ordinal is authoritative; a quote is a " +
        "convenience that can drift from the source.",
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
    method: z.array(EvidenceMethodEnum).min(1).meta({
      description: "Every doc-ray operation used. `rank_only` alone caps strength at `anecdotal`.",
    }),
    queries: z.array(NonEmptyString).min(1).meta({
      description: "Verbatim queries/terms, so the search can be replayed.",
    }),
    verifiedOccurrences: z.number().int().nonnegative().optional().meta({
      description:
        "Boundary-verified count (occurrenceSentences under surface_word_v1). " +
        "Never populate from a candidate/substring count.",
    }),
    ordinalRangesRead: z
      .array(z.object({ from: Ordinal, to: Ordinal }).strict())
      .optional()
      .meta({ description: "Ranges read in full, distinguishing reading from searching." }),
    citations: z.array(CitationSchema).min(1).meta({
      description: "At least one — a pin without a citation is an opinion.",
    }),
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
    staleness: ShortText.optional().meta({
      description: "Currency risk specific to THIS concern (document-wide risk lives on the document pin).",
    }),
  })
  .strict();

export const TargetSchema = z
  .object({
    concern: ShortText,
    subsystem: ShortText,
    paths: z.array(RepoPath).min(1),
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

// ── Concern pin ─────────────────────────────────────────────────────────────

/**
 * Binds one codebase concern to one already-pinned document.
 *
 * Note what is NOT here any more: `documentId` and `documentTitle`. Identity
 * lives on the document pin; this carries only a `documentRef`, validated at
 * the instance level to resolve.
 */
export const ConcernPinSchema = z
  .object({
    id: NonEmptyString,
    documentRef: DocumentRef.meta({
      description: "Must match a documentPins[].ref. Validated at instance level.",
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
    const readingMethods = ["read", "phrase_search", "substring_search", "outline"];
    const onlyRank = !pin.evidence.method.some((m) => readingMethods.includes(m));
    if (onlyRank && ["reference", "substantive"].includes(pin.strength)) {
      ctx.addIssue({
        code: "custom",
        path: ["strength"],
        message:
          "strength 'reference'/'substantive' requires evidence beyond ranking — " +
          "read the source before asserting it is a strong oracle.",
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
          "A thin source cannot license 'adopt'; use 'adapt' or 'contextualize' " +
          "and state the gap in coverage.excludes.",
      });
    }
  });

// ── Blind spots ─────────────────────────────────────────────────────────────

export const BlindSpotSchema = z
  .object({
    concern: ShortText,
    paths: z.array(RepoPath).optional(),
    queriesRun: z.array(NonEmptyString).min(1).meta({
      description: "Queries run before concluding absence — makes the negative reproducible.",
    }),
    strongestNearMiss: ShortText.optional(),
    nearMissDocumentRef: DocumentRef.optional().meta({
      description:
        "If the near miss is a pinned document, reference it — so 'we looked and it " +
        "was thin' names the thing that was thin.",
    }),
    consequence: ShortText.meta({
      description: "What the team must do instead, e.g. rely on primary specs.",
    }),
  })
  .strict();

// ── Instance ────────────────────────────────────────────────────────────────

export const CorpusRefSchema = z
  .object({
    name: NonEmptyString,
    documentCount: z.number().int().positive().meta({
      description: "Exact document count at survey time (doc-ray reports this as `exact`).",
    }),
    surveyedAt: ISODate,
    staleFigures: z.array(ShortText).optional().meta({
      description: "Figures doc-ray flagged stale/debounced, so they are not quoted as current.",
    }),
  })
  .strict();

export const OraclePinInstanceSchema = z
  .object({
    _meta: z
      .object({
        schema: z.literal("doc-ray-oracle-pin"),
        schemaVersion: SemVer,
        schemaUri: z.string().url(),
        instanceVersion: SemVer,
        generatedBy: NonEmptyString,
        date: ISODate,
        disclaimer: LongText,
      })
      .strict(),
    subject: z
      .object({
        repo: NonEmptyString,
        commit: NonEmptyString,
        treeState: ShortText.optional(),
      })
      .strict(),
    corpus: CorpusRefSchema,
    /** Documents come FIRST — they are the primary pinned entity. */
    documentPins: z.array(DocumentPinSchema).min(1).meta({
      description:
        "The corpus-facing assertions. Every concern pin and near-miss must " +
        "reference one of these by `ref`.",
    }),
    pins: z.array(ConcernPinSchema).default([]).meta({
      description:
        "Concern→document mappings. May be empty: a survey that pins documents " +
        "without yet mapping them to concerns is valid and honest.",
    }),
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
  .superRefine((inst, ctx) => {
    // — document pin integrity —
    const refs = inst.documentPins.map((d) => d.ref);
    const dupRefs = refs.filter((r, i) => refs.indexOf(r) !== i);
    if (dupRefs.length) {
      ctx.addIssue({
        code: "custom",
        path: ["documentPins"],
        message: `Duplicate document refs: ${[...new Set(dupRefs)].join(", ")}`,
      });
    }
    const ids = inst.documentPins.map((d) => d.documentId);
    const dupIds = ids.filter((v, i) => ids.indexOf(v) !== i);
    if (dupIds.length) {
      ctx.addIssue({
        code: "custom",
        path: ["documentPins"],
        message:
          `Duplicate documentIds: ${[...new Set(dupIds)].join(", ")}. ` +
          "One document, one pin — reference it from multiple concerns instead.",
      });
    }

    const byRef = new Map(inst.documentPins.map((d) => [d.ref, d]));

    // — concern pin integrity —
    const pinIds = inst.pins.map((p) => p.id);
    const dupPins = pinIds.filter((v, i) => pinIds.indexOf(v) !== i);
    if (dupPins.length) {
      ctx.addIssue({
        code: "custom",
        path: ["pins"],
        message: `Duplicate pin ids: ${[...new Set(dupPins)].join(", ")}`,
      });
    }
    const knownPins = new Set(pinIds);

    inst.pins.forEach((pin, i) => {
      const doc = byRef.get(pin.documentRef);
      if (!doc) {
        ctx.addIssue({
          code: "custom",
          path: ["pins", i, "documentRef"],
          message:
            `documentRef '${pin.documentRef}' has no document pin. ` +
            "Pin the document first.",
        });
        return;
      }
      // Ordinals must lie inside the document doc-ray actually reports.
      const max = doc.corpusFacts.sentenceCount - 1;
      pin.evidence.citations.forEach((c, j) => {
        const hi = c.ordinalEnd ?? c.ordinalStart;
        if (hi > max) {
          ctx.addIssue({
            code: "custom",
            path: ["pins", i, "evidence", "citations", j],
            message:
              `Ordinal ${hi} exceeds '${doc.ref}' sentenceCount-1 (${max}). ` +
              "A citation outside the document cannot be replayed.",
          });
        }
      });
      (pin.evidence.ordinalRangesRead ?? []).forEach((r, j) => {
        if (r.to > max) {
          ctx.addIssue({
            code: "custom",
            path: ["pins", i, "evidence", "ordinalRangesRead", j],
            message: `Range end ${r.to} exceeds '${doc.ref}' sentenceCount-1 (${max}).`,
          });
        }
      });
      // A mangled extraction cannot support outline-derived structural claims.
      if (doc.extractionQuality === "mangled" && pin.evidence.method.includes("outline")) {
        ctx.addIssue({
          code: "custom",
          path: ["pins", i, "evidence", "method"],
          message:
            `Document '${doc.ref}' has extractionQuality 'mangled'; its outline is ` +
            "noise and must not be cited as evidence.",
        });
      }
      for (const dep of pin.recommendation?.dependsOn ?? []) {
        if (!knownPins.has(dep)) {
          ctx.addIssue({
            code: "custom",
            path: ["pins", i, "recommendation", "dependsOn"],
            message: `dependsOn references unknown pin id '${dep}'.`,
          });
        }
      }
    });

    // — blind-spot near misses must reference a pinned document —
    inst.blindSpots.forEach((bs, i) => {
      if (bs.nearMissDocumentRef && !byRef.has(bs.nearMissDocumentRef)) {
        ctx.addIssue({
          code: "custom",
          path: ["blindSpots", i, "nearMissDocumentRef"],
          message: `nearMissDocumentRef '${bs.nearMissDocumentRef}' has no document pin.`,
        });
      }
    });

    // — no orphan documents —
    // A pinned document that nothing references is either dead weight or a
    // dropped finding. Surfacing it keeps the instance from silently rotting.
    const used = new Set<string>([
      ...inst.pins.map((p) => p.documentRef),
      ...inst.blindSpots.map((b) => b.nearMissDocumentRef).filter((r): r is string => !!r),
    ]);
    const orphans = refs.filter((r) => !used.has(r));
    if (orphans.length) {
      ctx.addIssue({
        code: "custom",
        path: ["documentPins"],
        message:
          `Document pins referenced by nothing: ${orphans.join(", ")}. ` +
          "Reference them from a concern pin or blind spot, or remove them.",
      });
    }
  })
  .meta({
    description:
      "A dated, reproducible survey: documents pinned first, then concern→document " +
      "mappings, corpus blind spots, and retracted judgements.",
  });

export type CorpusFacts = z.infer<typeof CorpusFactsSchema>;
export type DocumentPin = z.infer<typeof DocumentPinSchema>;
export type ConcernPin = z.infer<typeof ConcernPinSchema>;
export type BlindSpot = z.infer<typeof BlindSpotSchema>;
export type OraclePinInstance = z.infer<typeof OraclePinInstanceSchema>;
