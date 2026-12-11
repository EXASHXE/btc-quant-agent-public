> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT Documentation V2 — QA Receipt

**Task:** Documentation-only V2 consolidation
**Date:** 2026-12-08 (UTC+08)
**Candidate branch:** docs/quant-docs-v2-refactor
**Base HEAD:** c00f6ae1ddab590c3029794ffa2dfe8ca00a9296
**Independent QA receipt:** QA-DOCS-V2-NEON-20261208
**Independent reviewer:** Gemini 4 Neon WEB
**Disposition:** ACCEPTED
**Integration:** Owner-authorized documentation-only commit and push to origin/docs/engineering; exact commit is reported in the final completion receipt.

## Scope delivered

- Added CURRENT_CONTEXT as the compact new-chat state snapshot.
- Reduced PROJECT_STATE, ACTIVE_QUEUE, and PRODUCT_ROADMAP to current evidence, open work, and effective Owner decisions.
- Consolidated evergreen authority, role/deliverable, and model/resource routing rules.
- Retained thread lifecycle, context hygiene, staggered parallel dispatch, same-account AGY batching, cross-family QA, cache limitations, R4.3, and R5.
- Rewrote Sol, Neon, and Engineering Worker bootstraps to remove dated status pointers and use selective reading.
- Updated INDEX, AGENTS, README, active-task README, research/module navigation, archive navigation, and documentation validator.
- Preserved the complete pre-V2 active documentation surface and original validator in a checksum-verified snapshot.

## Independent QA

Neon independently inspected the exact candidate worktree, tracked and untracked changes, source worktree, governance preservation, historical snapshot, and validator execution.

| Gate | Result |
|---|---|
| G1 Repository integrity | PASS |
| G2 Historical preservation | PASS |
| G3 Project state accuracy at reviewed checkpoint | PASS |
| G4 Governance completeness | PASS |
| G5 Model and cache routing | PASS |
| G6 R5 resource policy | PASS |
| G7 Owner product decisions | PASS |
| G8 Context efficiency | PASS |

- Blocking findings: NONE.
- Non-blocking DOCS-V2-NB-01: missing blank line before Engineering Worker section 5; fixed in the post-QA sync.
- Advisory DOCS-V2-ADV-01: status snapshot predated later R2 QA and Trial #32 activity; reconciled in the Owner-directed status update below.
- Neon confirmed 24/24 snapshot hashes, 1,159 archive links checked, 26/26 canonical active files, 27 active Markdown files, 301 total Markdown files, zero CJK Markdown, all three bootstraps within 450–700 words, 58/58 critical rule/evidence assertions, validator PASS, and git diff --check PASS.

The independent QA accepted the documentation refactor. It did not independently qualify runtime behavior, production release, or the later Trial #32 empirical result.

## Preservation

- Pre-V2 snapshot contains 24 original source files: 23 active Markdown files plus the original validator script. SHA256SUMS verifies 24/24 files.
- The original root README is preserved byte-identically as original/README.md.
- Original governance source files are preserved in the snapshot; the pre-existing source worktree changes were carried into the final V2 governance contracts.
- Existing legacy and receipt archive payloads compare byte-identically with the source worktree. Only docs/archive/README.md received a navigation update.
- The original docs/engineering branch's two pre-existing governance modifications were not discarded; their V2 successors are part of the integrated commit.

## Owner-directed post-QA status synchronization

These status updates were made after Neon issued ACCEPTED. They update project facts and do not alter the V2 governance design. The updated documentation passed the local validator and git diff checks.

- S1-R2 01d2cd2b: ACCEPTED_OFFLINE after independent cross-family QA. Two P2 limitations remain: F02 capture timestamp provenance and HANDOFF.md omitted from SHA256SUMS. Both are deferred to Stage 2B wiring; no standalone microtask.
- S2-R2 d4b4dfaf: PARTIAL_ACCEPTANCE. S2-F01 closed; S2-F02/F03 remain two P1 findings at that exact revision. The downstream Trial #32 pre-outcome commit 3d7d605d reports fixes and 17/17 tests; independent Sol QA remains pending.
- Trial #32 Option B S02-V2-ATR-FLOOR: Worker handoff COMPLETE; L2_FAIL / NO_STRATEGY_CHANGE because only 3/6 quarters were positive. M_global=32, DSR_INCREMENT=+13, primary DSR=0.2081. No retry or strategy change. Independent Sol QA remains pending.
- Trial #32 bundle: 7/7 SHA-256 entries verified; SQLite integrity_check=ok; foreign_key_check=0. Provider-reported executed model/effort remains UNKNOWN.
- Machine-readable research registry remains v0.3.12 / OPPORTUNITY_ONLY. No registry promotion, Stage 2B activation, or production change occurred.

## Context-size measurement

Estimates use English whitespace word counts multiplied by 1.25–1.45 tokens/word. This is a planning estimate, not an exact provider tokenizer or billing measurement. Standard startup includes the role bootstrap's required ROLE_AND_DELIVERABLE_CONTRACT. Task-specific authority, routing, roadmap, registry, and detailed state are loaded only when relevant.

| New-chat profile | Words | Estimated input tokens | Reduction vs 38,293-word pre-V2 startup |
|---|---:|---:|---:|
| Standard Sol/Neon conversation | 4,569 | 5,711–6,625 | 88.1% |
| T3 execution with role, authority, and routing | 6,904 | 8,630–10,011 | 82.0% |
| Product task with roadmap and authority | 6,393 | 7,991–9,270 | 83.3% |
| Research task with registry, authority, and routing | 10,148 | 12,685–14,715 | 73.5% |

The comparable pre-V2 eight-document startup set was independently measured at 38,293 words. The standard startup is approximately 88.1% smaller by this estimate. Active non-archive Markdown content is 35,898 words; the full pre-V2 active surface remains recoverable from the snapshot.

Actual model input may also include platform system instructions, tool schemas, hidden client context, and provider-specific serialization. Provider usage telemetry remains authoritative.

## Authority and side-effect boundary

Neon's independent review was read-only. The subsequent Owner-authorized synchronization changed documentation only. No QUANT product source, production deployment, runtime configuration, service, trial ledger, machine-readable research registry, Holdout, trade configuration, credential, or live provider state was changed.

The QA receipt accepts the Documentation V2 refactor within the reviewed scope. It does not independently accept Trial #32, the downstream S2-F02/F03 code fixes, production release, runtime qualification, economic qualification, or strategy promotion.
