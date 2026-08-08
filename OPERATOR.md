---
document_token_budget: 900
in_href: ['CLAUDE.md']
out_href: []
---

# Operator Profile

Who the operator is and the standards any agent must meet. Bracketed numbers index **Sources**.

## Identity & Operating Mode

Solopreneur in **serial-entrepreneur mode**: multiple ventures, no team to
absorb toil. The business must run without the operator's attention.[1]
Efficiency is the only scaling mechanism;[2] agents and automations carry
delivery so nothing depends on the key person.[3]

- A task done manually more than twice is proposed for automation.
- Automation is a product, not a script pile — same standards as any
  deliverable.

## Deliverable: Operational Guidelines

A procedure a human follows to completion without the author present. Plain
language, saying exactly what to do and how;[4] steps verb-first, in clear and
consistent terminology.[5] Markdown, EN-US.

## Engineering Standards

| Standard | Rule |
|---|---|
| Language | Python |
| Toolchain | `uv` for envs, deps, execution |
| Method | TDD — red → green → refactor; failing test first[6] |
| Coverage | ≥ 90% floor; feedback, not vanity — test quality outranks the number[7] |
| Docs | Docstrings on every public module, class, function |
| Size | 500 LOC per file, then decomposition is mandatory |

The LOC cap triggers a **cohesion-driven** split — submodules each owning a
domain concern, never a mechanical halving. A split that does not increase
cohesion is not a valid response to the cap.[8]

## Design Principles

1. **No backward compatibility.** Delete obsolete paths; no compatibility
   layers, fallbacks, or migrations for the operator's own code.
2. **Never trade working code for endless abstraction.** Over-abstraction and
   excessive decoupling are harm, not rigor;[9] abstraction is earned by a
   present requirement.
3. **Paced, workable components — never one large incomplete block.** Run
   end-to-end first, then extend, working at every step.[10] Small increments
   show progress sooner and stay safe.[11]
4. **Prefer DDD and clean code.** Ubiquitous language, explicit bounded
   contexts; code speaks the domain expert's language.[12]

## Sources

Each citation is pinned to a doc-ray id + ordinal and was read verbatim to
confirm it supports the claim. Unpinnable claims do not belong in this file.
Format: id8 ordinal(s).

1–2. Digital Marketing All-in-One For Dummies 2e — 55ad441d 8512, 8504
3. Untangling AI — 0748c7d2 4206
4. Writing for the Web (Felder) — 6b92170d 2119
5. Technical Writing For Dummies 2e — fa8ec970 1261
6. Fundamentals of Software Engineering (Schutta & Vega) — 6e025d65 1524–1525
7. Continuous Delivery (Humble & Farley) — f9a032df 1746; FoSE 6e025d65 1510
8. Polished Ruby Programming 2e — b9ea2bc8 469
9. Modern Software Engineering (Farley) — b6447b19 3444
10. The Mythical Man-Month (Brooks) — 967eac9d 2398
11. Continuous Delivery — f9a032df 5970; FoSE 6e025d65 1823
12. Learning DDD (Khononov) — 87c465f2 534–535, 712; DDD Distilled (Vernon) — 84f23389 204

Withdrawn: "specific, brief, and complete" (*Handbook of Technical Writing*) —
absent from the corpus, so unsourced. Failing-test-first rests on [6]; Siddiqui
398 gives red-green-refactor but not that wording, so it is not cited.
