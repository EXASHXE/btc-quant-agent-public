# QUANT — Project State

**Status date:** 2026-12-14 (UTC+08), Strategy Research 2.2 (V1.1) Owner-ratified; infrastructure evidence remains as of its stated checkpoint. Authority: detailed evidence-backed status, not execution authorization.

> Detailed pre-R5/V6/RC3 historical delivery narratives remain preserved in append-only [DECISION_LOG](DECISION_LOG.md) and immutable Git history at commit `67eb5606a67cd0aba0d0de5b24e0bc297eb5ec46` (and Research 1.0/2.0 at `f5f79dfd984e88fb3035360c9da31e4480639e02`).

## 1. Product and production baseline

- **Project:** personal, local, noncommercial quantitative decision-support system today; Research 2.2 targets eventual autonomous trading, with live trading still disabled.
- **Git & Release Topology:**
  - Engineering `main` & `origin/main`: **`5488078ddfaaa797b5ff3a09b183bf1481be5041`** (minimal four-package Core Base: `quant_transport`, `quant_runtime`, `quant_core`, `quant_agent_bridge`; `114` source files / `52,255` LOC at `f0e8e9e`, plus C03 CI/rollback hygiene at `5488078`).
  - Offline `research/foundation` (local): **`254da4420ee3dea040b2d5fd10e663ccb4f6e60e`** (local Research 2.2 Stage 1 merge of `cb0451e` and `fc1b4f1`, each on accepted Research 2.1 platform `4a9de232`). Research 1.0 remains archived at `archive/research-1.0-v1.5-final` / `archive/research-1.0` (`2c370ae`).
  - Installed production release (last verified host inspection): **`v1.3.0-runtime-f0e8e9e`** (single-HEAD four-wheel bundle, 9 active domain SQLite databases, 16 retired pre-cutover stores backed up under `archive/data-consolidation-20261211T111406Z/`).
- **Baseline Invariants:** Frozen B2 remains the deterministic production baseline (5 SHA-256 locked files intact), not proof of sustained Alpha. S9 remains `DEFAULT_OFF`.
- **Universe & Timeframes:** Default symbols `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; `HYPEUSDT` and `LINKUSDT` opt-in. Reference stack: 1D context, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## 2. Production runtime, R5 consolidation & operational open items

- **R5 Core Minimization + 9-Domain Consolidation (`f0e8e9e`, 2026-12-11):** R5 (`24bd072`, Codex `gpt-6.2-sol`) migrated S9 experimental strategy code into `quant_research.strategy_lab` and converged Feishu card/callback projections. `f0e8e9e` consolidated 23 runtime SQLite files into **9 active domain stores** (`operator/{decision,market_evidence,bridge_outbox,manual_trade_journal}.sqlite`, `radar/{account_context,guardian_ticks,prospective_scorecard,radar_ops}.sqlite`, `workspace/workspace_state.sqlite`), reporting `1,406` offline tests passed (`2` skipped, `0` failed). See [RUNTIME_DATA_CONSOLIDATION](../architecture/RUNTIME_DATA_CONSOLIDATION.md).
- **C03 CI & Rollback Hygiene (`5488078`, 2026-12-12):** Bundled the advisory skill as an installed resource, cleared Ruff/EXE001, preserved 5/5 frozen B2 hashes, and verified all-backup preflight checks before rollback mutation (`1,416` passed, `2` optional SDK skips in both local install modes; fast-forwarded to local and GitHub `main`). Independent exact-head receipt, hosted CI status, live deployment, and live rollback verification remain open.
- **V6.11 Deterministic UI & AI Cost Containment:** Deterministic UI frozen at `e7df491` (`OWNER_ACCEPTED_LIVE`); Hermes Olympus `v1.0.0` cutover accepted in scoped Neon QA (`QA-RECEIPT-NEON-HERMES-OLYMPUS-CUTOVER-GH4-20261209`, G-H4 PASS). Production AI cost-containment switches stay active (`v3.auto=false`, `card_update=false`, `event_advisory=false`, manual V3 retained).
- **Open Operational Qualifications:**
  - Natural Radar cadence, intermittent `TLS_OR_WIRE_FAILURE` transport reliability, real-card callbacks, and four-hour summary `PROVIDER_ACK` on `v1.3.0-runtime-f0e8e9e`.
  - AI Advisory V3 `B02 / OPS-01` & `G-H5`: Sandbox click + verified AI + same-card PATCH accepted in scoped Neon QA (`QA-V15-GH5-NB03-FINAL-LIVE-20261210`, `PARTIAL_ACCEPTANCE`); native production Manifest integration, automatic pre-click original-card writeback, and live idempotency remain disabled/unqualified.

## 3. Infrastructure 2.0 checkpoint

- **Gate G0 (`GATE_G0_OWNER_APPROVED`):** [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md) approves the decoupled pure-stdlib 3-package Core + clean-slate `apps/quant_api` (loopback REST/SSE, `ntfy` OS push, AI Option C-lite, simulation-only `TRADE-02`) + `apps/terminal` (mobile-first Web -> Capacitor Android APK), keeping legacy Feishu/Hermes frozen as fallback until device qualification and Owner-approved cutover.
- **Phase I-1 API/SSE/ntfy (`b241a22`):** Direct WEB Worker delivered local child of `5488078` (40 offline tests reported; no T3, Core write or deployment). Independent Neon QA and live notification evidence remain open.
- **Phase I-1 Web Terminal (`88520e3`):** Preview-only offline delivery (parent `5488078`; 21 tests and 8 desktop/mobile Chromium checks logged; fixture history only). Pending Neon exact-head QA, durable evidence handoff, and WP-1 real-account integration.
- **UI Lab Design Exploration (`R4.1` / `R4.2`):** `R4.1` (Neon XHigh, 18/18 Chromium checks reported) preserved alongside direct Web `R4.2` (monthly realized P&L calendar, warm-gold light theme, revised dark equity chart, expanded market position panel; 22/22 functional + 3/3 narrow-calendar self-checks reported). Owner visual sign-off, independent QA, physical Android qualification, and WP-2 integration remain open.
  - Prior R3 Sol product review was partial: accepted-but-unfilled limit closes, stale account aggregates, TP-leg persistence and protection/position linkage were material simulation findings. Verify their closure on the exact current candidate; visual self-checks alone do not establish it.

## 4. Strategy research & scientific evidence

- **Strategy Research 2.2 — Active Owner-Ratified Baseline (`2026-12-14`):**
  - Owner ratified [STRATEGY_RESEARCH_2_2_BLUEPRINT.md](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) (controlling V1.1 amendment, sealed SHA-256 `ccebd10102c5833170c7c671ea6ccc3c6e0d9de0dff3a1b2cd8e0fb6fe27be11`), derived from `PKG-R22-PRE0-ASTRA-COMPREHENSIVE-DESIGN` (Codex `executedModel="gpt-6.3-astra"`, `reasoningEffort="xhigh"`). Sealed V1.0 detailed reference (`46cd9221...`) remains in private evidence as optional reference.
  - **Reviews bound:** Sol same-family review `QA-SOL-R22-ASTRA-DESIGN-V1-20261213` (`PASS_WITH_REFINEMENTS`, 0 P0 / 5 P1 / 3 P2), Neon opposite-family V1.0 QA `QA-NEON-R22-PRE0-ASTRA-V10-20261214` (`PLANNING_ACCEPTED`, 0 blocking / 4 non-blocking / 3 advisory), and Neon opposite-family V1.1 delta QA `QA-NEON-R22-ASTRA-V11-DELTA-20261214` (`PLANNING_ACCEPTED`, 0 blocking / 0 non-blocking / 2 advisory).
  - Review dispositions above are supplied receipts; the documentation reconciliation verifies the sealed source artifacts, not fresh independent QA.
  - **Program shape:** Three capability-driven stages — S1 independent offline foundation (accepted and locally integrated), parallel S2 discovery/lifecycle/ML/sizing/routing lanes (`generator_kind = DETERMINISTIC | LEARNED`, independent predeclared `PROTECTIVE_FIRST` vs `FUNDING_FIRST` full paths, fast DEV + targeted acquisition), and S3 single-route independent confirmation & candidate-specific runtime parity. Ratification grants zero execution, acquisition, trial, Holdout or trading authority.
  - **Stage 1 closeout (`CTRL-SOL-R22-S1-CLOSEOUT-20261214`, `ACCEPTED_OFFLINE`):** S1-A `cb0451e` (T3 actual Astra) has supplied independent Neon receipt `QA-NEON-R22-S1-A-LIFECYCLE-20261214` with 81 checks and synthetic replay only. S1-B `fc1b4f1` (T3 actual Neon High) has independent Sol receipt `QA-SOL-R22-S1-B-DATA-20261214` with 13 checks (8 synthetic, 5 bounded DEV data checks with no strategy outcomes). Neither receipt identified a blocker; six advisories carry to S2. Local merge `254da442` preserves both exact parents; the Controller reproduced 94 checks with zero skips/failures. Documentation verification matched 12 and 38 Worker hashes plus 3 closeout and 4 Sol receipt hashes; it did not rerun the engineering tests.
  - **Stage 2 engineering first wave:** T3 confirms S2-A `f491093` (actual Neon High; 107 Worker tests, 8 sealed files) and S2-B `820598a` (actual Astra; 102 Worker tests, 24 sealed files) delivered on exact `254da442`. Documentation verification matched both candidate parents and seals. S2-A covers ETH/BTC bar-policy replay and waits for Sol QA; S2-B covers native learned ETH/BTC decisions and waits for Neon QA and empirical adapter/advisory reconciliation. S2-C's first run executed as Neon High; continuation remained running with actual model unconfirmed and local task branch still at its base. Progress reports are coverage/capability probes, not final evidence. No empirical strategy outcome, nomination, registry change or production move is verified.
- **Closed Strategy Research 2.1 (`NO_NOMINATION / STOP`, `K=0`, 2026-12-13):**
  - Reusable offline engineering platform accepted across WP1 (`ea8326d`), WP2 (`a76e2ff`), WP3-A (`f479bc3`) and WP3-B+C R2 (`4a9de232`, 195/195 independent Sol reruns), closed via `CTRL-CLOSEOUT-NEON-R21-WP3-20261213` and fast-forwarded (`--ff-only`) onto local `research/foundation @ 4a9de232`.
  - WP4 L1 DEV execution (`PKG-R21-WP4-DEV-STUDIES`, 477 planned L1 partitions, 0 Holdout reads, peak RSS 932.46 MiB, 46/46 sealed hashes) accepted offline by Neon (`QA-NEON-R21-WP4-DEV-20261213`) with **`NO_NOMINATION / STOP` (`K=0`)**: all 14 ETH Hybrid-ML folds failed after off-grid funding collisions (`HOLD` / inconclusive); B-BTC and A-BTC missed frozen economic hurdles. WP5 deferred; R2.1 blueprint archived at `docs/archive/legacy/project/STRATEGY_RESEARCH_2_1_BLUEPRINT.md`.
- **Data Foundation & Immutable Accounting Lineage:**
  - Accepted local DATA-03 (`inventory_v1.json` `904f968d...`) and DATA-04 R2 (`fc1db68`, `feature_store_manifest.json` `bc2a3cc4...`, 1,119 partitions / 2,815,152 rows store-wide, 795 Core-3 partitions / 2,006,925 rows, 65 causal features). DEV `[2021-12-01, 2026-05-01)` UTC is exposed; L3 `>= 2026-05-01 UTC` remains sealed.
  - Immutable trial accounting preserved intact: Research 1.0 `M_global=34` (`DSR_INCREMENT=+15`), Research 2.0 `M_2.0=1` (single-use `F5_B_96H` L2 LINK verification `L2_FAIL / NO_STRATEGY_CHANGE`, closed; 36 discrete + 12 continuous explored configurations), and Research 2.1 WP4 continuation shard (`seq 2–313`: 109 `EXPLORATION` + 203 `PARAM_COMPARE`, `m_delta=0`, `M_2.0=1`, chain digest `21707ffe...`). Closed identities (`F5_B_96H`, H33/H34, R21 F1, Trials #30/#32/#33/#34) remain closed.

## 5. Hard invariants and permission boundaries

`HOLDOUT=LOCKED (>= 2026-05-01 UTC)`; `B2=FROZEN` (5 SHA-256 locked files); `S9=DEFAULT_OFF`; `F2-B=CLOSED`; `TRADE_MODE=DISABLED`; `TRADE_API_KEY=NOT_CONFIGURED`; `production.card_update=false`; `M_global=34`; `M_2.0=1`; `RESEARCH_REGISTRY=v0.3.12 (OPPORTUNITY_ONLY)`.

No live trade, trade key, order route, Holdout access, further outcome-bearing trial, data acquisition, registry promotion, Stage 2B activation, service mutation, deployment, or external provider operation is authorized by this status document. Obtain the exact applicable Owner grant.

## 6. Evidence and conflict resolution

- `PROJECT_STATE` records detailed status; `ACTIVE_QUEUE` records only open tasks; `RESEARCH_REGISTRY` governs research eligibility; `DECISION_LOG` preserves append-only history.
- Keep `DIRECTLY_INSPECTED`, `REPRODUCED_OFFLINE`, `WORKER_REPORTED`, `SUPPLIED_QA_RECEIPT`, `INHERITED_EVIDENCE`, `PROPOSED`, and `NOT_VERIFIED` distinct.
- Do not transfer acceptance across candidates or revisions. Verify exact HEAD, write set, seal, executed model family, and independent reviewer.
- Historical snapshots and receipts remain in `docs/archive` and the private evidence store; this file summarizes, not replaces, immutable evidence.
