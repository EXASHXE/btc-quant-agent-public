> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Documentation Index and Authority Map

Date: 2026-12-01 UTC
Status: CANONICAL NAVIGATION / M2_M3_F2B_CONTROLLER_CLOSEOUTS_COMPLETE / PERSONAL_MVP_PLANNING_ACCEPTED / GATE_B_C_LOCKED

This index identifies the active source for each governance and technical domain. The 2026-12-01 checkpoint supersedes earlier status snapshots. Historical evidence and older documents remain preserved.

## 1. Current core documents

| Domain | Canonical document | Authority |
|---|---|---|
| Current project status | [Active Checkpoint and Closeout Roadmap](V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md) | Accepted state, current permissions, gates and closeout |
| Personal MVP and Lean Gate B | [Owner-approved planning baseline](V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md#5-personal-mvp-scope-and-lean-gate-b-planning-baseline) | Scope cut, `LB-F01`–`LB-F05`, seven Lean Gate B scenarios and Gate C deferral |
| Current queue | [WEB Controller Handoff](V100_WEB_CONTROLLER_HANDOFF_20261201.md) | Accountable Controller, reviewer and next valid action |
| Implementation coverage | [Project Module Catalog and Goal Audit](V100_PROJECT_MODULE_CATALOG_AND_GOAL_AUDIT_20261201.md) | Complete RC3 inventory and operational KEEP, FREEZE and RETIRE dispositions |
| M2 independent QA | [M2 Post-Execution QA Receipt](V100_M2_POST_EXECUTION_QA_RECEIPT_20261201.md) | Sol's directly inspected M2 installed-stopped acceptance |
| Wave H reconciliation | [Wave H Execution Reconciliation](V100_WAVEH_EXECUTION_RECONCILIATION_20261201.md) | F2-B, A2-R-LITE, M2 and M3 evidence reconciliation |
| Wave H Controller closeouts | ../../../quant-qa-evidence/wave-h/20261201/controller-closeouts/ARCHIVE_INDEX.md | M2/M3/F2-B Neon Controller receipts and Sol M3 independent QA receipt |
| Gateway startup drift incident | [Unexpected Gateway Startup Drift](V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md) | Historical P0 observation plus M3 Owner-authorization reconciliation and G-03 open follow-up |
| Model routing | [V100 Quota-aware Model Routing](V100_QUOTA_AWARE_MODEL_ROUTING_20261130.md) | R4.1/R4.2 model, executor and effort routing |
| Resource policy | [V100 Resource Continuity Policy](V100_RESOURCE_CONTINUITY_POLICY_20261130.md) | R5 Light/Ordinary/Critical admission and serialization |
| Role and deliverable contract | [V100 WEB Role and Deliverable Contract](V100_WEB_ROLE_AND_DELIVERABLE_CONTRACT_20261130.md) | Role boundaries, QA/Worker/Controller receipt rules and copyability |

## 2. Active roles and entrypoints

| Domain | Canonical document | Authority |
|---|---|---|
| Active role matrix | [V100 Active Role Matrix](../roles/V100_ACTIVE_ROLE_MATRIX_20261201.md) | Shared role map and task accountability |
| Sol role definition | [ChatGPT GPT-6.2 Sol WEB Role](../roles/V100_CHATGPT_GPT6_SOL_INDEPENDENT_REVIEWER_20261130.md) | Sol WEB responsibilities |
| Neon role definition | [Gemini Neon WEB Role](../roles/V100_GEMINI_NEON_WEB_COMBINED_1A_0C_20261130.md) | Neon WEB responsibilities |
| New Sol WEB conversation | [Sol WEB Bootstrap](../docs-prompts/v1.0/V100_CHATGPT_SOL_WEB_1A_0C_20261201.md) | Read-only Sol Controller startup |
| New Neon WEB conversation | [Neon WEB Bootstrap](../docs-prompts/v1.0/V100_GEMINI_NEON_WEB_1A_0C_20261201.md) | Read-only Neon Controller startup |
| Separate WEB Worker | [GPT-6.2 WEB Engineering Worker Bootstrap](../docs-prompts/v1.0/V100_GPT62_WEB_ENGINEERING_WORKER_20261201.md) | Bounded Owner-authorized execution only |

## 3. Supporting technical authorities

| Domain | Canonical support |
|---|---|
| Native Hermes active agent | [V100 Native Hermes Active Agent](../architecture/V100_NATIVE_HERMES_ACTIVE_AGENT_20261201.md) |
| Strategy runtime and quantitative research | [V100 Strategy Runtime and Research](../architecture/V100_STRATEGY_RUNTIME_AND_RESEARCH_20261201.md) |
| Three-layer API and permission architecture | [V100 Three-layer API Architecture](../architecture/V100_THREE_LAYER_API_ARCHITECTURE_20261201.md) |
| Research eligibility | [Research Registry](../../../RESEARCH_REGISTRY.md) |
| T3 dispatch and thread continuity | V080 T3 Owner-confirmed dispatch protocol, retained as historical durable controls |
| Documentation branch policy | V080 Documentation branch policy, retained as historical; this index and current Owner decisions control status |

## 4. Authority precedence

1. A newer explicit Owner decision controls only its named scope.
2. The Active Checkpoint controls current project status and gate state.
3. The WEB Controller Handoff controls task ownership and immediate queue.
4. R4 routing and R5 resource policy control prospective executor, effort and resource selection.
5. The WEB Role and Deliverable Contract controls role separation and receipt requirements.
6. Role definitions describe responsibilities; bootstraps are entrypoints and must mirror current policies.
7. Architecture and research documents govern technical domains subject to the Active Checkpoint.
8. Earlier V100/V080/V070 documents are historical unless explicitly referenced for an unchanged durable rule.

A proposal, artifact hash, peer review, external approval artifact or role appointment is not automatically an operational grant. If authority is missing or contradictory, mark HOLD; do not choose the convenient interpretation.

## 5. Status vocabulary

- ACCEPTED_OFFLINE: accepted only for the named offline scope.
- ACCEPTED_ISOLATED_SMOKE_ONLY: accepted only for the named isolated temporary-profile test.
- ACCEPTED_INSTALLED_STOPPED: installed and verified stopped; not runtime proven.
- `WORKER_DELIVERED` records the Worker handoff.
- `INDEPENDENT_QA_ACCEPTED` records the independent review verdict for the named scope.
- `CONTROLLER_ACCEPTED` records the accountable Controller's closeout for the named scope.
- `OWNER_AUTHORIZED` records the explicit Owner grant for the named scope. A planning grant covers planning only.
- WORKER_DELIVERED_QA_PENDING: Worker handoff exists; independent review incomplete.
- ACCEPTED_WITH_BOUNDED_CORRECTIONS: scoped review accepted with named corrections.
- BLOCKED_WITH_EVIDENCE: task returned a supported blocker; not a PASS.
- PROPOSED / NOT_DISPATCHED: planning only.
- OWNER_AUTHORIZATION_REQUIRED: exact Owner decision missing.
- LOCKED / HARD_STOP: prohibited until prerequisites and authorization are satisfied.
- NOT_RUN / NOT_VERIFIED / UNKNOWN: no positive claim may be inferred.

## 6. Current-state summary

M2 is closed within the installed-stopped scope. M3 Option A is separately authorized and closed as ready for Gate B preparation. The P0 startup provenance is reconciled (`G-01` and `G-02` closed), `G-03` reliability warnings remain open for separate Owner-authorized work, and `G-04` continues to bar Gate B/C execution. In-process runtime remains `RUNTIME_UNVERIFIED`. The 39-GET preflight was offline `STAGE4A_DRY` only. See the [Wave H receipts and seals](V100_WAVEH_EXECUTION_RECONCILIATION_20261201.md) and the [historical incident addendum](V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md#reconciliation--closure-addendum-2026-12-01).

F2-B is closed as single-use sealed DEV evidence under its separate Owner grant. `B03-ISSUE` remained binding-only. The scientific result is `BLIND_INSUFFICIENT_POWER / INCONCLUSIVE`, with `M_global=19`, `DSR increment=0`, `HOLDOUT_LOCKED` and `NO_CANDIDATE_PROMOTED`. The single-use grant is exhausted.

The Owner approved `ARCH-DECISION-NEON-PERSONAL-MVP-CUT-20261201` for planning at `2026-12-01T04:39:42Z`. `QA-RECEIPT-SOL-PERSONAL-MVP-CUT-20261201` accepted it with `ACCEPTED_WITH_BOUNDED_SPEC_CORRECTIONS` (`LB-F01`–`LB-F05`). `LB-F01` preserves all manifest-verified RC3 files, including `quant_research` and `run_analysis.py`, with zero RC3 code edits or physical removal. Seven Lean Gate B scenarios (`LB-01`–`LB-07`) replace the 22-scenario `C01-R1` planning suite. All 12 Gate C scenarios are deferred to optional Phase 2. Gate B/C execution remains `UNAUTHORIZED` pending Wave 1 specification QA and a separate explicit Owner grant.

