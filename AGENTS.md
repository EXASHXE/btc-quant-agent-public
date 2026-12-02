# Agent Entry Policy

This repository is a documentation-only authority surface for QUANT v1.0.

## Required startup

1. Read docs/INDEX.md.
2. Read docs/project/PROJECT_STATE.md and docs/project/ACTIVE_QUEUE.md.
3. Read the applicable governance contract before planning, reviewing, dispatching, or editing.
4. Read only the architecture document relevant to the assigned task.

## Authority

- Owner decisions control scope and permissions.
- Sol WEB and Neon WEB are coequal Controllers; one accountable Controller is named per task.
- Workers execute only an exact Owner-authorized task and cannot self-accept or dispatch follow-on work.
- Default mode is read-only audit and planning; no automatic dispatch.
- Preserve unrelated dirty, staged, and untracked work. Use an isolated worktree for broad documentation refactors.
- Never claim direct inspection without actual tool evidence.
- Public documentation must not contain credentials, grant contents, private account data, private T3 thread links, or local absolute host paths.

## Output

Follow docs/governance/ROLE_AND_DELIVERABLE_CONTRACT.md (UI-01–UI-06). COMPACT_DEFAULT / FULL_PAYLOAD_ON_DEMAND: show only compact card summaries; keep full bodies hidden by default and provide genuine full-copy or supported full-artifact access. Never append unsolicited expanded full-text blocks. Use the documented capability-aware fallback. Full agent-facing prompts and formal receipts are English.

For product planning or task admission, read docs/project/PRODUCT_ROADMAP.md (Owner V2.1) before applying earlier peer recommendations. It is not an execution grant.

Current development pin and disposition are read from PROJECT_STATE and ACTIVE_QUEUE, not inferred from historical RC3 or a bootstrap. Treat G0 offline acceptance, G1 route receipts, G2/G3 operational qualification and G4 scientific design as separate scopes. Do not convert an aggregate receipt discrepancy into PASS or a design into a trial.

## Current v1.3 checkpoint discipline

Read PROJECT_STATE section 15 and ACTIVE_QUEUE before any new task. Do not treat a merged v1.2 commit, installed wheel version, Track 1 offline receipt, R2 Worker handoff, or SCI-01 prompt as a live grant or empirical result. Reconcile Track 1/2 shared dependency pins only in an authorized Wave 2 integration; preserve original receipts and isolated branches.
