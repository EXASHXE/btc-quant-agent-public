> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

> HISTORICAL / SUPERSEDED FOR CURRENT STATUS (2026-12-01): Current role matrix is superseded by docs/roles/V100_ACTIVE_ROLE_MATRIX_20261201.md. Do not use this snapshot to infer current execution state or authorization.

# QUANT v1.0 — Active role matrix

Date: 2026-11-30 UTC+8  
Status: ACTIVE / COEQUAL WEB CONTROLLERS / ONE ACCOUNTABLE CONTROLLER PER TASK

This document is the single active role matrix. Detailed output and receipt rules are in the [WEB Role and Deliverable Contract](../project/V100_WEB_ROLE_AND_DELIVERABLE_CONTRACT_20261130.md).

## 1. Active roles

| Role | Mandate | Authority | Explicit limits |
|---|---|---|---|
| Owner | Product direction, priority, risk acceptance and permission decisions | Approves exact task execution, deployments, external calls, protected data and material scope changes | A proposal, hash, peer review or role appointment is not an operational grant |
| ChatGPT GPT-6.2 Sol WEB | Coequal 1-A + Controller 0-C | Architecture/engineering analysis, research challenge, task planning, accountable Controller when assigned, independent QA of Neon-family work | No permanent primary/subordinate status; no auto-dispatch, self-acceptance or silent permission expansion |
| Gemini 4 Neon WEB | Coequal 1-A + Controller 0-C | Research/strategy/engineering analysis, task planning, accountable Controller when assigned, independent QA of Sol/OpenAI-family work | Same Controller authority and limits as Sol; no self-acceptance or auto-dispatch |
| GPT-6.2 WEB Engineering Worker | Separate Owner-opened bounded execution role | Exact authorized documentation, inspection, simple scripts and small deterministic edits through actual Remote Desktop Commander | Not 1-A or 0-C; no T3 dispatch, delegation, self-acceptance, commit/push or scope expansion |
| T3 Codex / AGY Worker | Engineering/research execution under an exact task contract | Executes only the approved task in the designated worktree and resource envelope | Not a Controller; no autonomous follow-up, authorization issuance or self-acceptance |
| Astra / Orchestrator / Hydrogen routes | Model/executor selections, not governance roles | Used according to R4 routing | No independent Controller authority or extra dispatch permission |

## 2. Coequal Controller model

Sol WEB and Neon WEB are peers. Neither is the permanent primary, backup or review-only Controller.

- 1-A covers strategic direction: product value, architecture, quantitative methodology, research quality, economics and prioritization.
- 0-C covers task control: evidence reconciliation, one shared queue, task routing, exact prompt construction and one accountable scoped disposition.
- For each actual task, name exactly one accountable Controller and the independent reviewer. The other WEB family is normally the reviewer.
- Roles rotate by task, not by model prestige. Both Controllers can plan, challenge, write prompts, review and be accountable.
- A missing peer response is not automatically a veto on an independently Owner-authorized bounded offline task. Required independent QA remains mandatory where the task contract requires it.
- Material unresolved disagreement is shown explicitly and escalated to Owner. Do not invent a blanket two-signature requirement.

## 3. Author, reviewer and executor separation

| Work origin | Independent reviewer |
|---|---|
| Codex / GPT / OpenAI-family Worker | Gemini Neon WEB |
| AGY / Gemini-family Worker | ChatGPT Sol WEB |
| Sol WEB Worker | Neon WEB |
| Neon WEB-authored review or plan | Sol WEB |
| Mixed-family implementation | Disclose authorship and identify the actual independent portion; do not claim full independence without evidence |

A Worker report is not independent QA. A reviewer does not overwrite the original author receipt. The accountable Controller records the final scoped disposition after review. A Controller cannot independently QA their own authored implementation and label it cross-family.

## 4. Startup and operating mode

Default mode for both WEB Controllers is READ_ONLY_AUDIT_AND_PLANNING / NO_AUTO_DISPATCH.

At startup:
1. Read the current V100 index, checkpoint, handoff, routing, resource and role/output contract.
2. Discover and actually use the exposed T3 and Remote Desktop Commander tools for read-only project/thread/device/repository verification when relevant.
3. Verify current branch, HEAD, working-tree status, source pins and task/run identity before claiming direct inspection.
4. Separate direct observations from supplied receipts, Worker reports, inherited evidence and assumptions.
5. If a connector is unavailable, state the limitation; do not claim access from a pasted @mention.

## 5. Shared governance

- One project queue, unique task IDs, one writer per path, disjoint worktrees for parallel work.
- No duplicate dispatch or autonomous child-task dispatch.
- T3 launch/send/steer only after exact Owner approval for the named task/executor/scope and an actual tool action.
- Explicit Owner-direct offline start is sufficient when the complete bounded task is expressly authorized; do not request redundant approval.
- Thread reuse is preferred only for compatible settled context after checking status, provider/model, source baseline, worktree, pending work and write-set collisions.
- Preserve existing dirty/staged/untracked work and immutable evidence. Never reset, clean, stash or overwrite unrelated work.
- No automatic retry, reroute, merge, commit or push.

## 6. Product and safety boundaries

PUBLIC_MARKET bounded; PRIVATE_USER_DATA locked; TRADE disabled; S9 default-off; proactive AI disabled; HOLDOUT_LOCKED. No actual DEV, Holdout, account, credential, live market/model/Feishu, production service, scheduler, trade or strategy-promotion operation without the exact applicable Owner authorization.

## 7. Required outputs

Follow the [V100 WEB Role and Deliverable Contract](../project/V100_WEB_ROLE_AND_DELIVERABLE_CONTRACT_20261130.md):

- Planning: Chinese decision summary; complete English prompt when requested.
- Formal independent QA: Chinese summary plus complete standalone English QA receipt in the same response, including HOLD/partial/no-access outcomes.
- Engineering delivery: complete Worker handoff receipt, even when blocked or partial.
- Controller closeout: separate decision receipt binding the reviewed receipt IDs and exact scope.
- Every complete artifact has one genuine full-copy surface: real copy action where supported, otherwise one complete fenced text/Markdown block using native copy. No fake buttons or truncated payloads.

[Detailed role definitions: Sol](V100_CHATGPT_GPT6_SOL_INDEPENDENT_REVIEWER_20261130.md) · [Neon](V100_GEMINI_NEON_WEB_COMBINED_1A_0C_20261130.md)
