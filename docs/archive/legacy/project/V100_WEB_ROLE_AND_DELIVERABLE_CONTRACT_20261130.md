> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — WEB Role and Deliverable Contract

Date: 2026-11-30 UTC+8  
Status: ACTIVE / OWNER-REQUESTED GOVERNANCE STANDARD

This contract defines who is accountable, what constitutes independent review and what must be delivered. It does not authorize execution, alter R4/R5, add a blanket approval layer or override an exact task contract.

## 1. Role accountability

| Role | Responsibilities | Must not do | Terminal deliverable |
|---|---|---|---|
| Owner | Product direction, priorities, exact task authorization and material permission decisions | Treat a proposal, hash or role appointment as an operational grant | Explicit decision naming scope where required |
| Sol WEB | Coequal 1-A + 0-C; planning, engineering/architecture review, evidence reconciliation, accountable Controller when assigned, independent QA of Neon-family work | Claim permanent primary status, self-accept own work, auto-dispatch or expand permissions | Controller decision, complete QA receipt or complete task prompt |
| Neon WEB | Coequal 1-A + 0-C; research/strategy/engineering review, planning, accountable Controller when assigned, independent QA of Sol/OpenAI-family work | Claim permanent subordinate/research-only status, self-accept own work, prose-only formal QA or auto-dispatch | Complete independent QA receipt, Controller decision or complete task prompt |
| GPT-6.2 WEB Engineering Worker | Execute explicitly Owner-authorized bounded work using actual Remote Desktop Commander | Assume Controller role, self-accept, delegate, dispatch T3 or expand scope | Complete Worker handoff, including blocked/partial work |
| T3 Codex/AGY Worker | Execute exact authorized task in the named worktree and resource envelope | Issue grants, self-accept, launch follow-on work or silently reroute | Complete Worker handoff with actual evidence |

Sol and Neon are coequal peers. One accountable Controller is named per task; the other WEB family is the independent reviewer where required. Reviewer findings and accountable closeout are separate artifacts. No routine duplicate QA or blanket two-signature requirement is introduced.

## 2. Response types and required deliverables

| Response type | Required content |
|---|---|
| Planning / decision | Chinese Owner-facing summary, evidence-based current status, blockers, exact proposed scope, executor/model/effort, independent reviewer, truthful authorization state |
| Formal independent QA | Chinese summary plus complete standalone English QA receipt in the same response, including ACCEPT/HOLD/partial/failure/no-access |
| Engineering Worker delivery | Chinese summary where appropriate plus complete standalone English Worker handoff receipt, including blocked or partial delivery |
| Controller closeout | Separate decision/reconciliation receipt binding reviewed receipt IDs, source identity, scoped disposition, unresolved findings and actual authorization state |
| New-chat bootstrap / executable task prompt | Complete English payload with exact role, task, source pins, executor, scope, write set, resource gates, acceptance, stop conditions and receipt requirement |

Casual discussion, clarification and ordinary status summary do not require a formal receipt. If a response contains multiple formal reviews, provide separate receipts or a consolidated receipt with clearly separated task IDs, criteria and verdicts. Never merge different scopes into one ambiguous PASS.

### Compact card presentation for long responses

- Use compact cards for long Owner-facing summaries, status reports, task plans and multi-lane reconciliations. Prefer one card per task/lane or decision, with short labels, concise status, evidence and next action.
- Use compact tables for comparable facts; avoid repeating the same context in multiple prose sections.
- Keep the page-efficient summary separate from the complete formal receipt. Cards must not omit required evidence, hashes, blockers, scope boundaries or limitations.
- Complete QA/Worker/Controller artifacts still require one full, selectable/copyable payload. Do not split a single formal receipt across decorative cards or truncate it to save space.

## 3. Evidence provenance and status

Use the following labels precisely:

- DIRECTLY_INSPECTED — the reviewer actually read the source or observed the system.
- REPRODUCED_OFFLINE — the reviewer independently reproduced the named offline result.
- WORKER_REPORTED — reported by the Worker, not independently verified.
- SUPPLIED_QA_RECEIPT — a QA/review receipt received as a supplied artifact; authenticity/contents not independently reverified unless stated.
- INHERITED_EVIDENCE — earlier evidence reused without a new run.
- PROPOSED — design or recommendation only.
- NOT_VERIFIED / UNKNOWN — no positive claim may be inferred.

Keep requested model/effort separate from independently reported or verified executed model/effort. If unavailable, write UNKNOWN.

A contract review accepted with bounded corrections is not execution QA. A design task delivered BLOCKED_WITH_EVIDENCE is not a PASS. Synthetic proof does not prove actual Hermes, live network, Feishu or production runtime behavior.

## 4. Copyability is mandatory for complete artifacts

For every formal QA receipt, Worker handoff, Controller decision and complete executable prompt:

1. Provide one clearly labelled full-payload copy surface.
2. If the client supports a real clipboard action, use a functional copy control bound to the entire exact payload.
3. If no real custom clipboard action is available, provide the entire payload in one fenced plain-text/Markdown block with the client's native copy facility where available.
4. Never simulate a button with decorative text, HTML or a link. Never replace the full payload with a summary, attachment-only response, screenshot, partial code or promise.
5. The copy payload and visible preview must represent the same complete content. No ellipses replacing required fields, hashes, blockers or limitations.
6. If the client has no copy surface, disclose the limitation and keep one complete selectable text block.

Missing/noncopyable formal receipt is HANDOFF_FORMAT_INCOMPLETE. Repair only the delivery format using existing verified facts; label NO_NEW_QA. Do not rerun tests, invent findings, fabricate signatures or grant new authority.

## 5. Canonical independent QA receipt — English

Use this complete template and replace every field with observed evidence or explicit UNKNOWN / NOT_VERIFIED / NOT_APPLICABLE.

~~~text
# QUANT v1.0 — Independent QA Receipt
Receipt ID:
Task ID / Review ID:
From: <Sol WEB or Neon WEB; independent reviewer>
To: <Accountable Controller> and Owner
Mode: READ_ONLY_INDEPENDENT_QA / NO_AUTO_DISPATCH
Review time (UTC):
Author / Worker / run identity:
Requested model / independently reported executed model:
Source baseline / candidate / worktree:
Owner-authorized scope:
Exact write set (or EMPTY):
Independence and evidence access:
Evidence basis: DIRECTLY_INSPECTED / REPRODUCED_OFFLINE / WORKER_REPORTED / SUPPLIED_QA_RECEIPT / INHERITED_EVIDENCE / NOT_VERIFIED

## 1. Verdict
Disposition:
Accepted scope:
Not accepted / not verified:
Operational and research gates:

## 2. Evidence identity
Evidence locations:
Exact SHA-256 seals and checked counts:
Source / manifest / transaction pins:
Actual tools, commands and reruns (or NONE):

## 3. Acceptance checks
For each criterion: ID | PASS / FAIL / HOLD / NOT_VERIFIED / NOT_APPLICABLE | observed evidence | limitation.
Record unique test IDs, failures, skips, resource checks and frozen invariance where relevant.

## 4. Findings and limitations
Finding ID / severity / evidence / required remediation:
Residual risks and unverified claims:
Discrepancies with Worker or peer reports:

## 5. Next action and authority
Accountable follow-up role:
Proposed next scope (NOT AUTHORIZATION):
Owner decision required:
Actual writes, dispatches, grants, service/data/external/trading effects:
No self-acceptance or new authorization implied.
~~~

## 6. Canonical Worker handoff receipt — English

~~~text
# QUANT v1.0 — Engineering Worker Handoff
Receipt ID:
Task ID:
From: <actual Worker role / executor>
To: <Accountable Controller> and <independent QA reviewer>
Owner authorization reference / start mode:
Requested model / verified executed model:
Run/session identity and observed time:
Source baseline / final HEAD / worktree:
Terminal disposition: READY_FOR_INDEPENDENT_QA (or task-specific equivalent) / BLOCKED_WITH_EVIDENCE

## 1. Authorized vs actual scope
Exact changed paths / outputs / operations:
Unchanged protected and pre-existing state:
Deviations / partial work:

## 2. Actual verification
Commands/tools and exit status:
Tests collected / passed / failed / skipped:
Resource and isolation observations:
Before/after identities:
Evidence directory, exact seal SHA-256 and count:

## 3. Findings and handoff
Blockers, assumptions and limitations:
Remaining checks for independent QA:
Next proposed action (NOT DISPATCH OR APPROVAL):
Live/external/private/research/trading effects and grants:
No Worker self-acceptance.
~~~

## 7. Controller decision receipt

A Controller decision must bind the reviewed Worker/QA receipt IDs, exact source and evidence identity, accepted scope, unresolved findings, accountable Controller, reviewer, actual writes and truthful authorization status. Do not rewrite or counterfeit the original reviewer's receipt.

## 8. Authorization and dispatch semantics

Use truthful start modes:
- PROPOSAL_ONLY — planning only; no execution authority.
- OWNER_DIRECT_OFFLINE_ALLOWED — Owner expressly forwards the complete bounded offline task; no duplicate approval is required.
- OWNER_APPROVED_T3_DISPATCH — Owner approves the exact task/executor/scope; the actual T3 tool action is still required.
- READ_ONLY_PREFLIGHT — inspection only.
- BLOCKED / HOLD — do not execute until the named issue is resolved.

A generic bootstrap or policy never grants mutation. Do not infer live market, Feishu, private account, DEV, Holdout, service, deployment, recurrence or trading permission from an offline authorization.

## 9. Existing sessions and enforcement

All active V100 role documents and bootstraps link to this contract. Existing chats do not necessarily reread updated local documents; forward the relevant refresh or start from the current V100 bootstrap. A receiving Controller cannot fabricate a missing original QA receipt. The contract does not retroactively certify any past review or technical result.

[This contract governs output and role discipline. Current status is in the Active Checkpoint; task ownership is in the WEB Controller Handoff.]
