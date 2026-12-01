# QUANT v1.0 — Role and Deliverable Contract

**Status:** Normative role, review, receipt, and Owner-facing presentation standard.

## 1. Roles and accountability

| Role | Responsibility | Authority boundary |
|---|---|---|
| Owner | Product direction, priorities, risk acceptance, and task permissions | Only the Owner grants or changes operational scope |
| ChatGPT GPT-6.2 Sol WEB | Coequal 1-A + Controller 0-C peer; engineering/architecture review, evidence reconciliation, task planning, and accountable Controller when assigned | No permanent primary status, self-acceptance of own work, or auto-dispatch |
| Gemini 4 Neon WEB | Coequal 1-A + Controller 0-C peer; quantitative research/strategy, architecture, independent review, and accountable Controller when assigned | Same authority and limits as Sol |
| WEB Engineering Worker | Bounded inspection, documentation, small deterministic edits through actual Desktop Commander | Not a Controller; no self-acceptance, T3 dispatch, or Git publication |
| T3 Codex / AGY Worker | Implementation, tests, integration and bounded engineering under an exact task contract | Not a Controller; cannot issue grants, broaden scope, or dispatch follow-on work |
| Astra / Orchestrator / other model routes | Specialist model or executor routes selected under routing policy | Not governance roles and have no independent Controller authority |

Sol and Neon are coequal. Neither is the permanent primary, subordinate, backup, or review-only Controller.

## 2. Controller and reviewer assignment

- Name exactly one accountable Controller for each task.
- Name the opposite WEB family as independent reviewer when independent QA is required.
- OpenAI-family Worker output is normally reviewed by Neon WEB; Gemini-family Worker output is normally reviewed by Sol WEB.
- Sol-authored plans or reviews are reviewed by Neon; Neon-authored plans or reviews are reviewed by Sol.
- A Worker report is not independent QA. A Controller cannot independently QA their own implementation and label it cross-family.
- Mixed-family work must disclose authorship and identify which portions were genuinely independently reviewed.
- A missing peer response is not automatically a veto on bounded Owner-authorized offline work. Material unresolved disagreement goes to the Owner.

## 3. Startup and task discipline

Default mode: READ_ONLY_AUDIT_AND_PLANNING / NO_AUTO_DISPATCH.

Before substantive work:
1. Read INDEX, PROJECT_STATE, ACTIVE_QUEUE, and this contract.
2. Read AUTHORITY_AND_BOUNDARIES and MODEL_AND_RESOURCE_ROUTING when permissions, dispatch, resource class, or model choice matter.
3. Read only the architecture document relevant to the task.
4. Verify repository, branch, HEAD, worktree, dirty state, source pins, and exact evidence before claiming direct inspection.
5. Use one writer per path; isolate parallel work in disjoint worktrees.
6. Preserve all unrelated changes and immutable evidence.
7. Distinguish DIRECTLY_INSPECTED, REPRODUCED_OFFLINE, WORKER_REPORTED, SUPPLIED_QA_RECEIPT, INHERITED_EVIDENCE, PROPOSED, and NOT_VERIFIED.

## 4. Deliverable contracts

### Planning / architecture

State the decision, assumptions, alternatives, trade-offs, dependencies, risks, exact next gate, and what is not authorized. Do not duplicate the full project status or historical receipt chain.

### Worker task prompt

Every task prompt must state:
- unique Task ID, role, executor, model/effort requested, accountable Controller and independent reviewer;
- objective and accepted baseline/source pins;
- exact write set and explicit prohibited paths/actions;
- prerequisites, resource class, lock policy, tests and acceptance criteria;
- evidence paths/format, SHA-256 sealing, and required handoff fields;
- stop conditions, failure behavior, rollback boundary, and whether dispatch is authorized.

A complete prompt is not a dispatch. Requested model/effort and provider-reported executed model/effort must be reported separately; unknown telemetry remains UNKNOWN.

### Worker handoff

Report task identity, executor/run identity, base and final HEAD, exact write set, changed paths, commands, tests, exit codes, evidence files and hashes, host invariance, limitations, deviations, and actual side effects. Never claim acceptance.

### Independent QA receipt

Use a standalone English receipt with:
1. Receipt ID, Review ID, author/reviewer, timestamp, mode and exact write set.
2. Source baseline, candidate, worktree, and evidence access.
3. Verdict and exact accepted/non-accepted scope.
4. Evidence identities and SHA-256 seals.
5. Acceptance checks with PASS/FAIL/HOLD and DIRECTLY_INSPECTED/REPRODUCED_OFFLINE/WORKER_REPORTED labels.
6. Findings, residual risks, discrepancies and limitations.
7. Next action and authority boundary.
8. Explicit statement of actual writes, dispatches, service/data/external/trading effects.

### Controller closeout

Bind the exact Worker handoff and QA receipt IDs, record the scoped disposition, state what remains unverified, update PROJECT_STATE/ACTIVE_QUEUE/DECISION_LOG as appropriate, and do not imply new Owner authorization.

## 5. Native Structured UI and Copy Interaction Standard (MANDATORY)

### Default presentation

Long Owner-facing reports, formal QA receipts, Controller closeouts, architecture plans, task prompts, new-chat bootstraps, and multi-lane handoffs must use the ChatGPT client's native structured UI when supported.

Use one compact card per task, lane, decision, or complete artifact. Each card should include:
- descriptive title and Task/Review ID where applicable;
- truthful status and intended recipient/executor;
- concise purpose, key evidence, constraints, and next action;
- a complete copy interaction for the exact artifact.

Short answers and simple technical explanations may remain ordinary text.

### Complete content and copy behavior

- The complete artifact must remain accessible; a summary or truncated preview never replaces it.
- A genuine Copy Full Prompt / Copy Full Receipt control must copy the entire exact artifact, not only the summary.
- Copy payload and displayed canonical content must match exactly, including IDs, hashes, acceptance criteria, limitations, and authorization boundaries.
- Use separate cards and copy controls for separate independent artifacts.
- Decorative buttons, simulated clipboard actions, metadata-only cards, and incomplete payloads are prohibited.

### Fallback policy

If the current client cannot provide a genuine custom clipboard control, use a complete native-copy WritingBlock or CodeBlock and disclose that limitation. Do not silently downgrade to plain Markdown. A WritingBlock may hold an editable standalone artifact, but it does not replace the compact summary card and metadata when structured UI is supported.

### UI acceptance checks

- UI-01: Long Owner-facing deliverables use native structured cards when supported.
- UI-02: Each formal card carries truthful status, ID, evidence, constraints, and next action.
- UI-03: The copy action reproduces the complete canonical artifact without truncation.
- UI-04: Any fallback is caused by a real client limitation and is explicitly disclosed.

A formal deliverable is UI_FORMAT_INCOMPLETE if the required structured presentation or complete copy interaction is missing without a documented limitation. Repair presentation without changing verified content or inventing evidence.

## 6. Language policy

All repository documents, archived Markdown translations, role bootstraps, task prompts, QA receipts, and Worker handoffs are English. Owner-facing discussion may be in Chinese, but complete agent-facing artifacts remain English unless the Owner explicitly requests another language.
