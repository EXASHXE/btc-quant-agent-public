# QUANT Documentation Index — V2

**Purpose:** One authoritative source per information class; selective reading by task. Latest reconciled checkpoint: 2026-12-09 (UTC+08).

## Startup path

| Order | Document | Read when |
|---|---|---|
| 1 | [Agent entry policy](../AGENTS.md) | Every new agent conversation |
| 2 | [Current context](project/CURRENT_CONTEXT.md) | Every new agent conversation; compact state and invariants |
| 3 | [Active queue](project/ACTIVE_QUEUE.md) | Every new agent conversation; only live tasks and next actions |
| 4 | [Role bootstrap](#choose-a-role-bootstrap) | Select one matching the new conversation's primary responsibility |
| 5 | [Role and deliverable contract](governance/ROLE_AND_DELIVERABLE_CONTRACT.md) | Planning, task prompts, QA, handoffs, or Owner-facing artifacts |
| 6 | [Authority and boundaries](governance/AUTHORITY_AND_BOUNDARIES.md) | Permissions, data access, deployment, external effects, or state changes |
| 7 | [Model and resource routing](governance/MODEL_AND_RESOURCE_ROUTING.md) | T3 routing, parallel dispatch, model/effort, account choice, cache, or R5 |
| 8 | Domain reference | Only the relevant product, research, module, or architecture task |

## Choose a role bootstrap

| Focus | Sol WEB | Neon WEB |
|---|---|---|
| Infrastructure: UI/UX, frontend/backend, AI advisory integration, runtime and delivery | [Sol Infrastructure](prompts/bootstrap/SOL_WEB.md) | [Neon Infrastructure](prompts/bootstrap/NEON_WEB.md) |
| Strategy Research: hypotheses, Hybrid ML, experiment design, validation and independent scientific review | [Sol Strategy Research](prompts/bootstrap/SOL_WEB_RESEARCH.md) | [Neon Strategy Research](prompts/bootstrap/NEON_WEB_RESEARCH.md) |

Use the [Engineering Worker bootstrap](prompts/bootstrap/ENGINEERING_WORKER.md) for a bounded Worker assignment. Choose the WEB focus by primary responsibility, not by provider family or permanent rank. Both families support both focuses and retain the same governance and opposite-family review rules.

## Authority map

| Information | Canonical source | Rule |
|---|---|---|
| Compact new-chat context | [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) | Derived snapshot; points to detailed evidence |
| Detailed current status | [PROJECT_STATE](project/PROJECT_STATE.md) | Evidence-backed status, accepted scope, limitations, current invariants |
| Live tasks | [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Sole active queue and next valid actions |
| Product decisions | [PRODUCT_ROADMAP](project/PRODUCT_ROADMAP.md) | Owner product baseline; never grants execution |
| Research qualification | [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) and machine-readable registry | Sole research eligibility authority |
| Hybrid ML research and data roadmap | [HYBRID_ML_ROADMAP](project/HYBRID_ML_ROADMAP.md) | Current research-development plan; does not confer eligibility or authorize future trials |
| Historical decisions | [DECISION_LOG](project/DECISION_LOG.md) | Append-only decisions, receipts, and evidence references |
| Permissions | [AUTHORITY_AND_BOUNDARIES](governance/AUTHORITY_AND_BOUNDARIES.md) | Owner authority, API layers, hard boundaries |
| Roles and artifacts | [ROLE_AND_DELIVERABLE_CONTRACT](governance/ROLE_AND_DELIVERABLE_CONTRACT.md) | Controller/Worker/QA, thread lifecycle, delivery and UI rules |
| Routing and resources | [MODEL_AND_RESOURCE_ROUTING](governance/MODEL_AND_RESOURCE_ROUTING.md) | Codex/AGY routing, staggered dispatch, cache caveats, R5 |
| Architecture | docs/architecture/ | Design and implementation contracts; not status or permission |
| Module inventory | [MODULE_CATALOG](project/MODULE_CATALOG.md) | Package responsibilities and coverage |
| V2 migration and QA | [Migration map](project/DOCS_V2_MIGRATION_MAP.md) / [QA receipt](project/DOCS_V2_REFACTOR_QA.md) / [Independent QA handoff](project/DOCS_V2_REFACTOR_QA_HANDOFF.md) | Old-to-new traceability, preservation, validation, and reviewer scope |

## Reading and conflict rules

- Read only the smallest set required by the assigned task. Do not load all architecture files or historical receipts by default.
- CURRENT_CONTEXT is a convenience summary; if it conflicts with PROJECT_STATE, ACTIVE_QUEUE, RESEARCH_REGISTRY, or an exact Owner authorization, the relevant canonical source controls.
- PROJECT_STATE records observed status; ACTIVE_QUEUE records work admission and next actions. Neither creates authorization.
- PRODUCT_ROADMAP supersedes conflicting peer product recommendations but does not authorize implementation, live operations, trials, or release.
- RESEARCH_REGISTRY governs eligibility. A narrative report or test pass cannot promote a strategy.
- DECISION_LOG is append-only. Do not rewrite historical decisions to make them appear current.
- docs/archive/ and the pre-V2 snapshot are historical/rollback material, never current instructions. Historical section numbers embedded in dated records refer to the pre-V2 snapshot, not the compact V2 section numbering.

## Status vocabulary

IMPLEMENTED = code exists; ACCEPTED_OFFLINE = accepted only within offline scope; INSTALLED_STOPPED = installed and verified stopped; RUNTIME_UNVERIFIED = runtime behavior not proven; PLANNING_ACCEPTED = design accepted, execution not authorized; PARTIAL_ACCEPTANCE = only named scope accepted; HOLD = a prerequisite or integrity check failed; INCONCLUSIVE = evidence supports neither positive nor negative efficacy; LOCKED / DISABLED / DEFAULT_OFF = intentionally unavailable.

## Canonical checkpoint

See CURRENT_CONTEXT for the concise 2026-12-09 snapshot and PROJECT_STATE for exact evidence and limitations. Do not copy dated state into role bootstraps; keep those files role-focused and stable.
