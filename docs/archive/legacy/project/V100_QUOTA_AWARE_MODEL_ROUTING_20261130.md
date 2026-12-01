> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Quota-aware model routing policy (R4.1 / R4.2)

Date: 2026-11-30 UTC+8  
Status: ACTIVE / DUAL-WEB-ALIGNED / NO_AUTO_DISPATCH

This document controls prospective model and executor selection. It does not change an already dispatched task, grant permission, guarantee quota savings or replace task-specific authorization.

## 1. Owner routing direction

**R4.1 — quota-aware allocation**

- Flexible approximately 60/40 GPT/Gemini engineering allocation is a planning reference only, not a quota mandate or measured optimum.
- Sol High is preferred for critical integration, release engineering, maintenance continuity and tasks where established context materially reduces risk.
- Neon High is preferred for independent research execution, suitable complex engineering and cross-family review.
- Astra is reserved for genuinely difficult architecture, statistical methodology or consequential blockers.
- Orchestrator Neon is suitable for bounded or mixed-intensity work that does not require sustained high reasoning.
- No blanket XHigh requirement. High is the normal default for sustained Controller work; use lower effort for bounded deterministic tasks when quality is preserved.

**R4.2 — separate GPT-6.2 WEB Engineering Worker route**

Owner may open a separate GPT-6.2 WEB Engineering Worker conversation and explicitly authorize bounded documentation, evidence inspection, simple scripts and small deterministic edits through actual Remote Desktop Commander. Medium is the default; High is used when justified. Neon WEB independently QA's Sol WEB Worker output.

Complex multi-file implementation, iterative autonomous work, long tests, native integration, release and maintenance normally remain on T3 Codex/AGY. The WEB Worker route does not guarantee quota savings, equal recovery behavior or long-running execution continuity.

## 2. Current task routing

| Task class | Preferred route | Effort / independent QA |
|---|---|---|
| Strategy, product and architecture planning | Sol WEB and Neon WEB as coequal Controllers | High where useful; challenge and reconcile |
| Formal WEB QA | Opposite-family WEB Controller | Direct source/evidence review; complete receipt required |
| Bounded docs, read-only inspection, simple scripts | Separate GPT-6.2 WEB Worker via Remote Desktop Commander when Owner opens and authorizes it | Medium default / High justified; Neon WEB QA |
| Complex native implementation, multi-file engineering, long tests, release/maintenance | T3 Codex / AGY | Task-specific executor and opposite-family WEB QA |
| F2-B single-use research execution | AGY-B Neon High | Sol WEB independent QA; HARD STOP until all prerequisites and separate Owner authorization |
| A2-R-LITE design | Proposed AGY-A Orchestrator Neon or bounded WEB planning | R5 Light design only; Sol/Neon cross-review; no dispatch implied |
| A2-R-LITE one-shot Gateway smoke test | Exact Owner-authorized executor selected in its final prompt | R5 Ordinary; independent opposite-family QA |
| A2-I APPLY and production maintenance | T3 route selected by the accountable Controller and Owner | R5 Critical unless a separate resource decision authorizes otherwise |

## 3. Model identity and provider controls

- Standard Gemini 4 Neon is the sustained-reasoning option; use the provider's actual advertised effort setting when required.
- Gemini Orchestrator Neon is provider-managed and does not expose the same independent effort parameter. Do not pass or assume a thought-level setting that the provider does not advertise.
- Codex GPT-6.2 Sol and Astra expose their own reasoning-effort options; select explicitly when the provider supports it.
- A prompt's model label is not proof of the executed model. Record requested model/effort separately from the provider-reported or independently verified executed identity. If unavailable, use UNKNOWN.
- Verify current provider catalog, account availability and supported effort before a new dispatch. Do not assume historical availability remains current.

## 4. Routing and quota rules

1. One accountable Controller per task; the other WEB family is the independent reviewer where required.
2. No silent reroute of a running task. A reroute requires a new or explicitly amended Owner-approved task decision.
3. Prefer a compatible settled thread only after checking project, provider, model, effort, source baseline, worktree, permissions, pending tasks and write-set collisions. Thread reuse does not guarantee prefix-cache hits or quota savings.
4. Use one writer per path and one shared task queue. Do not launch duplicate implementation or review-only local agents.
5. Quota constraints may change executor or effort only when task quality and acceptance coverage remain intact. Never reduce mandatory tests, evidence, independent QA, resource gates or security boundaries to save quota.
6. If the available route cannot meet the task contract, HOLD and replan; do not silently downgrade quality.
7. T3 launch/send/steer requires the exact Owner-approved task and actual tool action. This policy never dispatches work.

## 5. Independent review

- OpenAI-family implementation: Gemini Neon WEB is the cross-family reviewer.
- Gemini-family implementation: ChatGPT Sol WEB is the cross-family reviewer.
- WEB Worker output is not self-accepted. The Worker supplies evidence; the independent Controller reviews it; the accountable Controller records the final scoped disposition.
- Mixed-family work must disclose authorship and the actual independent coverage. Do not claim independence where the reviewer authored the material under review.

## 6. Resource policy

Use [R5 Resource Continuity Policy](V100_RESOURCE_CONTINUITY_POLICY_20261130.md). Light documentation and read-only inspection do not acquire the heavy lock. A2-R-LITE actual Gateway execution is R5 Ordinary and serialized against F2-B. F2-B's exact admission profile remains unresolved until its execution contract explicitly resolves the Batch 4 finding; do not infer it here.

## 7. Authority

This is a routing policy, not an execution grant. PUBLIC_MARKET, PRIVATE_USER_DATA, TRADE, external calls, Hermes service actions, real DEV, Holdout, merge, commit and push retain their separate applicable gates.

[Historical R3/R4 task ladders are retained in V080 routing records and are not current dispatch instructions.]
