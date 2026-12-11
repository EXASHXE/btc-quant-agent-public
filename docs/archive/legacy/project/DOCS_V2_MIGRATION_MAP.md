> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# Documentation V2 Migration Map

**Migration date:** 2026-12-08 (UTC+08). **Scope:** documentation-only consolidation, independent QA, Owner-directed current-state synchronization, and integration into docs/engineering. No QUANT runtime/source, trial ledger, machine-readable research registry, or production state changed.

## Preservation and integrity

- The original pre-V2 active documentation surface and validator are preserved in [pre-V2 snapshot](../../pre-v2-snapshot-20261208/README.md).
- Snapshot contains 23 active Markdown files plus the original validator script; SHA-256 values are in SHA256SUMS.
- The existing legacy and receipt archive payloads were not rewritten or deleted; only docs/archive/README.md received a navigation update.
- The two uncommitted 2026-12-08 governance changes in the original working tree were copied into the snapshot and retained in the V2 routing/role contracts.
- During isolated QA, the original docs/engineering working tree remained separate and unchanged. After ACCEPTED, the Owner authorized documentation-only integration; its two pre-existing governance modifications were incorporated into the V2 contracts rather than discarded.

## Old-to-new content mapping

| Original source | V2 destination | Preservation / transformation |
|---|---|---|
| AGENTS.md dated checkpoint stack | AGENTS.md + CURRENT_CONTEXT.md | Startup policy retained; stale dated pointers removed; current facts moved to one state snapshot |
| docs/INDEX.md | docs/INDEX.md | Authority map and selective-reading order consolidated |
| PROJECT_STATE.md, Sections 1–33 | PROJECT_STATE.md + CURRENT_CONTEXT.md | Current evidence and limitations consolidated; full original preserved in snapshot |
| ACTIVE_QUEUE.md, Sections 1–19 | ACTIVE_QUEUE.md | Only live open tasks remain; closed outcomes retained as concise disposition; full history preserved |
| PRODUCT_ROADMAP.md, Sections 1–22 | PRODUCT_ROADMAP.md | Owner V2.1 product decisions and current product/research direction retained; superseded plans preserved in snapshot |
| DECISION_LOG.md | DECISION_LOG.md | Append-only historical ledger; added only a V2 navigation note |
| RESEARCH_REGISTRY.md | RESEARCH_REGISTRY.md | Machine-readable qualification authority unchanged; appended a narrative status overlay for S1-R2, S2-R2, and Trial #32 |
| AUTHORITY_AND_BOUNDARIES.md | AUTHORITY_AND_BOUNDARIES.md | Evergreen authority, API layers, data, research, deployment, and trade boundaries consolidated; stale dated state removed |
| ROLE_AND_DELIVERABLE_CONTRACT.md | ROLE_AND_DELIVERABLE_CONTRACT.md | Coequal roles, cross-family QA, pragmatic governance, outcome-first science, thread/cache rules, delivery, UI-01–UI-06, and language policy consolidated |
| MODEL_AND_RESOURCE_ROUTING.md | MODEL_AND_RESOURCE_ROUTING.md | R4.3 balance, same-account AGY batching, staggered launches, cross-family QA, model identity, R5, lock, and stop rules consolidated |
| Three role bootstraps | docs/prompts/bootstrap/ | Role responsibilities retained; dated task state removed; startup is selective and points to CURRENT_CONTEXT/ACTIVE_QUEUE |
| Active task README | docs/prompts/tasks/active/README.md | Stale section pointers removed; prompt admission rules retained |
| Architecture and module catalog | Existing files | Preserved unchanged; load only for the assigned domain |
| V14 plans and historical receipts | Existing files + snapshot/archive | Retained as historical/task-specific references, not default startup instructions |
| scripts/validate_docs.py | Updated validator + original snapshot | Added V2 canonical files and snapshot-link exclusion; existing safety checks retained |
| Independent QA handoff | DOCS_V2_REFACTOR_QA_HANDOFF.md | Read-only opposite-family review completed ACCEPTED under QA-DOCS-V2-NEON-20261208 |
| Post-QA status synchronization | CURRENT_CONTEXT.md, PROJECT_STATE.md, ACTIVE_QUEUE.md, PRODUCT_ROADMAP.md, RESEARCH_REGISTRY.md | S1-R2 ACCEPTED_OFFLINE; S2-R2 PARTIAL_ACCEPTANCE; Trial #32 Worker COMPLETE / L2_FAIL; no strategy promotion |

## Canonical reading model

- Every new conversation: AGENTS, INDEX, CURRENT_CONTEXT, ACTIVE_QUEUE, and the role bootstrap.
- Planning, prompt, handoff, or QA work: ROLE_AND_DELIVERABLE_CONTRACT.
- Permission/state-changing work: AUTHORITY_AND_BOUNDARIES.
- T3, model, account, parallel, cache, or resource decisions: MODEL_AND_RESOURCE_ROUTING.
- Product task: PRODUCT_ROADMAP.
- Research task: RESEARCH_REGISTRY and only the relevant research/architecture references.
- Exact evidence or historical decision: PROJECT_STATE, DECISION_LOG, evidence store, or archive as required.

## Deliberate non-changes

No source code, strategy implementation, production deployment, account credentials, live services, trial data, machine-readable research registry, Holdout, or trade configuration was changed. The documentation-only V2 changes were committed on docs/engineering and pushed to origin under explicit Owner authorization. No task, research, deployment, or trading authority was created.
