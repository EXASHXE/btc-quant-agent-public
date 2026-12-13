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
| Terminal design exploration (UI Lab) | R3 Architectural Ledger fixture prototype received partial independent Sol product acceptance. Design direction and theme foundation passed; final polish and simulated transaction consistency did not. | Resolve order/fill and account consistency and TP/SL persistence before production integration. R4 is a proposal, not dispatched; Owner visual approval and WP-2 engineering QA remain separate. |
| AI, simulation, StrategyPluginV2 and Android cutover | WP-3 through WP-6 remain planned at this checkpoint. | Follow each package's prerequisites and exact task approval. Retain the legacy bridge until device qualification and Owner-approved cutover. |

## P1 — Strategy Research 2.1

| Lane | Current state | Next valid action |
|---|---|---|
| Final baseline | OWNER_RATIFIED: [Research 2.1 blueprint](STRATEGY_RESEARCH_2_1_BLUEPRINT.md). ETH/BTC nine policies, SOL and standalone F4 deferred. | Maintain the frozen specification. No further architecture redesign. |
| R21-WP1 | **Worker-delivered** at `ea8326d`, parent `5d04732`. Initial quota-admission failure superseded by an Owner-authorized Astra continuation; 47 focused and 52 regression tests reported. | Hold integration for Neon independent joint QA with WP2. |
| R21-WP2 | **Running** in the existing thread after Owner-authorized R5 recovery; WP2 continuation is limited to approved DEV data feasibility and adapter work, not outcomes. | Obtain sealed WP2 candidate and exact evidence; complete Neon joint QA with WP1 before integration or WP3. |
| R21-WP3-A | Planned; discrete Track A policies, Hybrid-ML eligibility, labels and causal training/replay. | Codex / GPT-6.3 Astra; after WP1/WP2 acceptance, implement and test the Track A contracts and agree shared interfaces. |
| R21-WP3-B+C | Planned as one task; continuous Track B risk/timing policies plus shared integration, fold driver and regression tests. | AGY / Gemini 4 Neon xhigh; coordinate shared interfaces and integrate against the WP3-A candidate. Complete all WP3 synthetic acceptance criteria before WP4. |
| R21-WP4 | Planned; depends on integrated WP3 acceptance and protocol freeze. | Codex / GPT-6.3 Astra; authorized DEV studies, registered comparisons, costs, stresses, economics and confirmation feasibility. |
| R21-WP5-A | Planned; depends on WP4 and the Owner's confirmation decision. | Codex / GPT-6.3 Astra; scientific confirmation under the separately authorized sealed L3 or disjoint prospective route, or defer. |
| R21-WP5-B | Planned; operational parity and separately authorized shadow engineering. | AGY / Gemini 4 Neon xhigh; feature/signal parity and StrategyPluginV2 integration; follow blueprint ordering and operational grants. |

**Owner-selected prospective routing (2026-12-13):** The five rows above are the preferred execution sequence and package boundaries, not dispatch grants or a revision of the frozen scientific blueprint. Keep WP3-B and WP3-C in one task; use disjoint writes or sequential shared-interface integration as appropriate, without inventing extra gates. Astra effort is selected at dispatch according to actual complexity under R4.3, not blanket max. Select the available AGY-A/B account by continuity, quota and workload. Independent QA follows actual executed family (Codex -> Neon WEB; AGY -> Sol WEB); coordinate mixed-family integration review without self-acceptance. No automatic reroute. Optional prospective shadow timing remains governed by the blueprint; WP5-B does not require scientific confirmation to precede separately authorized pre-confirmation shadow.

Previous Research 2.0 packages are closed or superseded as active plans. F5_B_96H L2 verification consumed one count and failed; DATA-05 expansion is paused. Historical Stage 2B remains default-off, not an active task. Preserve all prior evidence and immutable ledgers. No new trials, Holdout or production change authorized by this queue.

## Queue discipline

No duplicate dispatch. No automatic follow-on work, empirical trial, Stage 2B activation, Holdout access, production release, or deployment. Name one accountable Controller, exact executor/account, independent reviewer, baseline, write set, resource class, tests, evidence, and stop conditions in every task contract. Apply R4.3/R5 routing and opposite-family QA. A Worker delivery is not QA acceptance.
