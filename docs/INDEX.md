# QUANT v1.0 — Canonical Documentation Index

**Active canonical surface:** 22 files, plus one validator script and a historical archive.

## Authority map

| Domain | Canonical file | Sole responsibility |
|---|---|---|
| Current milestone truth | [PROJECT_STATE](project/PROJECT_STATE.md) | Accepted state, evidence-backed limits, product baseline |
| Live work | [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Next tasks, owners, blockers, authorization gates |
| Product design baseline | [PRODUCT_ROADMAP](project/PRODUCT_ROADMAP.md) | Owner Roadmap V2.1 decisions, package dependencies and acceptance scope |
| v1.4 strategy-line execution plan | [V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN](project/V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203.md) | Three-wave task scope, write sets, model routes, dependencies, scientific and release gates |
| Final master sequencing | [V14_MASTER_FINAL_PLAN](project/V14_MASTER_FINAL_PLAN_20261203.md) | Five-lane sequencing and inactive authorization proposal |
| Scientific workshop | [SCI03_SWARM_EXECUTION_CONTRACT](architecture/SCI03_SWARM_EXECUTION_CONTRACT.md) | Phase A role briefs, research boundaries, report and QA; optional Phase B |
| Implementation inventory | [MODULE_CATALOG](project/MODULE_CATALOG.md) | Package/module responsibilities and goal coverage |
| Historical decisions | [DECISION_LOG](project/DECISION_LOG.md) | Append-only Owner decisions, receipts, closeouts, seals |
| Research eligibility | [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Machine-readable research qualification policy |
| Permissions and safety | [AUTHORITY_AND_BOUNDARIES](governance/AUTHORITY_AND_BOUNDARIES.md) | Owner authority, API layers, research and runtime limits |
| Roles and outputs | [ROLE_AND_DELIVERABLE_CONTRACT](governance/ROLE_AND_DELIVERABLE_CONTRACT.md) | Coequal Controllers, Worker separation, complete receipts, mandatory compact-default / on-demand full-body UI-01–UI-06 |
| Model/resource selection | [MODEL_AND_RESOURCE_ROUTING](governance/MODEL_AND_RESOURCE_ROUTING.md) | R4.3 balanced routing, R4.2 WEB Worker and R5 resource admission |
| Package architecture | [SYSTEM_OVERVIEW](architecture/SYSTEM_OVERVIEW.md) | Four-package system, data flow and API layers |
| Hermes runtime | [HERMES_INTEGRATION](architecture/HERMES_INTEGRATION.md) | Native Agent Loop, plugin tools/hooks, Feishu boundary |
| Trade execution contract | [TRADE_EXECUTION_CONTRACT](architecture/TRADE_EXECUTION_CONTRACT.md) | Frozen shared interfaces, state machine, modes and write sets for Owner-confirmed TRADE-01 (disabled by default) |
| Strategy/research runtime | [STRATEGY_RUNTIME_AND_RESEARCH](architecture/STRATEGY_RUNTIME_AND_RESEARCH.md) | Frozen B2, configuration selection, S9 and research gates |

## Role bootstraps

- [Sol WEB](prompts/bootstrap/SOL_WEB.md)
- [Neon WEB](prompts/bootstrap/NEON_WEB.md)
- [Engineering Worker](prompts/bootstrap/ENGINEERING_WORKER.md)

## Reading rules

- PROJECT_STATE.md is the only current milestone/status authority.
- ACTIVE_QUEUE.md is the only current task queue.
- PRODUCT_ROADMAP.md is the canonical Owner product decision baseline for future packages; it supersedes conflicting peer design recommendations, not execution permissions.
- Architecture documents explain design and implementation; they do not set operational status or grant permission.
- DECISION_LOG.md points to immutable private evidence; it does not reproduce raw receipts.
- docs/archive/ is historical only. Archived prompts, role files, and dated status reports are not current instructions.
- A document, test pass, code presence, QA receipt, or Controller closeout does not create Owner authorization outside its exact accepted scope.

## Status vocabulary

- IMPLEMENTED: code exists for the stated function.
- OFFLINE_ACCEPTED: accepted only within an offline/synthetic scope.
- INSTALLED_STOPPED: installed and verified stopped; no runtime claim.
- STARTUP_ACCEPTED_RUNTIME_UNVERIFIED: bounded startup accepted; in-process behavior not proven.
- LOCKED / DISABLED / DEFAULT_OFF: capability is intentionally unavailable.
- PLANNING_ACCEPTED: design/planning accepted; execution not authorized.
- UNAUTHORIZED / NOT_RUN: no execution grant and no accepted execution evidence.
- INCONCLUSIVE: evidence does not support a positive or negative efficacy conclusion.

## Current date

Latest direct runtime/source/evidence snapshot: 2026-12-07 03:04 UTC. Production fae80a2 (v1.5.1); V6 integrated candidate f514f074 is ready for independent QA; OPS-01 window elapsed but qualification remains open; FLOW_VOL_TREND_V1 is L1_PASS at zero trials; M_global=29 / DSR_INCREMENT=+10 per latest sealed N3 handoff.

Owner routing updated 2026-12-07. Read PROJECT_STATE Section 29, ACTIVE_QUEUE Section 15 and PRODUCT_ROADMAP Section 18. Existing Sol product conversation owns V6 QA; new Sol WEB owns Wave B residual certification and FLOW L1 QA; Neon leads FLOW Stage 2A protocol; Sol and Neon jointly close OPS-01. Apply R4.3, R5 and proportional governance. No automatic dispatch.
