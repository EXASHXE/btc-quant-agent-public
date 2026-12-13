# QUANT — Active Queue

**As of:** 2026-12-13 (UTC+08), Owner-ratified Research 2.1; infrastructure status retained from last reconciled checkpoint. Sole live queue. Entries do not independently grant execution.

## P0 — Production Runtime & Operational Follow-Through

| Lane | Current state | Next valid action |
|---|---|---|
| R5 Core Minimization + 9-Domain Consolidation (`f0e8e9e`) | Landed at `f0e8e9e` (ancestor of current `main` and `origin/main` at `5488078`); installed production runtime at `v1.3.0-runtime-f0e8e9e` with 9 active domain SQLite stores and 16 retired files archived (`archive/data-consolidation-20261211T111406Z`). | Verify natural Radar cadence, transport stability, real-card callbacks and four-hour summary `PROVIDER_ACK`. Keep rollback assets; independently verify all-backup preflight and hosted CI before closing R5/consolidation QA. |
| C03 CI & Rollback Hygiene (`PKG-V15-C03-CI-ROLLBACK-HYGIENE`) | `5488078` fast-forwarded to local and GitHub `main`. Both Worker offline install suites reported 1,416 passed and 2 skipped. | Confirm exact-head independent receipt and hosted CI status; no live deployment or rollback acceptance verified. |
| V6.11 Deterministic UI & AI Cost Containment | Deterministic UI `OWNER_ACCEPTED_LIVE` (frozen UI `e7df491`); V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off. | Preserve frozen UI and cost-containment switches; verify routine delivery ACK on `v1.3.0-runtime-f0e8e9e`. |
| AI Advisory V3 `B02 / OPS-01` & `G-H5` | NB-03 Sandbox click + verified AI + same-card PATCH ACK accepted in scoped Neon QA (`PARTIAL_ACCEPTANCE`); production automatic pre-click original-card writeback and live idempotency remain disabled/unverified. | Carry native production Manifest generation/consumption, verified automatic original-card writeback, and live idempotency into a separately authorized qualification pass. |

## P1 — Infrastructure 2.0

| Lane | Current state | Next valid action |
|---|---|---|
| Gate G0 | Owner-approved [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md). | WP-0 design gate closed; keep implementation and cutover approvals separate. |
| Phase I-1 API/SSE/ntfy (`PKG-INFRA20-P1-API-PUSH`) | Direct WEB Worker delivered local candidate `b241a22` on `5488078`; handoff reports 40 offline tests passed. No T3 execution or production deployment. | Independent Neon QA, including preview contract compatibility and notification evidence. Keep provider ACK distinct from device receipt and human action. |
| Phase I-1 Web Terminal (WP-2) | Direct WEB Worker delivered preview-only `88520e3`; 21 offline tests and 8 desktop/mobile browser checks passed. | Neon exact-head QA and separately authorized WP-1 integration. Verify durable evidence handoff and real account data coverage; fixture P&L is not account evidence. |
| Terminal design exploration (UI Lab) | R4.2 follows Owner feedback: monthly realized P&L calendar, warm-gold light theme, revised dark equity chart and expanded market position panel. Direct Web implementation; R4.1 preserved. | Review both themes and the fixture interactions. Implementation self-checks are not independent QA, physical Android qualification, WP-2 integration or cutover. |
| AI, simulation, StrategyPluginV2 and Android cutover | WP-3 through WP-6 remain planned at this checkpoint. | Follow each package's prerequisites and exact task approval. Retain the legacy bridge until device qualification and Owner-approved cutover. |

## P1 — Strategy Research 2.1

| Lane | Current state | Next valid action |
|---|---|---|
| Final baseline | OWNER_RATIFIED: [Research 2.1 blueprint](STRATEGY_RESEARCH_2_1_BLUEPRINT.md). ETH/BTC nine policies, SOL and standalone F4 deferred. | Maintain the frozen specification. No further R2.1 architecture redesign or policy retuning. |
| R21-WP1 | **ACCEPTED_OFFLINE** at `ea8326d` (`QA-NEON-R21-WP1-WP2-JOINT-20261213`, closed via `CTRL-CLOSEOUT-NEON-R21-WP3-20261213`); fast-forwarded into local `research/foundation` (`4a9de232`). | Preserve sealed synthetic accounting evidence; reusable offline platform only. |
| R21-WP2 | **ACCEPTED_OFFLINE** at `a76e2ff` (`QA-NEON-R21-WP1-WP2-JOINT-20261213`, closed via `CTRL-CLOSEOUT-NEON-R21-WP3-20261213`); fast-forwarded into local `research/foundation` (`4a9de232`). | Preserve bounded L1 feasibility evidence and timing limits; no strategy result inferred. |
| R21-WP3-A | **ACCEPTED_OFFLINE** at `f479bc3` (`QA-NEON-R21-WP3-A-20261213`, closed via `CTRL-CLOSEOUT-NEON-R21-WP3-20261213`); fast-forwarded into local `research/foundation` (`4a9de232`). | Retain Track A synthetic replay, shared learner and documented off-grid funding sensitivity. |
| R21-WP3-B+C | **ACCEPTED_OFFLINE** at `4a9de232` (`QA-SOL-R21-WP3-BC-R2-20261213`, closed via `CTRL-CLOSEOUT-NEON-R21-WP3-20261213`); local `research/foundation` fast-forwarded (`--ff-only`) from `5d04732` to `4a9de232`. | Preserve R1/R2 evidence; offline research platform only, no production merge, scientific qualification or strategy promotion. |
| R21-WP4 | **ACCEPTED_OFFLINE / NO_NOMINATION / STOP** (`QA-NEON-R21-WP4-DEV-20261213`, `K=0`). A-ETH inconclusive after off-grid funding collisions (`HOLD`); neither B-BTC nor A-BTC cleared frozen economic hurdles. Continuation ledger `seq 2–313` appended with `m_delta=0` (`M_2.0=1`, `M_global=34`). | Close R2.1 DEV cycle without retuning the nine policies. Preserve exact evidence, manifest and ledger; no new counted trial. |
| R21-WP5-A | **Deferred:** zero nominees (`K=0`) from WP4. | Keep L3 (`>= 2026-05-01 UTC`) sealed and the prospective confirmation route closed; no dispatch. |
| R21-WP5-B | **Deferred:** no candidate for parity or shadow advancement from this cycle. | Preserve the previously selected Neon XHigh route as a plan only; no deployment or strategy promotion. |
| R22 planning | Astra V1.0 architecture proposal delivered; Sol same-family Controller review passed with refinements (0 blocking, 5 P1, 3 P2). | Neon independent review, concise baseline consolidation and Owner ratification before any implementation task. No change to the R2.1 scientific closeout. |

**Owner-selected prospective routing (2026-12-13):** WP3-A and WP4/WP5-A are Astra lanes; combined WP3-B+C and WP5-B are Neon XHigh lanes. This routing is a historical decision and future planning reference, not a dispatch grant or a revision to the frozen blueprint.

Previous Research 2.0 packages are closed or superseded as active plans. F5_B_96H L2 verification consumed one count and failed; DATA-05 expansion is paused. Historical Stage 2B remains default-off, not an active task. Preserve all prior evidence and immutable ledgers. No new trials, Holdout or production change authorized by this queue.

## Queue discipline

No duplicate dispatch. No automatic follow-on work, empirical trial, Stage 2B activation, Holdout access, production release, or deployment. Name one accountable Controller, exact executor/account, independent reviewer, baseline, write set, resource class, tests, evidence, and stop conditions in every task contract. Apply R4.3/R5 routing and opposite-family QA. A Worker delivery is not QA acceptance.
