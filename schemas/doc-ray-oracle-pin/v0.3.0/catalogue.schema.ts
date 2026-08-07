import { z } from "zod";

// ============================================================================
// DOC-RAY ORACLE — CATALOGUE (v0.3.0)
// ============================================================================
//
// The **durable half**. A catalogue records what documents exist in a doc-ray
// corpus and what each is authoritative about — independently of any codebase.
//
// Why this is a separate artifact
// -------------------------------
// v0.2.0 held document pins and concern pins in one file with one lifecycle.
// They have different decay clocks, measured on this project:
//
//   • Document facts decay when the CORPUS changes. `sentenceCount: 6535` for
//     HTTP: The Definitive Guide is the same number next year.
//   • Concern findings decay when the CODE changes. One concern pin here was
//     falsified within 24 hours by another agent shipping a file.
//
// Worse, v0.2.0's orphan rule ("every document pin must be referenced by some
// concern") actively coupled them: dropping a concern pressured you to drop a
// perfectly good document pin. That rule is right within one file and wrong
// across the split, so it does not appear here. A catalogue entry referenced by
// nothing is not an error — it is a document you have not needed yet.
//
// Consequences of the split:
//   • One catalogue serves many repositories.
//   • `authority` MUST be written in the document's own terms, never in terms
//     of a consuming codebase, or the catalogue stops being portable.
//   • The catalogue is append-mostly. Entries are revised when doc-ray
//     re-ingests a document, which `contentFingerprint` makes detectable.
//
// PALS's LAW: every field here is copied verbatim from doc-ray's get_document
// or is an explicitly-graded judgement, so a verifier can replay it.
// ============================================================================

export const NonEmptyString = z.string().trim().min(1);
export const ShortText = z.string().trim().min(1).max(300);
export const LongText = z.string().trim().min(1).max(10000);
export const ISODate = z.iso.date();
export const SemVer = z
  .string()
  .regex(/^\d+\.\d+\.\d+$/, "Must be semantic version major.minor.patch");

export const DocumentId = z.string().uuid().meta({
  description: "doc-ray document id (UUID), as returned by list_documents.",
});

export const DocumentRef = z
  .string()
  .trim()
  .regex(/^[a-z][a-z0-9-]*$/, "Must be a lowercase slug, e.g. 'http-definitive-guide'.")
  .meta({
    description:
      "Stable human handle. Surveys reference documents by this, never by UUID, " +
      "so a survey stays readable and its refs are checkable against a catalogue.",
  });

export const IdentityVerificationEnum = z
  .enum(["get_document", "list_documents", "search_result", "asserted"])
  .meta({
    description:
      "How the document id was confirmed to resolve. `asserted` = unverified, " +
      "and is refused: an unconfirmed id validates cleanly, which is exactly the " +
      "hallucination this schema exists to catch.",
  });

export const ExtractionQualityEnum = z
  .enum(["clean", "coarse", "mangled", "unassessed"])
  .meta({
    description:
      "clean — headings reflect real structure; coarse — uniform/heuristic split; " +
      "mangled — headings are noise, outline unusable; unassessed — not checked.",
  });

/**
 * Corpus metadata, copied verbatim from get_document.
 *
 * `sentenceCount` is load-bearing beyond description: surveys validate every
 * citation ordinal against it, which is only sound because this is verbatim.
 */
export const CorpusFactsSchema = z
  .object({
    docType: NonEmptyString.meta({ description: "e.g. epub, pdf." }),
    status: NonEmptyString.meta({ description: "doc-ray extraction status, e.g. 'extracted'." }),
    language: NonEmptyString,
    sentenceCount: z.number().int().positive().meta({
      description: "Total sentences. Surveys bound their citation ordinals by this.",
    }),
    charCount: z.number().int().positive().optional(),
    authors: z.array(NonEmptyString).default([]).meta({
      description: "As doc-ray reports them; often empty, which is itself informative.",
    }),
    tags: z.array(NonEmptyString).default([]),
  })
  .strict();

/**
 * One catalogue entry: a document, pinned in its own right.
 *
 * Meaningful with no consumer: "this document is in the corpus, it is about X,
 * verified on date D."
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
    verifiedAt: ISODate,
    extractionQuality: ExtractionQualityEnum,
    authority: LongText.meta({
      description:
        "What this document is authoritative ABOUT, in ITS OWN terms. Never in " +
        "terms of a consuming codebase — that belongs in a survey, and mixing it " +
        "in is what makes a catalogue non-portable.",
    }),
    contentFingerprint: ShortText.optional().meta({
      description:
        "Cheap re-ingestion detector, e.g. 'sentences=6535;chars=1239212'. If " +
        "doc-ray later reports different figures, every ordinal cited against " +
        "this document is suspect and the entry must be re-verified.",
    }),
    edition: ShortText.optional().meta({
      description: "Edition/printing, e.g. 'Fourth Edition, Early Release'.",
    }),
    publicationEra: ShortText.optional().meta({
      description:
        "Publication vintage and currency risk, e.g. 'RFC 2616 era; superseded by " +
        "RFC 9110'. Document-wide; concern-specific staleness lives on a survey pin.",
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
    if (doc.identityVerification === "asserted") {
      ctx.addIssue({
        code: "custom",
        path: ["identityVerification"],
        message:
          "Refusing an 'asserted' catalogue entry: confirm the id with get_document " +
          "or list_documents before cataloguing it.",
      });
    }
    // A mangled extraction is a hazard record; saying nothing about why invites
    // a later reader to treat the document as simply absent from the topic.
    if (doc.extractionQuality === "mangled" && !doc.note) {
      ctx.addIssue({
        code: "custom",
        path: ["note"],
        message:
          "A 'mangled' entry must carry a note explaining what is unusable, so the " +
          "extraction defect is not mistaken for absence of the subject.",
      });
    }
  });

export const CorpusRefSchema = z
  .object({
    name: NonEmptyString.meta({ description: "Corpus identifier, e.g. 'doc-ray'." }),
    documentCount: z.number().int().positive().meta({
      description: "Exact document count when the catalogue was last revised.",
    }),
    surveyedAt: ISODate,
    staleFigures: z.array(ShortText).optional().meta({
      description: "Figures doc-ray flagged stale/debounced, so they are not quoted as current.",
    }),
  })
  .strict();

/**
 * A catalogue. Long-lived, append-mostly, shared across repositories.
 *
 * Note the deliberate absence of `subject`: a catalogue has no repository.
 */
export const CatalogueSchema = z
  .object({
    _meta: z
      .object({
        schema: z.literal("doc-ray-oracle-catalogue"),
        schemaVersion: SemVer,
        schemaUri: z.string().url(),
        catalogueVersion: SemVer.meta({
          description:
            "Bumped when entries are added or revised. Surveys record the version " +
            "they were built against, so catalogue drift is detectable.",
        }),
        generatedBy: NonEmptyString,
        date: ISODate,
        disclaimer: LongText,
      })
      .strict(),
    corpus: CorpusRefSchema,
    documents: z.array(DocumentPinSchema).min(1),
  })
  .strict()
  .superRefine((cat, ctx) => {
    const refs = cat.documents.map((d) => d.ref);
    const dupRefs = refs.filter((r, i) => refs.indexOf(r) !== i);
    if (dupRefs.length) {
      ctx.addIssue({
        code: "custom",
        path: ["documents"],
        message: `Duplicate refs: ${[...new Set(dupRefs)].join(", ")}`,
      });
    }
    const ids = cat.documents.map((d) => d.documentId);
    const dupIds = ids.filter((v, i) => ids.indexOf(v) !== i);
    if (dupIds.length) {
      ctx.addIssue({
        code: "custom",
        path: ["documents"],
        message:
          `Duplicate documentIds: ${[...new Set(dupIds)].join(", ")}. ` +
          "One document, one entry — reference it from many surveys instead.",
      });
    }
    if (cat.documents.length > cat.corpus.documentCount) {
      ctx.addIssue({
        code: "custom",
        path: ["corpus", "documentCount"],
        message:
          `Catalogue holds ${cat.documents.length} entries but the corpus reports ` +
          `${cat.corpus.documentCount} documents. One of the two figures is wrong.`,
      });
    }
    // NOTE: there is deliberately NO orphan rule here. An entry referenced by no
    // survey is a document you have not needed yet, not an error.
  })
  .meta({
    description:
      "Durable, repo-independent record of corpus documents and what each is " +
      "authoritative about.",
  });

export type CorpusFacts = z.infer<typeof CorpusFactsSchema>;
export type DocumentPin = z.infer<typeof DocumentPinSchema>;
export type Catalogue = z.infer<typeof CatalogueSchema>;
