# QUANT v1.0 — Canonical Documentation Index

**Active canonical surface:** 18 files, plus one validator script and a historical archive.

## Authority map

| Domain | Canonical file | Sole responsibility |
|---|---|---|
| Current milestone truth | [PROJECT_STATE](project/PROJECT_STATE.md) | Accepted state, evidence-backed limits, product baseline |
| Live work | [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Next tasks, owners, blockers, authorization gates |
| Product design baseline | [PRODUCT_ROADMAP](project/PRODUCT_ROADMAP.md) | Owner Roadmap V2.1 decisions, package dependencies and acceptance scope |
| Implementation inventory | [MODULE_CATALOG](project/MODULE_CATALOG.md) | Package/module responsibilities and goal coverage |
| Historical decisions | [DECISION_LOG](project/DECISION_LOG.md) | Append-only Owner decisions, receipts, closeouts, seals |
| Research eligibility | [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Machine-readable research qualification policy |
| Permissions and safety | [AUTHORITY_AND_BOUNDARIES](governance/AUTHORITY_AND_BOUNDARIES.md) | Owner authority, API layers, research and runtime limits |
| Roles and outputs | [ROLE_AND_DELIVERABLE_CONTRACT](governance/ROLE_AND_DELIVERABLE_CONTRACT.md) | Coequal Controllers, Worker separation, complete receipts, mandatory compact-default / on-demand full-body UI-01–UI-06 |
| Model/resource selection | [MODEL_AND_RESOURCE_ROUTING](governance/MODEL_AND_RESOURCE_ROUTING.md) | R4.1/R4.2 routing and R5 resource admission |
| Package architecture | [SYSTEM_OVERVIEW](architecture/SYSTEM_OVERVIEW.md) | Four-package system, data flow and API layers |
| Hermes runtime | [HERMES_INTEGRATION](architecture/HERMES_INTEGRATION.md) | Native Agent Loop, plugin tools/hooks, Feishu boundary |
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

The canonical status snapshot is dated 2026-12-02 03:27 UTC / 2026-12-02 11:27 UTC+08:00. Update the state and queue only when new evidence or an Owner decision changes them.

For the latest Wave II continuation, start with PROJECT_STATE section 13, ACTIVE_QUEUE, and PRODUCT_ROADMAP G0–G5. Preserve historical receipt semantics and distinguish offline consolidation, component probe evidence, daily-use readiness and scientific qualification.
