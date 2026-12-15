# QUANT — Current Context

**Snapshot:** 2026-12-15 (UTC+08), Governance slimmed to four hard boundaries + default-allow offline R&D (`98bd6a1`); Research 2.2 H3 Stage A (PREP + PERF + A3 integration `653894c`) complete offline and ready for exposed DEV execution; INFRA-2.0 Gate G0 approved. **Purpose:** compact startup context. See PROJECT_STATE for evidence and ACTIVE_QUEUE for next actions.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system. Engineering `main` (local & GitHub) is at `5488078`; the installed production release last verified in docs is single-HEAD four-wheel **`v1.3.0-runtime-f0e8e9e`** with 9 consolidated domain SQLite stores active and 16 retired pre-cutover files archived under `archive/data-consolidation-20261211T111406Z/`. Local `research/foundation` is at **`254da442`** (offline Research 2.2 Stage 1 integration over the accepted Research 2.1 platform `4a9de232`); Research 1.0 remains archived at `2c370ae`. Frozen B2 remains the deterministic production baseline, not proof of sustained Alpha.

V6.11 deterministic UI remains frozen at `e7df491` (`OWNER_ACCEPTED_LIVE`). Production AI cost-containment switches remain in place (V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off). Natural Radar operation and recurring transport reliability (intermittent `TLS_OR_WIRE_FAILURE`) continue to be monitored; full Feishu provider ACK and production G-H5 automatic writeback remain open.

Default symbols are `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; `HYPEUSDT` and `LINKUSDT` are opt-in. Reference timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Strategy Research 2.2 — current baseline

- [Research 2.2 blueprint V1.2](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) remains the scientific charter; [S2 work plan V1.3](S2_HYBRID_ML_PLAN.md) is the consolidated execution roadmap. The main objective is per-opportunity Hybrid-ML net account value. Stage A (PREP + PERF + A3) is integrated offline; H3-DEV is running on exposed local DEV (`< 2026-05-01 UTC`). H4/H5-B are result-driven; H6 Native ML remains open without requiring a profitable hand-built rule.
- Stage 1 is `ACCEPTED_OFFLINE`: synthetic lifecycle replay and bounded non-outcome DATA-03/04 qualification passed independent review and 94 integrated checks. Local foundation `254da442` retains WP1 Decimal oracle parity. Shared DEV `[2021-12-01, 2026-05-01)` UTC remains exposed; no empirical efficacy was established.
- Stage 2: isolated integration `c49baa3` is independently accepted offline. A-ETH and S2-E completed bounded DEV replays without demonstrating positive net value for their tested rules. D and F are blocked on data quality; S2-G has no historical result. Scheduler `6c1fa6f` and F Binder `29c9570` remain pending review.
- Closed Research 2.1 baseline: archived at `docs/archive/legacy/project/STRATEGY_RESEARCH_2_1_BLUEPRINT.md`. R2.1 DEV closed at `NO_NOMINATION / STOP` (`K=0`, `QA-NEON-R21-WP4-DEV-20261213`); WP5 deferred.
- Immutable accounting: legacy `M_global=34`, `M_2.0=1` (single-use `F5_B_96H` L2 result `L2_FAIL / NO_STRATEGY_CHANGE`), 36 discrete + 12 continuous prior configurations, and WP4 continuation ledger (`seq 2–313`, `m_delta=0`, `M_2.0=1`) preserved read-only. Closed identities (`F5_B_96H`, H33/H34, R21 F1) remain closed.
- Registry policy remains `v0.3.12`, `OPPORTUNITY_ONLY`, zero qualified Direction engines (last documented state, not live runtime reverified). No machine registry mutation.
- **Phase 1 & Phase 2 Stage A complete offline:** H12 repair `ef7d79f9` (`QA-NEON-R22-S2-H12-REPAIR-20261215`) and H5-A repair `837cba6` (Sol `ACCEPTED_OFFLINE`, Neon corroboration `AUDIT-NEON-R22-S2-H5A-REPAIR-20261215`) are closed. `H3-PREP` (`d877dc7`, Neon `QA-NEON-R22-S2-H3-PREP-20261215` + Sol `QA_RECEIPT.md`) and `H3-PERF` (`4dc80d2`, Sol `QA_RECEIPT.md`) are `ACCEPTED_OFFLINE`. **Stage A3 integration** landed locally on `feat/r22-s2-h3-stage-a3` at **`653894c`** (merge parent `a7f14f5`, 113/113 offline tests under exclusive R5 lock, exact 16-scenario × 160-account byte-match parity). At the 19:00 UTC+08 checkpoint, H3-DEV had completed 8 of 16 scenarios and started the remaining 8; no final report or scientific conclusion was verified.

## Infrastructure 2.0 checkpoint

[INFRA-2.0 Gate G0](../architecture/INFRA20_CONTRACTS.md) approves the pure-stdlib Core, separate API/SSE and Web/Android Terminal, private push and bounded advisory, with execution simulation only. API candidate `b241a22` and preview-only Web Terminal `88520e3` await integration and verification. In UI Lab R4.2, the Owner favors Daybreak and Ouroboros; Direct WEB reports both refined for contrast, glass and stable account-panel sizing. This is a fixture preview, not WP-2 or a release. Feishu/Hermes remains the installed fallback.

## Four hard boundaries (explicit Owner confirmation required)

- **Sealed Holdout & Promotion:** `HOLDOUT=LOCKED (>= 2026-05-01 UTC)`; no strategy/registry eligibility change without explicit Owner approval.
- **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`; `TRADE_API_KEY=NOT_CONFIGURED`; `production.card_update=false`; `B2=FROZEN`; `S9=DEFAULT_OFF`; `F2-B=CLOSED`. No live orders, production service mutations, or live provider activations without explicit Owner instruction.
- **Private Credentials & Account Data:** Never expose secrets/keys/tokens or private identifiers; Layer 2 private reads stay default-locked absent explicit instruction.
- **External Publication:** No `git push` or public publishing without explicit Owner instruction.

## Roles and execution defaults

Sol WEB and Neon WEB are coequal Controllers with Infrastructure and Strategy Research [bootstraps](../INDEX.md#choose-a-role-bootstrap). Governance defaults to allowing local offline R&D (code edits, branch integration, local commits, tests, benchmarks, and exposed DEV `< 2026-05-01 UTC` backtests) directly under Owner conversation direction — no formal grant JSONs or multi-stage approval forms. Reserve formal opposite-family independent QA for major scientific claims, core engines, strategy nominations, or production cutovers. Apply [R4.3/R5 routing](../governance/MODEL_AND_RESOURCE_ROUTING.md): fixed model/effort per T3 thread (`gpt-6.3-astra` for Codex; `AGY-A` first for AGY), idle-first exact-base worktree alignment, and exclusive `flock` serialization for heavy 8 GB WSL workloads.

## Read next

- [Active queue](ACTIVE_QUEUE.md) for live task state and immediate next actions.
- [Research 2.2 Blueprint (V1.2)](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) for scientific policy and [S2 work plan (V1.3)](S2_HYBRID_ML_PLAN.md) for the consolidated task roadmap.
- [Runtime data consolidation](../architecture/RUNTIME_DATA_CONSOLIDATION.md) for the deployed 9-domain SQLite topology.
- [Project state](PROJECT_STATE.md) for detailed evidence lineage and limitations.
- [Research registry](../RESEARCH_REGISTRY.md) for formal research eligibility.
