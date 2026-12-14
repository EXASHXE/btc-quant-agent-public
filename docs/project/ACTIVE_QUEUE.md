# QUANT — Active Queue

**As of:** 2026-12-14 (UTC+08), Owner-ratified Research 2.2 (V1.1); infrastructure status retained from last reconciled checkpoint. Sole live queue. Entries do not independently grant execution.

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
| Terminal design exploration (UI Lab) | Direct WEB reports R4.2 Ouroboros ring ornaments implemented in the local fixture preview: account overview, AI card, selected opportunity and brand asset. Ancient Sky and Ouroboros Green remain preview options. | Owner visual review; no independent QA, WP-2 integration, Android qualification or cutover. |
| AI, simulation, StrategyPluginV2 and Android cutover | WP-3 through WP-6 remain planned at this checkpoint. | Follow each package's prerequisites and exact task approval. Retain the legacy bridge until device qualification and Owner-approved cutover. |

## P1 — Strategy Research 2.2

| Lane | Current state | Next valid action |
|---|---|---|
| Baseline (V1.1) | **OWNER_RATIFIED (2026-12-14):** [Research 2.2 blueprint (V1.1)](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) (`ccebd101...`; Neon opposite-family delta QA `QA-NEON-R22-ASTRA-V11-DELTA-20261214` `PLANNING_ACCEPTED`). V1.0 (`46cd9221...`) preserved in private evidence as optional reference. | Execute capability-driven three-stage plan; no further architecture review round needed. |
| Stage 1 lifecycle + data capability | **ACCEPTED_OFFLINE / locally integrated** at `254da442`; S1-A `cb0451e` accepted by Neon, S1-B `fc1b4f1` accepted by Sol; 94 integrated tests. | Apply the six advisory items where relevant to Stage 2; scope remains synthetic replay and non-outcome DEV qualification. |
| S2-A Bar Policy Bridge | **ACCEPTED_OFFLINE** R3 `8c3bec7`; Sol reproduced 119 checks. | Keep unresolved capacity cases out of clean superiority claims. Review exact integrated candidate before DEV. |
| S2-B Native Learned Discovery | **ACCEPTED_OFFLINE** R3 `b4ad00f`; Neon opposite-family receipt supplied, 128 checks corroborated by Sol. | Resolve original S1-A receipt and A1–A3 hold before B grant issuance. |
| S2-C Local Event Data Pilot | **ACCEPTED_OFFLINE** `a938515` (actual Neon High); Sol reproduced 53 checks and verified 132 data-file hashes. | Use only within reviewed BTC aggregate-trade/1s capability; no full archive, quote/depth, market receipt-time or strategy validation. |
| S2-D OI Deleveraging | **ACCEPTED_OFFLINE** R2 `6afb858`; Sol reproduced 113 checks and closed three P1s in the specified synthetic bar-grid scope. | Review historical adapter in the integrated candidate; no generalized intrabar certification. |
| S2-E SOL Failed Auction | **ACCEPTED_OFFLINE** `ac0d1e8`; supplied Neon receipt; Sol reproduced 112 checks. | Carry forward modeled order/execution limits; review integrated source and DEV pins. |
| S2-INT A–E Integration | **INDEPENDENT_QA_ACCEPTED / ACCEPTED_OFFLINE** `8623c7a`; Neon reproduced 210 checks. C remains data-only. | Six grants unissued. B remains on hold until the original S1-A QA receipt and A1–A3 are reconciled. No merge into foundation. |
| S2-F BTC Aggressive Flow | **PARTIAL_ACCEPTANCE** `0f929b2`; actual Neon High delivered on run 2, Sol reproduced 111 tests. Acceptance covers features, controls and bounded source preflight only. | Fix P1s in causal capacity, missing-mark handling and grant validation. Resolve source-provenance and funding findings; archive conversion and empirical execution remain separately gated. |
| S3 Confirmation & Candidate Parity | **PLANNED (post-S2).** Single independent confirmation route (sealed L3 or genuinely prospective interval) and candidate-specific runtime parity. | Keep L3 (`>= 2026-05-01 UTC`) sealed and defer full runtime ABI/gateway work until a real candidate needs it; candidate-specific parity can proceed when useful and separately authorized. |

Closed historical research programs remain archived read-only: Research 2.1 (`NO_NOMINATION / STOP`, `K=0`, WP1–WP4 accepted offline on `4a9de232`, WP5 deferred), Research 2.0 (`F5_B_96H` L2 failed, `M_2.0=1`; DATA-05 paused), and Research 1.0 (`M_global=34`; Stage 2B default-off). Preserve all prior evidence and immutable ledgers (`seq 2–313`, `m_delta=0`). No new trials, Holdout access, data acquisition or production change is authorized by this queue.

## Queue discipline

No duplicate dispatch. No automatic follow-on work, empirical trial, Stage 2B activation, Holdout access, production release, or deployment. Name one accountable Controller, exact executor/account, independent reviewer, baseline, write set, resource class, tests, evidence, and stop conditions in every task contract. Apply R4.3/R5 routing and opposite-family QA. A Worker delivery is not QA acceptance.
