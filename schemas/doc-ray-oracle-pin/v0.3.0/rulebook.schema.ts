import { z } from "zod";
import { DocumentRef, NonEmptyString, ShortText, LongText, ISODate, SemVer } from "./catalogue.schema";
import { Ordinal, RepoPath } from "./survey.schema";

// ============================================================================
// DOC-RAY ORACLE — RULEBOOK (v0.3.0)
// ============================================================================
//
// The **normative** artifact. A rulebook states standing rules this repository
// must follow, each grounded in a catalogued document.
//
// Why a third artifact — the lifetimes differ again
// -------------------------------------------------
//   catalogue  decays when the CORPUS changes          (entries revised)
//   survey     decays when the CODE changes            (pins get consumed)
//   rulebook   decays only when a rule is REPEALED     (never completes)
//
// A survey `recommendation` is a one-time action: "wire RobotsPolicy into
// scheduler_worker.py." Once done, it is spent. A rule is a standing constraint:
// "every outbound fetch must consult robots.txt." That is true before the code
// is written, true after, and true for code nobody has written yet.
//
// This repo already has rules of exactly this shape, mechanically enforced:
// tests/test_architecture.py asserts src/domain imports no frameworks. It has no
// completion state — it re-runs forever. A rulebook is the same idea, with the
// difference that each rule cites the document that justifies it.
//
// STATELESS BY DESIGN
// -------------------
// A rulebook records what MUST hold, never whether it holds today. There is no
// `status`, no `implemented`, no `compliance` field — and `.strict()` plus an
// explicit guard REFUSE them, because the obvious next edit is to bolt state
// onto a schema whose whole value is not having any.
//
// Compliance state belongs in the thing that actually knows: a test run, a CI
// job, a linter. `enforcement` names that mechanism; it does not report its
// result. A rule whose enforcement is `manual-review` is not weaker as a rule —
// it is simply a rule a machine cannot check yet.
//
// PALS's LAW: a rule an LLM cannot mechanically check is a rule that will drift.
// `enforcement` is required so that gap is always visible.
// ============================================================================

/**
 * Normative force, using RFC 2119 keywords. The repo's own schema-uri-policy.md
 * already interprets MUST/SHOULD this way, so rules read consistently with it.
 */
export const RuleForceEnum = z
  .enum(["MUST", "MUST_NOT", "SHOULD", "SHOULD_NOT", "MAY"])
  .meta({
    description:
      "RFC 2119 requirement level. MUST/MUST_NOT are non-negotiable; SHOULD/" +
      "SHOULD_NOT admit documented exceptions; MAY is explicit permission — " +
      "useful for closing a question that keeps being re-litigated.",
  });

/**
 * How a violation would be caught. Required, and deliberately blunt: most rules
 * in most repos are `manual-review`, and pretending otherwise is how a rulebook
 * becomes decorative.
 */
export const EnforcementKindEnum = z
  .enum(["test", "lint", "type-check", "ci-gate", "code-review", "manual-review", "unenforced"])
  .meta({
    description:
      "The mechanism that would catch a violation — NOT whether it currently " +
      "passes. `unenforced` is an honest admission that nothing would catch this.",
  });

/**
 * The area of the codebase a rule governs. Paths are optional because a rule may
 * legitimately govern code that does not exist yet — which is precisely when a
 * rulebook earns its keep over a survey.
 */
export const RuleScopeSchema = z
  .object({
    applies: ShortText.meta({
      description:
        "What the rule governs, in prose, e.g. 'every outbound HTTP fetch of a " +
        "user-supplied URL'. Prose, not paths, because the rule outlives any file list.",
    }),
    paths: z.array(RepoPath).optional().meta({
      description:
        "Known locations today, if any. Advisory only — unlike a survey pin, a " +
        "rule is not invalidated when these move.",
    }),
    exemptions: z.array(ShortText).optional().meta({
      description:
        "Cases the rule deliberately does NOT reach. Stating them prevents the " +
        "rule being silently narrowed later by whoever finds it inconvenient.",
    }),
  })
  .strict();

/**
 * The document that justifies the rule.
 *
 * A rule without grounding is just a preference. Requiring a `documentRef` plus
 * at least one ordinal is what makes a rulebook auditable: any reader can ask
 * "why this rule?" and replay the citation.
 */
export const GroundingSchema = z
  .object({
    documentRef: DocumentRef.meta({
      description: "Must resolve in the paired catalogue.",
    }),
    ordinals: z.array(Ordinal).min(1).meta({
      description: "Citation handles for the passage that justifies the rule.",
    }),
    rationale: LongText.meta({
      description:
        "Why the source implies this rule. The inferential step from citation to " +
        "obligation, stated so it can be disputed.",
    }),
    derivedFromPin: NonEmptyString.optional().meta({
      description:
        "Survey pin this rule was promoted from, if any. A one-time action can " +
        "generalise into a standing rule; recording that keeps the trail intact.",
    }),
  })
  .strict();

export const RuleSchema = z
  .object({
    id: NonEmptyString.meta({ description: "Stable rule id, e.g. 'rule-robots-before-fetch'." }),
    force: RuleForceEnum,
    statement: ShortText.meta({
      description:
        "The rule itself, in one sentence, phrased as an obligation on the code — " +
        "not as a task for a person. 'X must consult Y', never 'add Y to X'.",
    }),
    scope: RuleScopeSchema,
    grounding: GroundingSchema,
    enforcement: z
      .object({
        kind: EnforcementKindEnum,
        mechanism: ShortText.optional().meta({
          description:
            "The concrete checker, e.g. 'tests/test_architecture.py::test_domain_layer_imports_no_frameworks'. " +
            "Omit when kind is manual-review or unenforced.",
        }),
      })
      .strict()
      .superRefine((e, ctx) => {
        const needsMechanism = ["test", "lint", "type-check", "ci-gate"];
        if (needsMechanism.includes(e.kind) && !e.mechanism) {
          ctx.addIssue({
            code: "custom",
            path: ["mechanism"],
            message:
              `enforcement.kind '${e.kind}' claims a machine checks this rule; name it. ` +
              "An unnamed checker cannot be run, and claiming one that does not exist " +
              "is worse than admitting 'unenforced'.",
          });
        }
        if ((e.kind === "manual-review" || e.kind === "unenforced") && e.mechanism) {
          ctx.addIssue({
            code: "custom",
            path: ["mechanism"],
            message: `enforcement.kind '${e.kind}' has no mechanism by definition; remove it.`,
          });
        }
      }),
    violationLooksLike: ShortText.meta({
      description:
        "A concrete example of breaking the rule, so a reviewer can recognise one. " +
        "Required — a rule nobody can recognise being broken is unenforceable prose.",
    }),
    supersedes: z.array(NonEmptyString).optional(),
    note: LongText.optional(),
  })
  .strict()
  .superRefine((rule, ctx) => {
    // Statelessness guard. `.strict()` already rejects unknown keys, but this
    // makes the intent explicit at the point someone tries to add them.
    const banned = ["status", "implemented", "compliance", "state", "done", "satisfied"];
    for (const key of banned) {
      if (key in (rule as Record<string, unknown>)) {
        ctx.addIssue({
          code: "custom",
          path: [key],
          message:
            `'${key}' is not permitted: a rulebook states what must hold, never whether ` +
            "it holds today. Compliance state belongs to the enforcement mechanism.",
        });
      }
    }
    // A MUST that nothing would catch is the most dangerous combination in the
    // schema — it reads as binding while being pure decoration. Allowed, but the
    // note must say so, so the gap is deliberate rather than accidental.
    if ((rule.force === "MUST" || rule.force === "MUST_NOT") && rule.enforcement.kind === "unenforced" && !rule.note) {
      ctx.addIssue({
        code: "custom",
        path: ["note"],
        message:
          "A MUST/MUST_NOT rule with enforcement 'unenforced' must carry a note " +
          "acknowledging that nothing would catch a violation.",
      });
    }
  });

/**
 * A rulebook. One per repository, grounded in one catalogue.
 *
 * Long-lived like a catalogue, repo-specific like a survey — which is exactly
 * why it is neither.
 */
export const RulebookSchema = z
  .object({
    _meta: z
      .object({
        schema: z.literal("doc-ray-oracle-rulebook"),
        schemaVersion: SemVer,
        schemaUri: z.string().url(),
        rulebookVersion: SemVer.meta({
          description: "Bumped when a rule is added, amended, or repealed.",
        }),
        generatedBy: NonEmptyString,
        date: ISODate,
        disclaimer: LongText,
      })
      .strict(),
    catalogue: z
      .object({
        ref: NonEmptyString,
        version: SemVer,
        corpusName: NonEmptyString,
      })
      .strict(),
    subject: z
      .object({
        repo: NonEmptyString,
        commit: NonEmptyString.optional().meta({
          description:
            "Optional, unlike a survey: rules are not pinned to a commit. Record one " +
            "only to note when the rulebook was last reviewed.",
        }),
      })
      .strict(),
    rules: z.array(RuleSchema).min(1),
    repealed: z
      .array(
        z
          .object({
            id: NonEmptyString,
            statement: ShortText,
            reason: ShortText.meta({ description: "Why the rule no longer binds." }),
            repealedAt: ISODate,
          })
          .strict(),
      )
      .default([])
      .meta({
        description:
          "Rules that no longer bind. Kept, not deleted: a reader who finds old code " +
          "obeying a repealed rule needs to know it was once required.",
      }),
  })
  .strict()
  .superRefine((rb, ctx) => {
    const ids = rb.rules.map((r) => r.id);
    const dup = ids.filter((v, i) => ids.indexOf(v) !== i);
    if (dup.length) {
      ctx.addIssue({
        code: "custom",
        path: ["rules"],
        message: `Duplicate rule ids: ${[...new Set(dup)].join(", ")}`,
      });
    }
    const live = new Set(ids);
    const gone = new Set(rb.repealed.map((r) => r.id));
    for (const id of live) {
      if (gone.has(id)) {
        ctx.addIssue({
          code: "custom",
          path: ["repealed"],
          message: `Rule '${id}' is listed both as active and repealed.`,
        });
      }
    }
    rb.rules.forEach((rule, i) => {
      for (const sup of rule.supersedes ?? []) {
        if (live.has(sup)) {
          ctx.addIssue({
            code: "custom",
            path: ["rules", i, "supersedes"],
            message: `Rule '${rule.id}' supersedes '${sup}', which is still active. Repeal it.`,
          });
        }
      }
    });
  })
  .meta({
    description:
      "Standing normative rules for one repository, each grounded in a catalogued " +
      "document. Stateless: records obligation, never compliance.",
  });

export type Rule = z.infer<typeof RuleSchema>;
export type Rulebook = z.infer<typeof RulebookSchema>;
