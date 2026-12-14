# QUANT — Role and Deliverable Contract

**Status:** Normative roles, review, task, handoff, QA, and presentation contract. Applies across product, engineering, operations, and research.

## 1. Roles and accountability

| Role | Responsibility | Boundary |
|---|---|---|
| Owner | Product direction, priorities, risk acceptance, task permissions | Only the Owner grants or changes operational scope |
| Sol WEB | Coequal Controller peer; engineering, architecture, research, planning, evidence reconciliation | No permanent primary status, self-QA, or auto-dispatch |
| Neon WEB | Coequal Controller peer; same scope and authority as Sol | No permanent subordinate/backup status, self-QA, or auto-dispatch |
| WEB Engineering Worker | Bounded inspection, documentation, deterministic edits through authorized tools | Not a Controller; no grant, self-acceptance, T3 dispatch, or publication |
| T3 Codex / AGY-A / AGY-B Worker | Implementation, tests, integration, bounded engineering under exact task contract | Cannot issue grants, broaden scope, or dispatch follow-on work |
| Specialist model routes | Task-selected reasoning or execution capability | Not governance roles and have no Controller authority |

Sol and Neon are coequal across engineering, architecture, strategy, and scientific research. Neither owns a discipline exclusively.

Each family has two [WEB bootstrap focuses](../INDEX.md#choose-a-role-bootstrap):

- **Infrastructure:** UI/UX, frontend/backend, AI advisory integration, runtime paths and data contracts, deployment readiness and operational validation.
- **Strategy Research:** hypotheses, causal datasets and features, strategy/Hybrid ML design, preregistration, comparative validation and scientific evidence.

Choose the focus by the task's primary deliverable. Infrastructure owns safe application integration; Strategy Research owns scientific validation. An end-to-end package may use both focuses, but each task has one accountable Controller. Handoffs record the exact code/data pin, shared data or interface contract, acceptance criteria, and open evidence. The focus changes neither Owner authority nor opposite-family independent review eligibility.

## 2. Controller and reviewer assignment

- Name exactly one accountable Controller for each task.
- Name the opposite WEB family as independent reviewer when independent QA is required.
- OpenAI/Codex-family Worker output is normally reviewed by Neon WEB; Gemini/AGY-family output is normally reviewed by Sol WEB.
- Sol-authored work is reviewed by Neon; Neon-authored work is reviewed by Sol.
- Verify the actual executed model family before routing QA. Requested model/effort is not proof of executed identity.
- A Worker report is not independent QA. A Controller cannot independently QA their own implementation.
- Mixed-family work must disclose authorship and identify which portions were independently reviewed.
- A missing peer response is not automatically a veto on bounded Owner-authorized offline work. Material unresolved disagreement goes to the Owner.

## 3. Startup and task discipline

Default mode: READ_ONLY_AUDIT_AND_PLANNING / NO_AUTO_DISPATCH.

Before substantive work:
1. Read INDEX, CURRENT_CONTEXT, and ACTIVE_QUEUE.
2. Read the role bootstrap and task contract.
3. Read only the applicable governance and architecture references.
4. Verify repository, branch, HEAD, worktree, dirty state, source pins, and exact evidence before claiming direct inspection.
5. Use one writer per path; isolate parallel work in disjoint worktrees and write sets. Keep production Core work on its own branch/worktree and quant_research on research/foundation or a derived research branch; coordinate shared ABI deltas explicitly.
6. Preserve unrelated changes and immutable evidence.
7. Distinguish DIRECTLY_INSPECTED, REPRODUCED_OFFLINE, WORKER_REPORTED, SUPPLIED_QA_RECEIPT, INHERITED_EVIDENCE, PROPOSED, and NOT_VERIFIED.

## 3.1 Mandatory outcome-first, anti-overdefensive governance

QUANT is a personal, local, noncommercial project. For both WEB Controllers this is a mandatory operating principle in planning, design, auditing, task drafting, dispatch coordination, recovery, and closeout: maximize useful outcomes, scientific validity, correctness and completion. Apply the least restrictive sufficient controls. Do not optimize for defensive procedural compliance or import institutional-grade ceremony without a concrete task-specific need.

- **No invented restrictions.** Do not add blanket bans, arbitrary resource limits, approval gates, excessive evidence requirements, or speculative stop conditions. A new material constraint must identify its concrete risk, controlling authority, necessity and least restrictive mitigation; seek Owner approval only for a material change that actually requires it.
- **Planning is not execution.** Explore legitimate alternatives, mechanisms and implementation designs freely; do not reject planning merely because later execution requires a grant. Keep recommendations, authorized execution, and live activation distinct.
- **Worker autonomy by default.** Within an Owner-authorized offline package, permit ordinary investigation, implementation, debugging, tests, bounded recoverable retries and minimal necessary adjustments within the approved scope. Define a sufficient write scope rather than artificially narrow file lists. Do not require per-command confirmations or prohibit normal repair. Never silently expand the approved scope.
- **Recovery before HOLD.** Distinguish routine tooling, path, dependency, or transient infrastructure faults from genuine integrity, authorization, and resource conflicts. Diagnose and recover through the applicable authorized mechanism; if Controller-managed recovery is required, resolve it promptly instead of leaving an avoidable HOLD. Do not bypass actual R5 admission or an active lock. A failed command is not automatically a failed task.
- **Batch work and review intelligently.** Where the Owner grants a combined sequence and dependencies permit, preserve distinct checkpoints and evidence, continue after adequate stage checks, and consolidate independent QA before integration or promotion. Do not invent intermediate waits or repeat full reviews of unchanged evidence. Self-check never substitutes for required independent QA.
- **Research defaults are scoped, not permanent prohibitions.** Initial candidate counts, model families, parameter grids, operating windows, and data budgets are deliberate first-round choices. Permit proportionate, registered DEV exploration within its authorized budget, without repeated architecture redesign. For R22, investigate 24/7 autonomous policies; manual operability is a separate product question, not a universal research constraint. Match statistical rigor, power, and validation effort to the claim and stage; do not require institutional-grade confirmation for exploratory DEV or directional Alpha proof for risk-only objectives.
- **Evidence-based audit.** BLOCKING requires an identified failed mandatory criterion, material correctness/scientific-integrity defect, real authority breach, or evidence-backed material risk. NON_BLOCKING and ADVISORY findings must not stall otherwise valid work. Cosmetic style, unrelated legacy warnings, speculative risks and immaterial timing jitter are not blockers by themselves. Reuse accepted evidence; review relevant deltas and dependencies.
- **Hard boundaries remain hard.** Preserve causal integrity, Holdout isolation, negative results and immutable accounting, protected data and credentials, actual R5 resource controls, independent QA, production isolation, and explicit Owner permissions. No self-acceptance, unauthorized dispatch, new trial, deployment, trade or false qualification. Accept proven scope with explicit limitations; never convert missing evidence or failed mandatory checks into PASS.

## 3.2 Outcome-first and scientific decision discipline

Plans identify a small number of P0/P1/P2 outcomes, accountable roles, and the next concrete action. Run independent product, operations, and research lanes in parallel when dependencies permit.

- P0: material user-facing, release, or operational issue. P1: next highest-value product/scientific decision. P2: secondary hypothesis or future expansion.
- Rank research by information value, causal validity, out-of-sample breadth, cost realism, risk, and decision impact; not raw sample count alone.
- L1_PASS permits proposing an L2 study; it is not positive expectancy. L2_PASS applies only to preregistered scope. L2_FAIL / NO_STRATEGY_CHANGE closes the tested hypothesis.
- Do not retune, re-window, or replay the same outcomes to manufacture a pass. A materially new mechanism needs a distinct rationale and prospective protocol.
- Preserve negative results and trial accounting. Closed variants leave the active queue.
- Make the recommendation explicit: next action, decision value, evidence that could change the decision, and what should close or defer.

## 3.3 Thread lifecycle, context hygiene, and prefix-cache-aware dispatch

Apply to WEB Controller/Worker conversations and T3 Codex / AGY-A / AGY-B threads.

- Continue the existing thread while the task objective, provider/model/effort/account, source baseline, worktree, permissions, and write set remain consistent and the context is still useful. Never change model or reasoning effort in place; use a new authorized thread with a compact handoff when either must change.
- Start a new thread when a task is complete and a genuinely new task begins. Carry a concise handoff: Task ID/objective, accepted decisions, baseline/HEAD/worktree, changed paths, tests/evidence, unresolved blockers, permissions, and next action. Do not paste the full transcript.
- If a thread becomes overloaded, stale, or noisy, start a new thread with a compact handoff. Do not assume old conversation history, tool results, or session-local context transfers.
- Keep shared project instructions, bootstrap text, Skills, and tool definitions/order stable where the client exposes a stable order. Put task-specific instructions after the common prefix.
- **Progressive context loading:** Controllers read the compact current context, queue and relevant active blueprint; follow exact evidence references only when a decision requires detail. Workers receive the smallest complete task contract: objective, authority, pins, required interfaces, claim-specific research assumptions/acceptance, and evidence locators. Do not paste the whole blueprint, V1.0/V1.1 originals, archived reports, previous transcripts or duplicate governance. Cite canonical section names and use explicit precedence; expand targeted source reads when needed. Evidence density, not an arbitrary token cap, controls.
- Stagger every parallel task batch: dispatch one task, confirm it has entered its first model request when observable, then dispatch the next. Do not wait for the prior task to finish. If telemetry is unavailable, use a short practical gap. Do not create material idle time or delay urgent work for speculative cache savings.
- Apply [Model and Resource Routing](MODEL_AND_RESOURCE_ROUTING.md): Codex uses GPT-6.3 Astra only; AGY uses one account at a time, AGY-A first and AGY-B only after verified AGY-A quota exhaustion. No cross-account batch or in-thread migration.
- Cache is provider-managed and unguaranteed. Exact prefix, model, account/routing, cache scope, lifetime, and runtime behavior matter. T3/ACP thread creation does not prove a cache hit or quota saving. Never claim a hit without telemetry.
- AGY-A and AGY-B are separate accounts; do not assume cross-account cache sharing.
- Parallel work can increase aggregate consumption because it creates more requests and total tokens, not because T3 is known to apply an extra multiplier. A new thread may reduce irrelevant context but must resend the necessary prefix and handoff.

## 4. Deliverable contracts

### Planning and architecture
Start from the Owner's intended outcome, current evidence and active blueprint. Identify the next highest-value decision, alternatives, assumptions, trade-offs, actual dependencies, material risks and concrete next action. Break work into coherent independently useful packages; parallelize compatible work, combine closely coupled work when useful, and avoid speculative prerequisites. Recommend executor/account, model/effort and reviewer by task complexity, actual capability and R4.3/R5, not Controller family. Distinguish proposals from authorized execution.

### Worker task prompt — Outcome-driven Task Prompt (mandatory)

Both Controllers use the same six-part structure for new tasks and material amendments. Scale detail to complexity; a small repair can use six short paragraphs. Preserve precise semantics without prescribing unnecessary implementation choices. Apply Section 3.1 (outcome-first) and Section 3.3 (progressive context).

1. **Objective.** State Task ID, role, problem or hypothesis, user/economic value, decision to resolve, concrete deliverables and completion target. Do not substitute activity counts for results.
2. **Essential Context.** Provide the verified baseline, branch/worktree/HEAD, relevant blueprint revision and sections, input/data/evidence pins, prerequisites, accepted upstream interfaces and material prior findings. Identify controlling sources and precedence. Include enough information for independent execution and precise references for deeper reads; do not paste historical reports, unrelated lanes or repeated governance. Expose material unknowns rather than inventing facts.
3. **Technical Contract.** Specify required behavior, data/units/time semantics, mathematics, interfaces, invariants, compatibility and genuine dependencies. For research, define the economic question, causal eligibility, permitted data/clock, comparator, costs and evaluation appropriate to the stage; distinguish exploratory choices from frozen confirmation rules. For product/engineering, specify actual user flows, functional behavior and material performance or integration requirements. Separate MUST requirements from preferences, examples and implementation suggestions.
4. **Worker Autonomy.** Delegate ordinary investigation, lean implementation, better alternatives, debugging, testing and bounded recovery within the authorized write/data/resource scope. Permit justified in-scope adjustments and record material deviations. Do not freeze file counts, architecture patterns, numerical parameters or model families unless required by a real interface, scientific claim or Owner decision. Escalate only material changes outside the grant.
5. **Acceptance.** Define the smallest sufficient objective checks for correctness, user value, economic/scientific validity and compatibility. Link tests and evidence to the claim. Separate blocking criteria from diagnostic metrics and advisory improvements. Reuse accepted evidence; review relevant deltas rather than repeat full audits. A valid negative research result can complete the task; never require a profitable result to pass execution QA.
6. **Boundaries & Handoff.** Identify accountable Controller, independent reviewer, executor/account, requested model/effort, authorization/dispatch state, exact worktree and sufficient write set, real prohibited actions, resource class, material stop conditions, recovery and rollback boundary, and required handoff/evidence format and seals. Refer to canonical rules rather than repeat prohibitions. Requested and executed model/effort are separate; use UNKNOWN when telemetry is absent. A prompt is not a dispatch.

**Mandatory anti-overdefensive prompt rule.** QUANT is a personal research and decision-support project, not an institutional compliance program. Optimize defensible net economic value, useful Alpha discovery, product experience and successful delivery. Do not add precautionary approval stages, redundant locks/checks, speculative stop conditions, arbitrary search/risk/model limits, or institutional-grade audit requirements without a concrete task-specific need. Do not confuse risk research with a universal risk ceiling or DEV exploration with final confirmation. Choose the least restrictive sufficient controls and favor recovery over avoidable HOLD. Preserve actual Owner permissions, causal validity, sealed Holdout, immutable evidence, production isolation, resource admission and independent QA. Keep genuine boundaries precise, not verbose.

**Controller quality check before delivery/dispatch.** Confirm that the outcome is worth doing, the task is executable from the supplied context, the requirements and acceptance tests agree, source pins and permissions are current, delegated decisions are clear, and every material constraint has a reason. Remove duplicated context and unnecessary defense; preserve definitions that could change behavior or evidence. This is a concise author self-check, not an additional approval gate or a separate QA artifact.

### Worker handoff
Report task/run identity, executor, base/final HEAD, exact write set, changed paths, commands, tests/exit codes, evidence files and hashes, host invariance, side effects, deviations, limitations, and unresolved blockers. Never claim acceptance.

### Independent QA receipt
Include receipt/review IDs, reviewer and timestamp, exact candidate/base/worktree/write set, verdict and accepted scope, evidence identities and hashes, acceptance checks with PASS/FAIL/HOLD and evidence provenance, impact-classified findings, limitations, next action, and actual writes/dispatches/external effects. QA must be independent where required.

### Controller closeout
Bind exact Worker handoff and QA receipt IDs; record scoped disposition, what remains unverified, and any queue/state/decision-log updates. Do not imply new Owner authorization.

## 5. Native structured UI and copy standard — UI-01 to UI-06

Default is COMPACT_DEFAULT / FULL_PAYLOAD_ON_DEMAND for long reports, plans, prompts, handoffs, and QA receipts.

- **UI-01:** Use native structured compact cards when supported.
- **UI-02:** Visible preview truthfully shows artifact ID, status, key evidence/blocker, constraints, and next action; target 4–8 short lines / about 120 words.
- **UI-03:** Complete canonical payload remains accessible without truncation; a copy control copies the entire payload.
- **UI-04:** Disclose actual client limitations; do not simulate unsupported controls.
- **UI-05:** Full body starts hidden. Copying does not require expanding. Do not append unsolicited full text.
- **UI-06:** One canonical payload per artifact; no duplicate full-body rendering or redundant long summaries.

Prefer a genuine full-copy action or verified full-artifact access. If neither is supported, disclose the limitation and provide full selectable text only when explicitly requested. Never invent a path, attachment, button, or clipboard success. Presentation limitations do not alter QA scope or evidence.

## 6. Language and evidence policy

Repository documents, complete task prompts, handoffs, and formal QA receipts are English unless the Owner explicitly requests otherwise. Owner-facing discussion may be Chinese.

Use exact source and evidence identities. A supplied receipt is not direct inspection of its absent bytes. Preserve contradictory aggregate and per-route evidence without silently reconciling it. For parallel integration, report reviewed parents, common baseline, candidate tree, shared changed paths, reconciled source pins, and combined tests. Preserve original HOLD receipts and exact pass/fail counts; distinguish environment hypotheses from proven causes and Worker delivery from independent QA.

Distinguish design, feasibility, implementation, independent acceptance, installed release, runtime behavior, operational qualification, and economic qualification. Where applicable, keep ENGINEERING_QUALIFIED, ADVISORY_ELIGIBLE, and ECONOMICALLY_QUALIFIED as separate states. A temporary commit or supplied manifest does not establish durable custody or release acceptance.
