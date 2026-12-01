> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

> HISTORICAL / SUPERSEDED FOR CURRENT STATUS (2026-12-01): Current navigation is superseded by docs/project/V100_DOCUMENTATION_INDEX_20261201.md. Do not use this snapshot to infer current execution state or authorization.

# QUANT v1.0 — Documentation index and authority map

Date: 2026-11-30 UTC+8  
Status: CANONICAL NAVIGATION / V100 ACTIVE DOCUMENT SET

This index identifies the single active document for each governance domain. Do not treat historical snapshots, old bootstrap files or a prompt's copied checkpoint as a competing authority.

## 1. Core document set — 12 canonical documents

### Project governance and current state

| # | Canonical document | Authority |
|---:|---|---|
| 1 | [V100 Active Checkpoint and Closeout Roadmap](V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261130.md) | Current accepted state, gates, dependencies and next priorities |
| 2 | [V100 WEB Controller Handoff](V100_WEB_CONTROLLER_HANDOFF_20261130.md) | Current accountable Controller, independent reviewer, queue and handoff |
| 3 | [V100 Quota-aware Model Routing](V100_QUOTA_AWARE_MODEL_ROUTING_20261130.md) | R4.1/R4.2 executor/model/effort routing |
| 4 | [V100 Resource Continuity Policy](V100_RESOURCE_CONTINUITY_POLICY_20261130.md) | R5 Light/Ordinary/Critical admission and serialization |
| 5 | [V100 WEB Role and Deliverable Contract](V100_WEB_ROLE_AND_DELIVERABLE_CONTRACT_20261130.md) | Role boundaries, QA/Worker/Controller receipts and copyability |
| 6 | [V100 Documentation Index](V100_DOCUMENTATION_INDEX_20261130.md) | Navigation and precedence rules |

### Active role definitions

| # | Canonical document | Authority |
|---:|---|---|
| 7 | [V100 Active Role Matrix](../roles/V100_ACTIVE_ROLE_MATRIX_20261130.md) | Shared role map and task accountability |
| 8 | [V100 ChatGPT GPT-6.2 Sol WEB Role](../roles/V100_CHATGPT_GPT6_SOL_INDEPENDENT_REVIEWER_20261130.md) | Sol WEB Controller role |
| 9 | [V100 Gemini Neon WEB Role](../roles/V100_GEMINI_NEON_WEB_COMBINED_1A_0C_20261130.md) | Neon WEB Controller role |

### Active new-chat and execution entrypoints

| # | Canonical document | Authority |
|---:|---|---|
| 10 | [V100 Sol WEB Bootstrap](../docs-prompts/v1.0/V100_CHATGPT_SOL_WEB_1A_0C_20261130.md) | New Sol WEB Controller conversation |
| 11 | [V100 Neon WEB Bootstrap](../docs-prompts/v1.0/V100_GEMINI_NEON_WEB_1A_0C_20261130.md) | New Neon WEB Controller conversation |
| 12 | [V100 GPT-6.2 WEB Engineering Worker Bootstrap](../docs-prompts/v1.0/V100_GPT62_WEB_ENGINEERING_WORKER_20261130.md) | Separate Owner-opened bounded WEB Worker |

## 2. Supporting technical authorities

| Domain | Canonical support |
|---|---|
| Native Hermes / active agent | [V100 Native Hermes Active Agent](../architecture/V100_NATIVE_HERMES_ACTIVE_AGENT_20261128.md) |
| Strategy runtime and research | [V100 Strategy Runtime and Research](../architecture/V100_STRATEGY_RUNTIME_AND_RESEARCH_20261128.md) |
| Research eligibility and machine-readable registry policy | [Research Registry](../../../RESEARCH_REGISTRY.md) |
| Three-layer API and permissions | [V100 Three-layer API architecture](../architecture/V100_THREE_LAYER_API_ARCHITECTURE_20261130.md) |
| T3 dispatch and thread continuity | [V080 T3 Owner-confirmed dispatch protocol](V080_T3_OWNER_CONFIRMED_REMOTE_DISPATCH_20261126.md), historical source with durable controls retained |
| Documentation branch policy | [V080 Documentation branch policy](V080_DOCUMENTATION_BRANCH_POLICY_20261118.md), historical source; this index and the current Owner instruction control current status |

## 3. Authority and precedence

Apply the following order when sources appear to conflict:

1. A newer explicit Owner decision or exact task authorization controls only the scope it names.
2. The active checkpoint controls current project status and gate state.
3. The WEB Controller handoff controls task ownership, reviewer and immediate queue.
4. R4 routing and R5 resource policy control prospective executor/effort/resource selection.
5. The WEB Role and Deliverable Contract controls role separation, QA, receipts and handoff format.
6. V100 role definitions explain responsibilities; V100 bootstraps are entrypoints that must mirror, not override, the active policies.
7. Architecture and research documents govern their technical domains, subject to current checkpoint status.
8. V080/V070/V0.6 documents and earlier dated V100 snapshots are historical unless explicitly referenced for an unchanged durable rule.

A task-specific prompt may narrow a general policy but must not silently relax global safety boundaries. If two current sources conflict or the required authority is missing, mark HOLD and ask the accountable Controller/Owner; do not choose the convenient interpretation.

## 4. Status vocabulary

- ACCEPTED_OFFLINE: accepted only for the named offline scope.
- WORKER_DELIVERED_QA_PENDING: worker handoff exists; independent review not complete.
- ACCEPTED_WITH_BOUNDED_CORRECTIONS: contract/review accepted subject to named corrections; not equivalent to execution acceptance.
- BLOCKED_WITH_EVIDENCE: a task was performed and returned a supported blocker; not a PASS.
- PROPOSED / NOT_DISPATCHED: planning only.
- OWNER_AUTHORIZATION_REQUIRED: exact Owner decision still missing.
- LOCKED / HARD_STOP: prohibited until the specified prerequisites and authorization are satisfied.
- NOT_RUN / NOT_VERIFIED / UNKNOWN: no positive claim may be inferred.

## 5. Naming and document lifecycle

- Current v1.0 governance, role and bootstrap documents use the V100 prefix.
- Canonical active filenames use the pattern V100_<DOMAIN>_<TOPIC>_YYYYMMDD.md.
- V080/V070/V0.6 files remain unchanged as historical provenance unless a bounded navigation banner or compatibility pointer is required.
- Keep one active document per domain. Do not duplicate full project status into role documents; link to the checkpoint and handoff.
- When superseded, an older file must clearly say HISTORICAL / SUPERSEDED and link to the current canonical document.
- Update this index and README/AGENTS whenever a canonical path changes.

## 6. Current state summary

Wave G offline integration/release is accepted. RC3 commit c6d0ea8b79ba14b13a182a03164a2505e0239e27 remains NOT_DEPLOYED. A2-I PREP Run14 is accepted but inactive. P2-H custom C/seccomp work is sunset and archived; A2-R-LITE is a proposed bounded one-shot isolated smoke test, not dispatched. F2-B contract review is accepted with bounded corrections, but real DEV execution is HARD STOP. C01-R1 is specification-only; 22 scenarios are unexecuted. PUBLIC_MARKET bounded; PRIVATE_USER_DATA locked; TRADE disabled; HOLDOUT_LOCKED; M_global=19; DSR increment=0.

[The checkpoint and handoff contain the complete current state and exact evidence references.]
