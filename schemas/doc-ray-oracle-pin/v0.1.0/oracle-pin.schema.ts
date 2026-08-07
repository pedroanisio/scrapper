import { z } from "zod";

// ============================================================================
// DOC-RAY ORACLE PIN — v0.1.0
// ============================================================================
//
// An **oracle pin** binds one concern in a codebase to a cited region of a
// document in a doc-ray corpus, so that a later reader can re-derive the
// recommendation instead of trusting it.
//
// Why this schema exists
// ----------------------
// Searching a large corpus for "documents that could improve codebase X"
// produces a ranked list of plausible titles. That list is not evidence. Two
// failure modes are routine and neither is visible in a title:
//
//   1. **Title match, thin content.** A document about "MCP security" whose
//      security section actually covers consuming servers in an editor, not
//      hardening a server you publish. Ranking cannot see this; only reading can.
//   2. **Confirmation search.** Querying only for gaps you already believe in
//      returns support for those beliefs and silence about everything else.
//
// The schema therefore makes three things mandatory that a bare citation omits:
//
//   * `evidence`   — verified counts and the ordinal ranges actually read, so a
//                    pin asserts "I read this", not "this ranked highly".
//   * `coverage`   — what the source does NOT cover, recorded on the pin itself.
//   * `blindSpots` — corpus-level absences, so silence is a finding rather than
//                    an omission the next reader has to rediscover.
//
// A pin is an epistemic object, not a recommendation. `recommendation` is
// optional and always subordinate to the evidence that licenses it.
//
// PALS's LAW: this schema is designed to be consumed by LLM agents, whose
// output is untrusted by default. Every field that could be hallucinated
// (counts, ordinals, verdicts) is paired with a re-derivable query, so a
// verifier can replay the search and compare. See `verification`.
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
 * How strongly the cited source supports acting on the pinned concern.
 *
 * WARNING — this grades the SOURCE, not the recommendation's importance. A
 * `reference` pin on a trivial concern outranks an `anecdotal` pin on a
 * critical one for the purpose of deciding what to believe.
 *
 * - reference   — canonical/normative treatment; the source is the standard
 * - substantive — a dedicated chapter or sustained section with worked detail
 * - illustrative— correct but incidental; an example, not a treatment
 * - anecdotal   — a passing mention; insufficient to act on alone
 * - absent      — searched and NOT found; the pin records a corpus blind spot
 */
export const OracleStrengthEnum = z
  .enum(["reference", "substantive", "illustrative", "anecdotal", "absent"])
  .meta({ description: "Evidential strength of the cited source for this concern." });

/**
 * What the pin licenses the reader to do. Deliberately distinct from strength:
 * a `reference`-strength source may still only license `contextualize` if the
 * codebase constraint (e.g. a forbidden dependency) blocks adoption.
 */
export const PinDispositionEnum = z
  .enum(["adopt", "adapt", "contextualize", "contradict", "monitor", "reject"])
  .meta({
    description:
      "adopt — apply as written; adapt — apply with stated modification; " +
      "contextualize — background only; contradict — source disagrees with " +
      "current design and that disagreement is the finding; monitor — revisit " +
      "when a condition changes; reject — evaluated and deliberately not applied.",
  });

/**
 * How the pin's evidence was obtained. Anything other than `read` means the
 * claim rests on ranking or metadata, which the header warns against.
 */
export const EvidenceMethodEnum = z
  .enum(["read", "phrase_search", "substring_search", "term_frequency", "outline", "rank_only"])
  .meta({ description: "The doc-ray operation that produced this pin's evidence." });

/** Confidence that the pin's mapping (concern ↔ source) is correct. */
export const ConfidenceEnum = z
  .enum(["high", "medium", "low"])
  .meta({ description: "Confidence that this source genuinely addresses this concern." });

/** Effort to act, per CLAUDE.md: complexity, never time estimates. */
export const ComplexityEnum = z
  .enum(["XS", "S", "M", "L", "XL"])
  .meta({ description: "Complexity class per CLAUDE.md — never a time estimate." });

// ── Evidence ────────────────────────────────────────────────────────────────

/**
 * A single citable region of a document, with the query that surfaced it.
 *
 * `ordinalStart`/`ordinalEnd` are doc-ray citation handles: a verifier passes
 * them straight back to read_document_sentences and sees the same text.
 */
export const CitationSchema = z
  .object({
    ordinalStart: Ordinal,
    ordinalEnd: Ordinal.optional().meta({
      description: "Omit for a single-sentence citation.",
    }),
    quote: LongText.optional().meta({
      description:
        "Verbatim excerpt. Optional because the ordinal is the authoritative " +
        "handle; a quote is a convenience that can drift from the source.",
    }),
    supports: ShortText.meta({
      description: "The specific claim this citation licenses.",
    }),
  })
  .strict()
  .refine((c) => c.ordinalEnd === undefined || c.ordinalEnd >= c.ordinalStart, {
    message: "ordinalEnd must be >= ordinalStart.",
    path: ["ordinalEnd"],
  })
  .meta({ description: "One cited region backing one claim." });

/**
 * Reproducible provenance for a pin's evidence.
 *
 * `verifiedOccurrences` must come from doc-ray's verified counts
 * (occurrenceSentences under surface_word_v1), NOT from candidate/substring
 * counts, which include false positives. Recording the distinction is the
 * point: a candidate count dressed up as a verified one is exactly the kind
 * of plausible-but-wrong number this schema exists to catch.
 */
export const EvidenceSchema = z
  .object({
    method: z.array(EvidenceMethodEnum).min(1).meta({
      description: "Every doc-ray operation used. `rank_only` alone caps strength at `anecdotal`.",
    }),
    queries: z.array(NonEmptyString).min(1).meta({
      description: "Verbatim queries/terms used, so the search can be replayed.",
    }),
    verifiedOccurrences: z.number().int().nonnegative().optional().meta({
      description:
        "Boundary-verified occurrence count (surface_word_v1). Omit if not measured; " +
        "never populate from a candidate/substring count.",
    }),
    ordinalRangesRead: z
      .array(z.object({ from: Ordinal, to: Ordinal }).strict())
      .optional()
      .meta({ description: "Ranges actually read in full, distinguishing reading from searching." }),
    citations: z.array(CitationSchema).min(1).meta({
      description: "At least one citation — a pin without a citation is an opinion.",
    }),
  })
  .strict()
  .meta({ description: "Reproducible provenance: what was run, what was read, what was found." });

// ── Coverage ────────────────────────────────────────────────────────────────

/**
 * Scope boundaries of the cited source. `excludes` is required (min 1) by
 * deliberate design: stating what a source does NOT cover is the cheapest
 * guard against over-application, and an author who cannot name a single
 * exclusion has probably not read enough to pin it.
 */
export const CoverageSchema = z
  .object({
    includes: z.array(ShortText).min(1).meta({
      description: "Aspects of the concern the source genuinely addresses.",
    }),
    excludes: z.array(ShortText).min(1).meta({
      description:
        "Aspects it does NOT address, or addresses only for a different context. " +
        "Required — an unstated boundary is how a thin source gets over-applied.",
    }),
    staleness: ShortText.optional().meta({
      description: "Known currency risk, e.g. an API that has changed since publication.",
    }),
  })
  .strict();

// ── Target ──────────────────────────────────────────────────────────────────

/** The codebase-side anchor: what this pin is about, in the repo. */
export const TargetSchema = z
  .object({
    concern: ShortText.meta({ description: "The engineering concern, in repo terms." }),
    subsystem: ShortText.meta({ description: "Owning subsystem, e.g. src/services." }),
    paths: z.array(RepoPath).min(1).meta({
      description: "Repo-relative paths this pin bears on. Verified to exist at pinnedAt.",
    }),
    symbols: z.array(ShortText).optional().meta({
      description: "Specific functions/classes/tables, e.g. CrawlPolicy.delay_for.",
    }),
    currentBehavior: LongText.meta({
      description: "What the code does TODAY, stated so drift invalidates the pin loudly.",
    }),
    verifiedAt: ISODate.meta({
      description: "Date currentBehavior was checked against the tree.",
    }),
  })
  .strict();

// ── Recommendation ──────────────────────────────────────────────────────────

/**
 * Optional. A pin is valid with evidence alone; recommending is a separate,
 * weaker act that inherits the pin's confidence and must not exceed it.
 */
export const RecommendationSchema = z
  .object({
    action: LongText.meta({ description: "The concrete change, stated so it can be refused." }),
    complexity: ComplexityEnum,
    dependsOn: z.array(NonEmptyString).optional().meta({
      description: "Pin ids that must land first.",
    }),
    constraints: z.array(ShortText).optional().meta({
      description:
        "Repo rules that shape the action, e.g. 'no new runtime dependency', " +
        "'src/domain must not import drivers'.",
    }),
    verification: LongText.meta({
      description:
        "How to prove the change worked — a test, a command, an assertion. " +
        "Required: an unverifiable recommendation is an architectural omission (PALS's LAW).",
    }),
  })
  .strict();

// ── Pin ─────────────────────────────────────────────────────────────────────

export const OraclePinSchema = z
  .object({
    id: NonEmptyString.meta({ description: "Stable pin id, unique within the instance." }),
    target: TargetSchema,
    documentId: DocumentId,
    documentTitle: NonEmptyString.meta({
      description: "Title as doc-ray reports it — a human check that the id is right.",
    }),
    strength: OracleStrengthEnum,
    disposition: PinDispositionEnum,
    confidence: ConfidenceEnum,
    evidence: EvidenceSchema,
    coverage: CoverageSchema,
    recommendation: RecommendationSchema.optional(),
    supersedes: z.array(NonEmptyString).optional().meta({
      description: "Pin ids this replaces, including retracted earlier judgements.",
    }),
    note: LongText.optional(),
  })
  .strict()
  .superRefine((pin, ctx) => {
    // A rank-only pin has not been read; it must not claim substantive weight.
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
    // `absent` records a searched-and-not-found blind spot; recommending from
    // absence, or claiming high confidence in it, is incoherent.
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
    // Low-strength sources cannot license unmodified adoption.
    if (["anecdotal", "illustrative"].includes(pin.strength) && pin.disposition === "adopt") {
      ctx.addIssue({
        code: "custom",
        path: ["disposition"],
        message:
          "A thin source cannot license 'adopt'; use 'adapt' or 'contextualize' " +
          "and state the gap in coverage.excludes.",
      });
    }
  })
  .meta({ description: "One concern ↔ one cited source, with reproducible evidence." });

// ── Blind spots ─────────────────────────────────────────────────────────────

/**
 * A concern for which the corpus was searched and found wanting.
 *
 * Kept separate from `absent` pins: a blind spot need not name a document,
 * because the finding is that no adequate document exists.
 */
export const BlindSpotSchema = z
  .object({
    concern: ShortText,
    paths: z.array(RepoPath).optional(),
    queriesRun: z.array(NonEmptyString).min(1).meta({
      description: "Queries run before concluding absence — makes the negative reproducible.",
    }),
    strongestNearMiss: ShortText.optional().meta({
      description: "Closest thing found, and why it fails to qualify.",
    }),
    consequence: ShortText.meta({
      description: "What the team must do instead, e.g. rely on primary specs.",
    }),
  })
  .strict();

// ── Instance ────────────────────────────────────────────────────────────────

export const CorpusRefSchema = z
  .object({
    name: NonEmptyString.meta({ description: "Corpus identifier, e.g. 'doc-ray'." }),
    documentCount: z.number().int().positive().meta({
      description: "Exact document count at survey time (doc-ray reports this as `exact`).",
    }),
    surveyedAt: ISODate,
    staleFigures: z.array(ShortText).optional().meta({
      description:
        "Figures doc-ray flagged stale/debounced at survey time, so they are not " +
        "later quoted as current.",
    }),
  })
  .strict();

export const OraclePinInstanceSchema = z
  .object({
    _meta: z
      .object({
        schema: z.literal("doc-ray-oracle-pin"),
        schemaVersion: SemVer,
        schemaUri: z
          .string()
          .url()
          .meta({ description: "Canonical immutable schema URI per the xaai.ai URI policy." }),
        instanceVersion: SemVer,
        generatedBy: NonEmptyString.meta({
          description: "Model/tool that produced this instance (CLAUDE.md labelling rule).",
        }),
        date: ISODate,
        disclaimer: LongText.meta({
          description: "Epistemic caveat; required by CLAUDE.md for generated artifacts.",
        }),
      })
      .strict(),
    subject: z
      .object({
        repo: NonEmptyString,
        commit: NonEmptyString.meta({ description: "Commit/ref the pins were verified against." }),
        treeState: ShortText.optional().meta({
          description: "Working-tree caveat, e.g. concurrent multi-agent edits.",
        }),
      })
      .strict(),
    corpus: CorpusRefSchema,
    pins: z.array(OraclePinSchema).min(1),
    blindSpots: z.array(BlindSpotSchema).default([]),
    retractions: z
      .array(
        z
          .object({
            claim: ShortText.meta({ description: "The earlier claim now withdrawn." }),
            reason: ShortText,
            correctedBy: NonEmptyString.optional().meta({ description: "Pin id that supersedes it." }),
          })
          .strict(),
      )
      .default([])
      .meta({
        description:
          "Withdrawn earlier judgements. Recording them keeps the survey auditable " +
          "rather than silently self-correcting.",
      }),
  })
  .strict()
  .superRefine((inst, ctx) => {
    const ids = inst.pins.map((p) => p.id);
    const dupes = ids.filter((id, i) => ids.indexOf(id) !== i);
    if (dupes.length) {
      ctx.addIssue({
        code: "custom",
        path: ["pins"],
        message: `Duplicate pin ids: ${[...new Set(dupes)].join(", ")}`,
      });
    }
    const known = new Set(ids);
    inst.pins.forEach((pin, i) => {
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
  })
  .meta({
    description:
      "A dated, reproducible mapping from one codebase's concerns to a doc-ray corpus, " +
      "including what the corpus does not cover.",
  });

export type OraclePin = z.infer<typeof OraclePinSchema>;
export type OraclePinInstance = z.infer<typeof OraclePinInstanceSchema>;
export type BlindSpot = z.infer<typeof BlindSpotSchema>;
