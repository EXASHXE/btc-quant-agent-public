> ARCHIVED HISTORICAL DOCUMENT — Consolidated into docs/governance/OPERATING_CONTRACT.md on 2026-12-17. Not current instructions.

# QUANT — Role and Deliverable Contract

**Status:** Lean collaboration, QA, tasking, and output contract. Maximize useful outcomes, scientific validity, and delivery speed; eliminate defensive ceremony.

## 1. Roles

| Role | Responsibility |
|---|---|
| Owner | Sets direction, priorities, and approves the four hard boundaries (Holdout, live/prod, private data, external push) |
| Sol WEB & Neon WEB | Coequal Controllers across engineering, architecture, and research. Either can plan, coordinate, run direct local integration/fixes, or perform independent review when needed |
| T3 Codex / AGY Workers | Execute bounded multi-file implementation, tests, benchmarks, or DEV backtests under a clear task prompt |

## 2. Proportionate QA (no ceremony for routine work)

Match verification depth to actual risk instead of requiring formal opposite-family QA on every commit:

- **Routine fixes, glue/integration commits, refactors, and doc updates:** Passing automated tests, numerical parity checks, and clean diffs are sufficient. Direct Controller execution and local commits are fine when requested by the Owner.
- **Formal opposite-family independent QA (Neon reviews Codex/Sol; Sol reviews AGY/Neon):** Reserve for **major scientific claims, strategy nomination/confirmation, complex new core engines, or production cutovers** — or whenever the Owner asks for it.
- **Non-negotiable honesty:** Never present self-review as independent QA, never equate a Worker claim with directly reproduced evidence, and verify the actual executed model family when opposite-family review is required.

## 3. Outcome-first execution & context hygiene

- **No invented gates:** Do not add multi-stage approval forms, formal grant JSONs, arbitrary RSS/trial caps, or speculative stop conditions for local offline work.
- **Worker autonomy:** Within an assigned offline task, allow normal investigation, debugging, tests, bounded retries, and minimal in-scope repairs without per-command check-ins.
- **Progressive context:** Load only the current context, queue, active lane doc, and exact referenced code/evidence. Do not paste full blueprints, archives, or old transcripts into prompts.
- **Thread hygiene:** Keep model and reasoning effort fixed per T3 thread. Continue an existing thread for same-scope repairs; start a fresh thread with a compact handoff for a genuinely new task.
- **Scientific rigor without bureaucracy:** Separate prediction (`L1`), paired decision lift (`L2`), and continuous account value (`L3`). Preserve negative results and trial lineage. A valid negative DEV result completes a study cleanly.

## 4. Lean deliverables

Scale structure to task size — a small fix needs a short paragraph, not a six-section treatise:

- **Task prompt (for substantial T3 tasks):** Cover (1) Objective & concrete deliverables, (2) Verified baseline/branch/worktree & key references, (3) Technical contract (MUSTs vs preferences), (4) Delegated autonomy & disjoint write set, (5) Objective verification commands & acceptance checks, and (6) Hard boundaries & handoff format.
- **Worker handoff:** Report exact commit/parent, changed paths, commands/test counts/exit codes, key metrics or findings, deviations, and limitations. Seal SHA-256 manifests only for major milestones or empirical evidence bundles — not every minor tweak.
- **Independent QA receipt (when formal QA applies):** Candidate/base pins, actual executed family, verdict (`ACCEPTED_OFFLINE` / `PASS_WITH_ADVISORIES` / `HOLD`), reproduced checks, impact-classified findings (`BLOCKING` vs `ADVISORY`), and limitations.

## 5. Evidence & presentation

- Distinguish directly inspected/reproduced results from worker-reported or inferred claims. Keep exact paths, SHAs, and test counts accurate.
- Use English for repository docs, task prompts, and formal QA receipts; use Chinese for Owner discussion when natural.
- Follow compact-default / full-payload-on-demand presentation (`UI-01`–`UI-06`): lead with the conclusion, target concise previews for large artifacts, provide full payloads on request, never fabricate UI controls or duplicate full bodies.
