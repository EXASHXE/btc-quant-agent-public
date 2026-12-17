# QUANT — Current Context

**Snapshot · 2026-12-17 (UTC+08).** Research 2.2 S2 V1.5 has closed all three P0 tracks (`PATH bcb5be1`, `EXIT 9c864ac`, `H6R2 43ad406`, integrated at `7e4ca6d`), closed rapid risk-baseline revalidation **`PKG-R22-V15-RISK-REVALIDATION`** (`e7880e6`, Neon QA `VERIFIED_CORROBORATED_SAME_FAMILY`, adopting **`2.5% NAV / 5.0x`** `V15_RISK_25_LEV_5`), and closed **`PKG-R22-V15-CONT`** (`77617c1`, parent `e7880e6`, Codex `gpt-6.3-astra` xHigh, Neon opposite-family QA **`ACCEPTED_OFFLINE`**, 18/18 offline tests, Ruff clean, 10/10 manifest hashes verified: **DROP `X4` across ETH/BTC/SOL**; retain `X3` as sole adaptive exit candidate alongside `X0` and `CASH`). **`PKG-R22-V15-JOINT`** (`IN_PROGRESS`, `2.5% NAV / 5.0x`, base `77617c1`, `feat/r22-v15-joint-20261217`, Codex Astra xHigh, unified `7,284`-origin OOS calendar) is now running under the layered **Asset-specific Hybrid-ML Policy** roadmap (`V15-JOINT` -> `V1.6` -> independent `Portfolio`). `CASH` remains incumbent. Local offline R&D follows the four-boundary policy. Infrastructure status remains at its prior checkpoint. See PROJECT_STATE for evidence and ACTIVE_QUEUE for next actions.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system. Engineering `main` (local & GitHub) is at `5488078`; the installed production release last verified in docs is single-HEAD four-wheel **`v1.3.0-runtime-f0e8e9e`** with 9 consolidated domain SQLite stores active and 16 retired pre-cutover files archived under `archive/data-consolidation-20261211T111406Z/`. Local `research/foundation` is at **`254da442`** (offline Research 2.2 Stage 1 integration over the accepted Research 2.1 platform `4a9de232`); Research 1.0 remains archived at `2c370ae`. Frozen B2 remains the deterministic production baseline, not proof of sustained Alpha.

V6.11 deterministic UI remains frozen at `e7df491` (`OWNER_ACCEPTED_LIVE`). Production AI cost-containment switches remain in place (V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off). Natural Radar operation and recurring transport reliability (intermittent `TLS_OR_WIRE_FAILURE`) continue to be monitored; full Feishu provider ACK and production G-H5 automatic writeback remain open.

Default symbols are `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; `HYPEUSDT` and `LINKUSDT` are opt-in. Reference timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Strategy Research 2.2 — current baseline

- The [V1.2 blueprint](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) remains the scientific charter. The [V1.5 work plan](S2_HYBRID_ML_PLAN.md) upgrades S2 from isolated fixed-exit screens to **diagnose exit-free -> recombine features & dynamic exits (X0-X4) -> evaluate end-to-end on L3**, standardized on 10,000 USDT / 1% pre-order NAV risk and shared `BASE_PROXY` + `ADVERSE_PROXY` execution.
- V1.4 Round 1 dual-Controller audits closed with no nomination or Registry change: Sol WEB reported 38/38 unit checks (`ACCEPT_WITH_REVISIONS`); Neon WEB closed opposite-family exact-head QA on H6 `08a894b` (`ACCEPTED_OFFLINE_WITH_FINDINGS`, confirming `P1-H6-01` penalized-intercept bias and 48H variance concentration) and corroborated H3-DIAG `90645c4` and MECH-SCREENS `788bde7` (38/38 offline tests reproduced).
- Astra xHigh adjudicated V1.5 (`PKG-R22-V15-ADJUDICATION`, `PROCEED WITH REVISIONS`) and all three P0 tracks over `68cdbcc` are now independently `ACCEPTED_OFFLINE` and integrated at **`feat/r22-v15-p0-integrated` (`7e4ca6d`, 61/61 combined offline tests)**: `PATH bcb5be1` (Sol opposite-family + Neon corroboration), `EXIT 9c864ac` (Sol opposite-family + Neon corroboration; canonical shared `X0` cache `R22-V15-SHARED-X0-v1` READY), and `H6R2 43ad406` (Neon opposite-family; `P1-H6R2-01` fixed via unified `EXIT` L3 engine, 384/384 exact X0 parity, `0` learned policies clearing the full screen). See [V1.5 P0 closure](PROJECT_STATE.md#s2-v15-p0-closure-and-local-integration-2026-12-17-utc08) and the layered [Asset-specific Hybrid-ML roadmap](S2_HYBRID_ML_PLAN.md#layered-asset-specific-hybrid-ml-evolution-v15-joint--v16--portfolio).
- Stage 1 is `ACCEPTED_OFFLINE`: synthetic lifecycle replay and bounded non-outcome DATA-03/04 qualification passed independent review and 94 integrated checks. Local foundation `254da442` retains WP1 Decimal oracle parity. Shared DEV `[2021-12-01, 2026-05-01)` UTC remains exposed; no empirical efficacy was established.
- Stage 2: isolated integration `c49baa3` is independently accepted offline. A-ETH and S2-E completed bounded DEV replays without demonstrating positive net value for their tested rules. D and F are blocked on data quality; S2-G has no historical result. Scheduler `6c1fa6f` and F Binder `29c9570` remain pending review.
- Closed Research 2.1 baseline: archived at `docs/archive/legacy/project/STRATEGY_RESEARCH_2_1_BLUEPRINT.md`. R2.1 DEV closed at `NO_NOMINATION / STOP` (`K=0`, `QA-NEON-R21-WP4-DEV-20261213`); WP5 deferred.
- Immutable accounting: legacy `M_global=34`, `M_2.0=1` (single-use `F5_B_96H` L2 result `L2_FAIL / NO_STRATEGY_CHANGE`), 36 discrete + 12 continuous prior configurations, and WP4 continuation ledger (`seq 2–313`, `m_delta=0`, `M_2.0=1`) preserved read-only. Closed identities (`F5_B_96H`, H33/H34, R21 F1) remain closed.
- Registry policy remains `v0.3.12`, `OPPORTUNITY_ONLY`, zero qualified Direction engines (last documented state, not live runtime reverified). No machine registry mutation.
- **H3-DEV completed, no nomination.** A3 `653894c` produced 160 account configurations across 16 paths. The ETH selector lost in every path. Primary net return was −7.52% and paired timing lift was −0.45 USDT per origin versus ACTIVITY_MATCHED. [Audit and limitations](PROJECT_STATE.md#h3-dev-evidence-and-v14-audit) distinguish measured outcomes from modeling hypotheses.

## Infrastructure 2.0 checkpoint

[INFRA-2.0 Gate G0](../architecture/INFRA20_CONTRACTS.md) approves the pure-stdlib Core, separate API/SSE and Web/Android Terminal, private push and bounded advisory, with execution simulation only. API candidate `b241a22` and preview-only Web Terminal `88520e3` await integration and verification. In UI Lab R4.2, the Owner favors Daybreak and Ouroboros; Direct WEB reports both refined for contrast, glass and stable account-panel sizing. This is a fixture preview, not WP-2 or a release. Feishu/Hermes remains the installed fallback.

## Four hard boundaries (explicit Owner confirmation required)

- **Sealed Holdout & Promotion:** `HOLDOUT=LOCKED (>= 2026-05-01 UTC)`; no strategy/registry eligibility change without explicit Owner approval.
- **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`; `TRADE_API_KEY=NOT_CONFIGURED`; `production.card_update=false`; `B2=FROZEN`; `S9=DEFAULT_OFF`; `F2-B=CLOSED`. No live orders, production service mutations, or live provider activations without explicit Owner instruction.
- **Private Credentials & Account Data:** Never expose secrets/keys/tokens or private identifiers; Layer 2 private reads stay default-locked absent explicit instruction.
- **External Publication:** No `git push` or public publishing without explicit Owner instruction.

## Roles and execution defaults

Sol WEB and Neon WEB are coequal Controllers with Infrastructure and Strategy Research [bootstraps](../INDEX.md#choose-a-role-bootstrap). Governance defaults to allowing local offline R&D (code edits, branch integration, local commits, tests, benchmarks, and exposed DEV `< 2026-05-01 UTC` backtests) directly under Owner conversation direction — no formal grant JSONs or multi-stage approval forms. Exploratory screens use focused checks and a short log. Reserve formal opposite-family scientific QA for supported candidates ahead of independent confirmation. Production review remains separate. Apply [R4.3/R5 routing](../governance/MODEL_AND_RESOURCE_ROUTING.md): fixed model/effort per T3 thread (`gpt-6.3-astra` for Codex; `AGY-A` first for AGY), idle-first exact-base worktree alignment, and exclusive `flock` serialization for heavy 8 GB WSL workloads.

## Read next

- [Active queue](ACTIVE_QUEUE.md) for live task state and immediate next actions.
- [Research 2.2 Blueprint (V1.2)](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) for scientific policy and [S2 work plan (V1.5)](S2_HYBRID_ML_PLAN.md) for the adjudicated joint-policy execution roadmap.
- [Runtime data consolidation](../architecture/RUNTIME_DATA_CONSOLIDATION.md) for the deployed 9-domain SQLite topology.
- [Project state](PROJECT_STATE.md) for detailed evidence lineage and limitations.
- [Research registry](../RESEARCH_REGISTRY.md) for formal research eligibility.
