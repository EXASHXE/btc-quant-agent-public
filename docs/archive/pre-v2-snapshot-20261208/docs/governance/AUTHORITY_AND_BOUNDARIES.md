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

## Live v1.3 operating authority

Installed versions and enabled timers are observations, never new authority. Existing scoped grants and revocation remain controlling. No new credential access, restart, live probe, delivery or policy change from documentation or report QA alone. EXP-0 and ARCH-01 report-only tasks do not authorize follow-on implementation, trial access or deployment. Preserve TRADE=DISABLED, S9=DEFAULT_OFF and HOLDOUT=LOCKED.

## Candidate qualification and custody

Maintain separate immutable target and protected-main pins. The T1 first-run contract ambiguity is a HOLD, not permission to update main. A Worker-reported temporary Git commit is not durable branch delivery; custody/allowed Git metadata writes and pin reconciliation need explicit authorization. A failed gate may be diagnosed but not relabeled PASS or rerun autonomously. Synthetic EXP0A and onboarding preflight confer no DEV, strategy registration, advisory activation or trading authority. Existing live timers do not expand grants.

## Science-first and emergency release

A final same-SHA test/manifest PASS and B durable branch do not grant production activation. C runtime review separate from scoped Bridge QA. SCI-02A/C synthetic only, B report-only; no outcome access, strategy threshold tuning or registry change. Seven-day time box and Guardian emergency A+B escalation (>10% verified failure rate or live protection blind spot) are decision criteria in the sealed B task, not automated release or authority to skip risk/release checks. Final ABC-SCI integration, Gate R3 enrollment and any live probe require exact separate Owner authorization.

## v1.4 three-wave authorization gates

The current planning overlay is [V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203](../project/V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203.md). It is a planning record, not a standing grant.

- W1-A/W1-B/W1-C may proceed only under exact task contracts binding executor, reviewer, worktree, source pin, exact write set, tests, evidence, resource class and stop conditions. Existing worktree/branch presence is not dispatch evidence.
- W1-A and W1-B require separate opposite-family QA before their merge to `v14-sci02-r2-ready`. W1-C Guardian and CLIENT-01 reviews remain separate; any corrective patch needs an explicit bounded write scope.
- W2-A requires one explicit Owner public-DEV blind authorization. It is limited to BTC/ETH/SOL public DEV feasibility, with zero return/outcome price reads, zero trial consumption and no Holdout access.
- W2-B requires W1-C Guardian and CLIENT-01 acceptance plus a separate Owner integration authorization. It is offline pre-integration, not installation or live operation.
- W3-A requires W2-A feasibility and a separate Owner Gate R3 authorization. `S2-EXP1-S01..S03` may be reserved atomically (+3 to `M_global`) only after authorization; no partial reservation or automatic retry.
- W3-B requires a separate final Owner release authorization after the exact candidate, WSL dual-mode regression, manifest, rollback and release evidence are reviewed.
- The 2026-12-10 UTC Day-7 default `NO_STRATEGY_CHANGE` is a scientific decision fallback, not an operational waiver. It does not waive Guardian/CLIENT-01 gates, G3 qualification, regression, manifest or final release authorization.

Preserve `TRADE=DISABLED`, `S9=DEFAULT_OFF`, `HOLDOUT=LOCKED`, F2-B closed, and `M_global=19` until a separately authorized Gate R3 reservation succeeds. No strategy promotion, runtime activation, service mutation, credential access or live delivery is authorized by the plan or this documentation update.

## R4.3 executor preference scope

MODEL_AND_RESOURCE_ROUTING defines permanent balance. Owner quota/effort adjustments are conversation-local unless explicitly made permanent. Historical exceptions, receipts and handoffs do not change project defaults. Existing authorized routes remain binding; material rerouting requires amended task authority. Parallel balance does not waive independent QA or R5 admission.

## W2 recovery, pragmatic governance & `TRADE-01` authority boundary

Initial W2 blind grant was single-use and consumed by Stage 0 attempt. W1.5B (`2772cbe0`) passed Neon independent QA (`261/261` reproduced); Owner subsequently signed fresh single-use `OWNER-AUTH-W2-R2-GATE-R1R2-BLINDED-DEV-20261203` (running on T3 Codex; zero outcomes, zero Holdout, `M_global=19`).

Adopted prospectively per `PLAN-QA-SOL-NEON-V14-TRADE01-20261203`:
- **Pragmatic Personal-Project Governance:** Package-level Owner authorization replaces per-file/per-command approval for offline engineering; accepted commits are reused without repetitive re-audits; bounded retries inside an authorized offline package are permitted; cosmetic formatting or unrelated host wall-clock jitter does not block releases.
- **Retained Hard Gates:** Real-order submission, live trading activation, trading API-key provisioning, Gate R3 trial enrollment, Holdout access, and host deployment remain explicit separate Owner decisions.
- **`TRADE-01` Implementation vs Activation:** Offline `TRADE-01A/B/C/INT` implementation and qualification may be authorized and accepted while `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, and `AUTONOMOUS_TRADING=FALSE`. Implementation acceptance never grants live trading authority or expands Layer 2 read-only credentials. Once live mode is separately activated in the future, one authenticated Owner confirmation authorizes the specified trade action or explicitly presented multi-step order plan without per-trade engineering approval.

## Proportionate governance interpretation (Owner revision 2026-12-03)

ROLE_AND_DELIVERABLE_CONTRACT section 3.1 governs process and communication. Do not invent additional security or approval requirements or require execution permission merely for planning, audit or prompt drafting. Reuse existing package-level offline authority; bounded retries only when covered by the applicable contract. Preserve explicit hard gates and single-use grants. Proposed additional controls are not binding unless adopted by the Owner. This clarification does not change any live, trading, research, data, deployment or resource authorization.

## Current authority reconciliation (2026-12-05)

Historical M_global=19 / DSR increment=0 references are prior checkpoints. The accepted Neon S01 Stage 2A receipt records one counted ACCESS_GRANTED -> COMPLETED trial; M_global=20, cumulative DSR_INCREMENT=+1. S02/S03 not enrolled; no automatic retry or outcome-driven tuning. Stage 2 integration authority is offline only, new trial increment=0. Owner selected bounded Option B for advisory-only FAST WATCH, not execution eligibility. Native canary, plugin replacement and deployment may be covered by one explicit bounded Owner release authorization after independent integration QA, per Neon planning amendments; no standing grant inferred. Keep trade disabled, API key not configured, Holdout locked, B2 frozen, S9 default-off, F2-B closed. No source/service/registry changes authorized by documentation.
