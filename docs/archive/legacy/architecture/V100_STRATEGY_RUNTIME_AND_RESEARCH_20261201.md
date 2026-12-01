> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Strategy Runtime and Quantitative Research

Revision: 2026-12-01
Status: FROZEN_B2 / S9_DEFAULT_OFF / F2B_SINGLE_USE_EVIDENCE_ONLY / NO_STRATEGY_PROMOTION

Current status is controlled by the [V100 Active Checkpoint](../project/V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md) and research qualification by [Research Registry](../../../RESEARCH_REGISTRY.md).

## 1. Strategy runtime

The RC3 quant_core package includes:
- frozen B2 adapter and deterministic strategy_v1;
- static strategy catalog and immutable identity contracts;
- strict config parsing and approval binding at cycle boundaries;
- selection, drain/switch/rollback lifecycle;
- separate StrategyJournalV2;
- offline shadow A/B primitives.

These modules are present and tested offline. S9 remains DEFAULT_OFF. No production config switch, S9 publication or strategy activation is authorized.

Frozen B2 and physical Outbox identity remain unchanged. B2 is the preserved decision baseline, not a profitability guarantee.

## 2. Research package

quant_research is a separate offline research package. It provides:
- point-in-time dataset and manifest handling;
- chronological partitions and causal feature construction;
- historical replay and simulator;
- fees, funding and adverse-fill cost models;
- Track A/B/C strategy contracts and evaluation;
- gates, metrics, reporting and research registry validation.

Research package presence does not imply permission to access DEV/Holdout, materialize outcomes or run new trials.

## 3. F2-B single-use blind audit — final evidence-only interpretation

Frozen source commit:
1090dbae0dcf7b935bf8e92524f29e15c0a1f4ba

Canonical protocol digest:
d7965ef44076a8f05da9c7aaacdb579ec2cb7b8d5f02154116ec6ede26e13e76

Execution:
- one invocation, zero retries, exit 0;
- DEV_ONLY store;
- no Holdout access;
- zero forward outcome prices read;
- zero forward outcomes materialized;
- counts_toward_dsr=0.

Sol independent QA:
QA-RECEIPT-SOL-F2B-SINGLE-USE-BLIND-AUDIT-20261130.

Disposition:
ACCEPTED_SINGLE_USE_DEV_BLIND_COUNT_EVIDENCE_ONLY.

Scientific interpretation:
BLIND_INSUFFICIENT_POWER / INCONCLUSIVE.

Not accepted:
- strategy efficacy or profitability;
- validated empirical power;
- any strategy promotion;
- any S9 activation;
- any additional DEV trial;
- Holdout access.

Authority qualification:
The execution receipt contains OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z, but Sol's QA states that the original Owner message was not independently authenticated. B03-ISSUE authorized issuance/binding of its external approval artifact only and explicitly did not authorize F2-B count within that task. The consolidated Sol receipt records Neon Controller closeout as pending. Reconcile the original Owner message and Neon closeout before relying on a broader Controller disposition.

No additional F2-B invocation is permitted. M_global=19; DSR increment=0; Holdout remains locked.

## 4. Research design constraints

- H01/H02/R7 and Track A/B/C remain preregistered, chronological and point-in-time aware.
- Purge/embargo, fold boundaries, costs, funding, adverse fills and censoring remain explicit.
- Power planning is not superiority evidence.
- INCONCLUSIVE does not grant Runtime eligibility.
- A threshold/window/basket/sign change is not a new independent mechanism.
- Final Holdout remains separately governed and sealed.

## 5. Gate B and Gate C

C01-R1 is a specification correction only. It contains 22 acceptance scenarios:
- Gate B: 10 initial field acceptance scenarios.
- Gate C: 12 recurrence/stability scenarios.

No scenario execution is accepted. Live Feishu delivery, recurrence, timer activation, S9 activation and production runtime remain unproven and separately authorized.

## 6. Current research state

M_global=19.
DSR increment=0.
Qualified Direction count=0.
Maximum runtime stage remains OPPORTUNITY_ONLY.
Frozen B2 remains unchanged.
HOLDOUT_LOCKED.
No new outcome-based trial accepted.
No profitability or Alpha claim.
