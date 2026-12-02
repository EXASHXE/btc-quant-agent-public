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
1. Read INDEX, PROJECT_STATE, ACTIVE_QUEUE, PRODUCT_ROADMAP, and this contract.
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

**Owner presentation revision (2026-12-01): COMPACT_DEFAULT / FULL_PAYLOAD_ON_DEMAND.** This section supersedes earlier card, preview, and expanded native-copy fallback wording. It changes presentation only, not receipt completeness, QA scope, or authorization.

### Default visible presentation

Long Owner-facing reports, architecture plans, task prompts, new-chat bootstraps, QA receipts (including HOLD and partial outcomes), Worker handoffs, and Controller closeouts must use one compact card per distinct artifact where supported. A card is not compact merely because it has a border, a title, or a native copy icon.

- Show only a concise header/preview: artifact name and ID, truthful disposition, recipient or executor where applicable, key finding or blocker, and next action. Target 4–8 short lines (at most about 120 words per artifact), excluding controls; use a compact table only if needed.
- The complete body is hidden by default. Prefer a genuine full-copy action directly on the compact card; copying must not expand the body. An optional actual View Full Text / Expand action must start closed and display the same full payload only when the Owner explicitly opens it.
- Do not print the full body as default-visible prose, an expanded writing surface, a code block, an open accordion, or a decorative card. Do not append another full-text block after a compact preview. Avoid duplicate summaries, evidence tables, and repeated conclusions.
- Short ordinary answers may remain prose. For multiple independent artifacts, keep each compact and individually accessible; do not combine unrelated dispositions into one ambiguous verdict.

### Complete content and copy behavior

Maintain one canonical, complete artifact per card, with all required IDs, exact known hashes, scope, evidence, acceptance checks, limitations, and authority boundaries. A preview is deliberately shorter than the full payload and is not an alternative receipt.

A genuine Copy Full Prompt / Copy Full Receipt / Copy Full Report control copies the entire exact payload, not the preview, URL, or a shortened version. If full-text viewing is supported, use the same canonical payload for copy and viewing. No placeholder, ellipsis, fake button, or claimed clipboard success without confirmation. A complete English receipt or prompt must be available in full even when it is not displayed inline.

### Capability-aware fallback (compactness first)

1. Prefer an actually supported compact copy card; native collapsed/expandable full-text controls or an actual compact artifact with accessible full content are acceptable when direct copy is unavailable.
2. If the surface cannot hide the body but can provide a real, authorized, accessible complete document/attachment, show one compact preview plus the actual artifact access. Verify that the full artifact exists and is accessible; never invent an attachment, path, link, or clipboard action. Do not duplicate its text inline.
3. If neither compact full-copy nor compact full-artifact access is possible, disclose the limitation briefly. Keep the default response compact; offer the complete selectable native-copy text only on explicit Owner request. Until the full artifact is accessible, mark HANDOFF_FORMAT_INCOMPLETE (presentation only), not a completed formal delivery. If the Owner explicitly requests full inline text, supply it once in one native-copy block. A plain expanded WritingBlock/CodeBlock is not a compliant default fallback merely because it has a copy icon.

Client capabilities vary between ChatGPT, Gemini, terminal, and other surfaces. Do not assume that arbitrary HTML, simulated buttons, or unsupported collapse controls function. The contract specifies desired behavior; it cannot guarantee client rendering.

### UI acceptance checks

- UI-01: Native structured compact cards are used when supported.
- UI-02: The visible card contains truthful ID, status, key evidence/blocker, constraints, and next action.
- UI-03: Complete canonical payload is accessible without truncation; any copy control copies the entire artifact.
- UI-04: Any fallback is caused by an actual client limitation, disclosed honestly.
- UI-05: The full body is hidden on initial render; no expanded full-text block unless explicitly requested. Copying does not require expanding.
- UI-06: One canonical payload per artifact, no duplicate full-body rendering, no redundant long summaries.

Before sending, check default-visible length, complete payload availability, control functionality as supported, and absence of duplicate text. An unsolicited expanded body is UI_FORMAT_INCOMPLETE even if the text is correct. Repair presentation only (NO_NEW_QA); do not rerun tests, change evidence, or invent approvals.

## 6. Language policy

All repository documents, archived Markdown translations, role bootstraps, task prompts, QA receipts, and Worker handoffs are English. Owner-facing discussion may be in Chinese, but complete agent-facing artifacts remain English unless the Owner explicitly requests another language.

## 7. Cross-revision and aggregate evidence reconciliation

For parallel branches, report both reviewed parents, common baseline, candidate tree, shared changed paths, reconciled source pins and combined tests. Retain each historical HOLD against its original revision; distinguish repaired offline scope from production acceptance. Preserve contradictory aggregate and per-route outcomes verbatim in the evidence summary, escalate for review without automatic replay, and do not collapse drill evidence into daily-use PASS. Namespace finding IDs by source receipt (including historical proactive-AI and B1 F01–F06). Design delivery, independent design QA, approved preregistration, implementation and empirical result are distinct lifecycle states.

## v1.3 handoff and review labels

Track 2/3 R2 handoffs must retain R1 HOLD receipts and report the exact amended commit, each finding, tests and limitations. Controller completeness precheck is not opposite-family QA. Do not label Worker-reported results independently reproduced or treat sealed task prompts as completed execution. For integration/research handoffs distinguish ENGINEERING_QUALIFIED, ADVISORY_ELIGIBLE and ECONOMICALLY_QUALIFIED from legacy market status. Keep UI-01 through UI-06 and English complete copyable receipts; explicitly identify unverified runtime, data or promotion scope.
