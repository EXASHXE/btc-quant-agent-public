> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

> HISTORICAL / SUPERSEDED FOR CURRENT STATUS (2026-12-01): Current research status is superseded by docs/architecture/V100_STRATEGY_RUNTIME_AND_RESEARCH_20261201.md; retain this file for historical design provenance. Do not use this snapshot to infer current execution state or authorization.

# Strategy runtime and research integration

Revision: 2026-11-30
Status: FROZEN B2 / S9 DEFAULT-OFF / QRKP F2-B EXECUTION LOCKED

Current status is controlled by the [V100 Active Checkpoint](../project/V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261130.md).

## Strategy runtime

S9 additive core runtime design retains a static allowlisted catalog, immutable id/version/spec/code/dependency identity, strict JSON config and approval at an atomic cycle boundary, B2 adapter byte parity, separate V2 journal and synthetic shadow A/B. DRAIN_ONLY retains the old episode version and stops new admission; rollback restores selection, not a database downgrade. Existing CLI/runner/legacy DDL remain frozen. Actual config switching and production wiring are not implied.

Frozen B2 and physical Outbox identity remain unchanged. G1-C/G3 and RC3 are accepted offline only; S9 remains DEFAULT_OFF and RC3 is NOT_DEPLOYED.

## Quantitative research baseline

R7 Rev02 design retained:
- H01: 72h closed 1W/1D alignment, 4H pullback, 1H trigger.
- H02: 24h 1D/4H range sweep-reclaim, C1 range touch and C2 flow.
- A1 primary six folds, 450 walk-forward days, 192h purge and embargo, Hmax168h; weekly closed UTC Monday-to-Monday, 26-week warmup.
- A2 remains a sensitivity proposal only.
- Synthetic paths/delay 0/5/10/15m, MFE/MAE/funding/cost/censor; no outcome labels or extra trials.
- Power planning is not superiority evidence. The historical 1048/858 n_eff approximations for H01/H02 were underpowered at target. No optimal horizon or live Alpha claim.

PIT listings/delistings, liquidity, cross-asset dependency, OI UNIT_UNKNOWN until certificate, funding and marks remain explicit data-quality concerns. No archive download or live source expansion is authorized by this document.

## F2-B single-use blind audit

- Frozen F2-G source: 1090dbae0dcf7b935bf8e92524f29e15c0a1f4ba.
- B02-R1 protocol materialization accepted offline only.
- Canonical protocol digest: d7965ef44076a8f05da9c7aaacdb579ec2cb7b8d5f02154116ec6ede26e13e76.
- Batch 4 contract review accepted with bounded corrections.
- Use --output-json only; omit --output-markdown.
- Verify the actual quant-research executable and import origin resolve to the frozen F2-G source before lock acquisition.
- Resolve the F2-B R5 resource-profile ambiguity explicitly in the final execution contract.
- External approval issuance and separate Owner real DEV count authorization are still required. Actual count has not run. No ledger claim and no Holdout access.
- Zero retry; preserve FAILED_LOCKED state. No new authorization may bypass a consumed or failed claim without explicit Owner and independent Controller post-mortem decision.

M_global=19; DSR increment=0; no new outcomes, trials or strategy promotion.

## Historical Wave D delivery record

- D2 candidate commit: a27cf2d9f19edb857fcd24bf3cddf8457f53916d. The historical Run2 handoff described 17 targeted Worker checks and remediation around approval, shared B2 input, pre-commit drift and raw/fixed-clock parity. This is not a current active run or independent QA claim.
- D3 candidate commit: 46574583e913e11893712e17eee257db7c235579. The historical Worker handoff reported 13 targeted and 91 inherited checks, seven external payload checksums and six draft protocol choices. The choices were not Owner approvals and no real DEV count was executed.
- D2/D3 reports remain historical provenance. Do not redispatch from these snapshots or infer a real blind count, new outcome, new trial or promotion.

## Gate B / Gate C

C01-R1 is an offline specification correction only. F01-F06 and A01 lifecycle consistency were closed in the specification; actual service safety, Feishu delivery and recurrence remain unproven. Its 22 acceptance scenarios have not been executed. No shipped callback buttons, persistent timer activation, live Feishu call or incremental network source is implied.

Gate B Field and Gate C Recurrence require separate Owner authorization. Static timer activation and separately approved persistence remain distinct. No live recurrence, external calls, Holdout access, private account or TRADE is authorized.

## Hermes / AI boundary

A2-R-LITE is a one-time isolated pre-deployment quant-s5 plugin load/register smoke test. It does not prove actual market/provider behavior, Feishu delivery, proactive AI budget enforcement or cache benefit. See [Native Hermes Active Agent](V100_NATIVE_HERMES_ACTIVE_AGENT_20261128.md).

[Older Wave D/D2/D3 delivery snapshots remain historical; they are not current active task instructions.]
