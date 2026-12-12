# QUANT Documentation Index — V2

**Purpose:** One authoritative source per information class; selective reading by task. Latest reconciled checkpoint: 2026-12-12 (UTC+08).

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

## Choose the relevant 2.0 reading path

| Lane | Read first | Use for |
|---|---|---|
| Infrastructure 2.0 | [INFRA20_CONTRACTS](architecture/INFRA20_CONTRACTS.md) and [Product roadmap](project/PRODUCT_ROADMAP.md) | G0/WP scope; API, Terminal, push, AI and cutover contracts. Compare the target with the installed legacy runtime in CURRENT_CONTEXT. |
| Research 2.0 | [Locked blueprint V1.2](project/STRATEGY_RESEARCH_2_0_BLUEPRINT.md) + [Astra V1.1 Full Spec](project/STRATEGY_RESEARCH_2_0_BLUEPRINT_V1_1_FULL.md), then the relevant [Charter](project/STRATEGY_RESEARCH_2_0_CHARTER.md) and [Registry](RESEARCH_REGISTRY.md) sections | Authoritative spec = `V1.1 Full + Explicitly Approved V1.2 Amendments`. Never infer missing formulas or feature units from summaries; separate exploratory evidence from qualification and Research 1.0 history from new trial accounting. |
| Cross-lane handoff | [Strategy/runtime boundary](architecture/STRATEGY_RUNTIME_AND_RESEARCH.md#research-20-and-infra-20-handoff) and [StrategyPluginV2 contract](architecture/INFRA20_CONTRACTS.md#72-research-20-strategypluginv2-additive-abi-wp-5-b15) | Exchange exact source/data pins, schema, feature parity and acceptance evidence. A scientific result does not by itself enable a runtime strategy. |

## Authority map

| Information | Canonical source | Rule |
|---|---|---|
| Compact new-chat context | [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) | Derived snapshot; points to detailed evidence |
| Detailed current status | [PROJECT_STATE](project/PROJECT_STATE.md) | Evidence-backed status, accepted scope, limitations, current invariants |
| Live tasks | [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Sole active queue and next valid actions |
| Product decisions | [PRODUCT_ROADMAP](project/PRODUCT_ROADMAP.md) | Owner product baseline; never grants execution |
| Research qualification | [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) and machine-readable registry | Sole research eligibility authority |
| Strategy Research 2.0 charter | [STRATEGY_RESEARCH_2_0_CHARTER](project/STRATEGY_RESEARCH_2_0_CHARTER.md) | Owner-finalized 2.0 methodology, data pools, Feature Parity pre-audit, and Phase 0–4 roadmap; not a task dispatch or Holdout grant |
| Strategy Research 2.0 blueprint (V1.2 amendments & index) | [STRATEGY_RESEARCH_2_0_BLUEPRINT](project/STRATEGY_RESEARCH_2_0_BLUEPRINT.md) | Owner-locked V1.2 baseline & spec-drift reconciliation (`BLUEPRINT-QUANT-R20-V1.2-LOCKED`): authoritative amendments (`NB-01..NB-06`, `ADV-01`), reconciled `DRIFT-01..48` definitions, and `X1 -> X2 -> X5 -> X3 -> X4` roadmap; not a trial or trading grant |
| Strategy Research 2.0 blueprint (V1.1 full spec) | [STRATEGY_RESEARCH_2_0_BLUEPRINT_V1_1_FULL](project/STRATEGY_RESEARCH_2_0_BLUEPRINT_V1_1_FULL.md) | Lossless verbatim Astra V1.1 technical specification (`BLUEPRINT-QUANT-R20-A00-ASTRA63-V1.1`); controls all unmodified mathematical, feature, statistical, ML, and Part II definitions (`V1.1 Full + Explicitly Approved V1.2 Amendments`). Historical V1.0 archived under `docs/archive/legacy/project/` |
| Runtime data consolidation | [RUNTIME_DATA_CONSOLIDATION](architecture/RUNTIME_DATA_CONSOLIDATION.md) | Deployed 9-domain production SQLite topology (`f0e8e9e`) and isolation boundaries |
| Historical decisions | [DECISION_LOG](project/DECISION_LOG.md) | Append-only decisions, receipts, and evidence references |
| Permissions | [AUTHORITY_AND_BOUNDARIES](governance/AUTHORITY_AND_BOUNDARIES.md) | Owner authority, API layers, hard boundaries |
| Roles and artifacts | [ROLE_AND_DELIVERABLE_CONTRACT](governance/ROLE_AND_DELIVERABLE_CONTRACT.md) | Controller/Worker/QA, thread lifecycle, delivery and UI rules |
| Routing and resources | [MODEL_AND_RESOURCE_ROUTING](governance/MODEL_AND_RESOURCE_ROUTING.md) | Codex/AGY routing, staggered dispatch, cache caveats, R5 |
| Architecture | [System overview](architecture/SYSTEM_OVERVIEW.md), [INFRA-2.0 contracts](architecture/INFRA20_CONTRACTS.md), [Hermes](architecture/HERMES_INTEGRATION.md), [Strategy/Research](architecture/STRATEGY_RUNTIME_AND_RESEARCH.md), [Trade contract](architecture/TRADE_EXECUTION_CONTRACT.md) | Design and implementation contracts; not status or permission |
| Module inventory | [MODULE_CATALOG](project/MODULE_CATALOG.md) | Current four-package Core Base counts and boundaries |
| Historical archive | [Archive index](archive/README.md) | Superseded v1.4/V2-migration/Hybrid-ML-V1/SCI-03 docs and snapshots; historical only |

## Reading and conflict rules

- Read only the smallest set required by the assigned task. Do not load all architecture files or historical receipts by default.
- CURRENT_CONTEXT is a convenience summary; if it conflicts with PROJECT_STATE, ACTIVE_QUEUE, RESEARCH_REGISTRY, or an exact Owner authorization, the relevant canonical source controls.
- PROJECT_STATE records observed status; ACTIVE_QUEUE records work admission and next actions. Neither creates authorization.
- PRODUCT_ROADMAP supersedes conflicting peer product recommendations but does not authorize implementation, live operations, trials, or release.
- RESEARCH_REGISTRY governs eligibility. A narrative report or test pass cannot promote a strategy.
- DECISION_LOG is append-only. Do not rewrite historical decisions to make them appear current.
- `docs/archive/` and `pre-v2-snapshot-20261208/` are historical/rollback material, never current instructions.

## Status vocabulary

IMPLEMENTED = code exists; ACCEPTED_OFFLINE = accepted only within offline scope; INSTALLED_STOPPED = installed and verified stopped; RUNTIME_UNVERIFIED = runtime behavior not proven; PLANNING_ACCEPTED = design accepted, execution not authorized; PARTIAL_ACCEPTANCE = only named scope accepted; HOLD = a prerequisite or integrity check failed; INCONCLUSIVE = evidence supports neither positive nor negative efficacy; LOCKED / DISABLED / DEFAULT_OFF = intentionally unavailable.

## Canonical checkpoint

See CURRENT_CONTEXT for the current branch, release and operational snapshot and PROJECT_STATE for exact evidence and limitations. Do not copy dated state into role bootstraps; keep those files role-focused and stable.
