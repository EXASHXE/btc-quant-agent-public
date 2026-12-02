# QUANT v1.0 — Authority and Boundaries

**Status:** Normative governance document. Owner authorization remains task-specific.

## 1. Authority hierarchy

1. Owner's explicit decision for the exact task and scope.
2. This authority/boundary contract and the current PROJECT_STATE.
3. The active task contract, including write set, base, executor, tests, evidence, resource class, stop conditions, and reviewer.
4. Role, routing, architecture, and historical documents.

A lower-level document, test pass, hash, model output, Worker receipt, QA receipt, or Controller closeout cannot create permission outside its exact accepted scope. When sources conflict, stop and reconcile with the Owner; do not infer broader permission.

## 2. Separate lifecycle states

Record these states independently:
- PROPOSED: planned, not authorized.
- OWNER_AUTHORIZED: Owner granted the exact named scope.
- WORKER_DELIVERED: executor supplied a result and evidence.
- INDEPENDENT_QA_ACCEPTED: reviewer accepted only the reviewed scope.
- CONTROLLER_ACCEPTED: accountable Controller closed the exact task.
- NOT_AUTHORIZED / NOT_RUN: no execution grant or accepted execution evidence.
- HOLD: a prerequisite, integrity, timing, resource, or coordination check failed.

A QA receipt is not a deployment grant. A Controller closeout is not a new Owner authorization. A prompt is not a dispatch.

## 3. API and data layers

| Layer | Purpose | Current state | Hard boundary |
|---|---|---|---|
| Layer 1 — PUBLIC_MARKET | Bounded public Binance USD-M market data | BOUNDED | Exact approved routes, symbols, request budgets and acquisition scope only |
| Layer 2 — PRIVATE_USER_DATA | Read-only positions, fills, PnL, orders, fees and funding | DEFAULT LOCKED; bounded probe evidence only | Separate read-only credential and separately reviewed Owner-authorized scope required |
| Layer 3 — TRADE | Order placement, open/close, stop/take-profit and execution | DISABLED | No trade key, order route, automated execution or trading authority |

Public transport must not inherit private-account or trade credentials. Package presence or synthetic fixtures do not enable a layer. Wave I I-3 and Wave II-A offline deliveries do not authorize live Layer 2 credentials or account reads. The live-capable foreground refresh requires a separate applicable Owner approval and validated expiring read-only grant; Owner Roadmap V2.1 supplies the data-disclosure decision: all relevant non-private market data, sanitized account summaries, positions, open orders and journals may be provided to an authorized model. Keys, secrets, HMAC signatures, tokens, raw UID/email and other private identifiers are forbidden. Redact at the boundary, including errors/logs. This data permission does not authorize live provider activation, credential staging or account reads beyond the applicable grant. See PROJECT_STATE for prior bounded FRESH, G1 route observations and the unresolved Step 2 aggregate verdict. Temporary grant cleanup does not create a standing grant.

## 4. Runtime and product boundaries

- Frozen B2 remains the deterministic decision baseline.
- S9 is DEFAULT_OFF. Strategy modules and config-selection code do not activate it.
- Proactive AI and Card B remain DISABLED in the accepted runtime; Historical proactive-AI F01–F06 safeguards require verification for live activation; distinguish them from B1 QA F01–F06. Owner Roadmap V2.1 supersedes any requirement that ordinary deterministic opportunities be suppressed on LLM failure: authorized delivery must use Card A fallback; critical risk alerts bypass the LLM. Do not infer operating authority.
- Radar service/timer templates are not active schedulers. No new Gate B execution or Gate C execution is authorized by this document; see PROJECT_STATE for the recorded Wave 3 attempt.
- Feishu delivery, live provider calls, private account reads, service operations, and scheduled recurrence require their applicable exact grants.
- PWA/native application work is deferred.

## 5. Research and Holdout boundaries

- F2-B is closed as one DEV-only single-use evidence event with BLIND_INSUFFICIENT_POWER / INCONCLUSIVE.
- M_global=19; DSR increment=0; no candidate was promoted.
- No additional F2-B invocation or new outcome-based trial is accepted by the current baseline.
- HOLDOUT remains locked. A registry edit, synthetic test, research proposal, or Controller decision cannot open it.
- INCONCLUSIVE does not grant Runtime eligibility. A stopped mechanism requires a genuinely new mechanism ID, independent information source, and written rationale before reconsideration.

## 6. Deployment and service operations

M2 is accepted as RC3 installed-stopped. M3 Option A startup is separately accepted within its bounded scope, but in-process runtime remains RUNTIME_UNVERIFIED. G-03 stop timeout was corrected to 240 seconds in Wave 2 and confirmed in Wave 3 evidence; remaining reliability warnings are not closed. These facts do not authorize additional service start/stop/restart, unit/config edits, scheduler activation, or live connectivity tests.

Every operational task must bind the exact service, state transition, host, write set, rollback, resource class, evidence, and stop conditions. No silent fallback, extension, retry, or follow-on dispatch.

## 7. Worker, repository, and publication boundaries

- Workers cannot issue grants, alter permissions, self-accept, dispatch follow-on tasks, or broaden a write set.
- Preserve unrelated dirty/staged/untracked work and immutable evidence. Never reset, clean, stash, or overwrite unrelated work.
- Use isolated worktrees for broad refactors and one writer per path.
- Public documentation must exclude credentials, grant contents, private account data, raw host logs, private T3 thread links, and local absolute host paths.
- GitHub publication requires explicit Owner instruction, a reviewed diff, secret/path scan, and a scoped branch/PR or commit plan. Do not blind-push a dirty worktree.

## 8. Owner V2.1 product decisions

Follow [PRODUCT_ROADMAP](../project/PRODUCT_ROADMAP.md) for configurable Fixed-R limits (2% default/4% ceiling per trade, 6% default/10% ceiling portfolio), fallback and disclosure policy, full-portfolio scope and phased delivery. These are design constraints, not authorization to execute orders or new tasks. Ordinary/Algo protection and history routes require explicit read-only allowlist and applicable grant expansion. Keep real PnL, manual journal and hypothetical scorecard semantically separate.

## 9. Consolidation and qualification boundary

G0 offline acceptance does not authorize replacing RC3 or enabling recurrence. G1 route-level observations cannot be promoted to standing account authority or full qualification, especially where the aggregate verdict conflicts. G2 implementation, release, service transition, provider, delivery and private GET grants remain separately scoped; G3 observation is separately authorized. G4 report-only design does not authorize source acquisition, trials, outcomes, Holdout access or promotion. Do not infer permission from successful component drills or a plan. Preserve the exact failed and successful receipt lineage.

## v1.3 advisory qualification boundary

ENGINEERING_QUALIFIED means offline engineering evidence, not a live grant. ADVISORY_ELIGIBLE requires a separately approved active versioned Owner policy, candidate-bound metadata, qualified deterministic risk and delivery checks; unvalidated candidates must be explicitly labeled. ECONOMICALLY_QUALIFIED requires separate scientific acceptance. None grants trade execution, S9 activation or Holdout access. G2.5 supports up to 365-day revocable live read-only and recurrence approvals; support is not issuance. Preserve immediate revocation and route-specific scope. R2 Worker delivery, SCI-01 authorization and roadmap concurrence grant no Wave 2 merge or host activation.
