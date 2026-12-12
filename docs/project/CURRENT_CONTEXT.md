# QUANT — Current Context

**Snapshot:** 2026-12-12 (UTC+08), Research 2.0 blueprint locked and INFRA-2.0 Gate G0 approved. **Purpose:** compact startup context. See PROJECT_STATE for evidence and ACTIVE_QUEUE for next actions.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system. Engineering `main` is at `5488078`; the installed legacy release last verified in the docs is `v1.3.0-runtime-f0e8e9e`. Local `research/foundation` advanced to `5d04732` (Phase 0 base `edd5f1c` + `DRIFT-07/09` patch `64f907d` + historical entry tick-geometry fix `5d04732`); Research 1.0 remains archived at `2c370ae`. Frozen B2 remains the deterministic production baseline, not proof of sustained Alpha.

The latest maintainer host inspection reports production upgraded to single-HEAD four-wheel **`v1.3.0-runtime-f0e8e9e`** with 9 consolidated domain SQLite stores active and 16 retired pre-cutover files backed up under `archive/data-consolidation-20261211T111406Z/`. V6.11 UI remains frozen at `e7df491` and Owner-accepted live. Production AI cost-containment switches remain in place (V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off). Natural Radar operation and recurring transport reliability (intermittent `TLS_OR_WIRE_FAILURE`) continue to be monitored; full Feishu provider ACK and production G-H5 automatic writeback remain open.

Default symbols are `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; `HYPEUSDT` and `LINKUSDT` are opt-in. Timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Strategy Research 2.0 & slimming checkpoint

- **Charter finalized (`CHARTER-QUANT-RESEARCH-2.0-FINAL`):** Owner finalized [STRATEGY_RESEARCH_2_0_CHARTER](STRATEGY_RESEARCH_2_0_CHARTER.md) after reconciling Sol's independent review (`QA-SOL-RESEARCH-2-0-CHARTER-20261211`). Research 1.0 ledgers (`M_global=34`, Trials #30–#34) and legacy `dev_research.sqlite` exit default workflows and remain read-only archived; Research 2.0 starts with a lightweight JSONL ledger at `M_2.0 = 0` (preserving read-only historical pointer `M=34` and honest L1 exposure disclosure), 4-layer data pools (`L1` BTC/ETH/SOL 53m, `L2` LINKUSDT 53m, `L3` LOCKED Holdout `>= 2026-05-01 UTC`, `L4` Forward Shadow), Dual-Track A/B gates, F1–F6 base families, and `ML-04..ML-06` (`PROPOSED_PLANNING_ID` only).
- **Shared data foundation (`DATA-04 R2` `fc1db68`, Sol `ACCEPTED_OFFLINE`):** Full v2 causal feature store (`1,119` partitions, `2,815,152` rows, `65` features across `2021-12` to `2026-04`; `58` universal + `7` non-BTC cross-asset). Production Feature Parity pre-audit completed (`47` Tier A ready, `2` A-Snap/B1-Series, `10` Tier B1 window/cache extensions, `2` Tier B2 spot-host, `4` Tier C prohibited for graduating base strategies), with live Binance USD-M tick sizes verified (`SOLUSDT=0.01`, `LINKUSDT=0.001`).
- **Slimmed research base:** Neon independently accepted `ceb4b9d` offline (82 tests reproduced); that is the pre-Phase-0 baseline, not the current branch tip or proof of strategy efficacy.
- **Master blueprint (`BLUEPRINT-QUANT-R20-V1.3-FULL`, Owner-locked):** Use the single controlling [Strategy Research 2.0 Blueprint V1.3 FULL](STRATEGY_RESEARCH_2_0_BLUEPRINT.md) (Sol consolidation accepted by independent Neon review `QA-NEON-R20-BLUEPRINT-V1-3-FULL-20261212-R1`; superseded V1.0, V1.1, and V1.2 originals archived under `docs/archive/legacy/project/`).
- **Phase 0, Wave 2 & Wave 3 Stage 1 accepted offline (`M_2.0 = 0`):** Phase 0 `DRIFT-07/09` (`64f907d`) and tick-geometry fix (`5d04732`) passed independent opposite-family Neon QA and fast-forwarded onto local `research/foundation`. Wave 2B `T2` multi-calendar addendum (`f469445`, exploratory `X1-T2-12V`) is `ACCEPTED_OFFLINE` and archived on its original `1e69284` lineage. Wave 2A `T1` L1 exploration (`aab02df`, `K_explore=36`, `37` ledger rows, `M_2.0=0`) is `ACCEPTED_OFFLINE`: `4/36` Track A survivors (all `F5`), **`F5_B_96H`** sole prospective L2 nominee (`+0.1131R/trade`, `DSR=0.4438`), `0/32` Track B survivors. Wave 3 Stage 1 pre-outcome prep packages `T3` (`9300f5f`, frozen `F5_B_96H` L2 preregistration + blind audit, `0` LINK outcomes) and `T4` (`94e8217`, offline `DATA-05` PIT universe + `X2` engine, `0` live network) are both `ACCEPTED_OFFLINE` and awaiting separate Owner grants for single-use L2 `verify` (`M_2.0: 0 -> 1`) and `DATA-05` Step 2A roster discovery.
- **Research qualification authority:** Machine-readable `configs/research_registry.json` remains `v0.3.12` (`OPPORTUNITY_ONLY`, `0` qualified Direction engines, Final Holdout `SEALED`). Historical Trials #30, #32, #33, #34 remain closed negative; Trial #31 (`CROWDING_EXHAUSTION_SWING_REV_V1`) remains a limited price-only `L2_PASS` / prospective Stage 2B shadow candidate (default-off).

## Infrastructure 2.0 checkpoint

[INFRA-2.0 Gate G0](../architecture/INFRA20_CONTRACTS.md) approves the target: pure-stdlib Core, separate API/SSE and Web/Android Terminal, private push and bounded advisory, with execution simulation only. The direct WEB API candidate `b241a22` is delivered offline and pending independent QA; Preview-only Web Terminal `88520e3` is also delivered offline, pending independent QA and API integration. The installed Feishu/Hermes fallback remains in place until separately qualified cutover.

## Non-negotiable invariants

- `HOLDOUT=LOCKED (>= 2026-05-01 UTC)`; `B2=FROZEN` (5 SHA-256 locked files); `S9=DEFAULT_OFF`; `F2-B=CLOSED`.
- `TRADE_MODE=DISABLED`; `TRADE_API_KEY=NOT_CONFIGURED`; `production.card_update=false`. Zero autonomous order execution.
- Layer 1 public market data is bounded to approved routes (`fapi.binance.com`). Layer 2 private user data is read-only and default-locked absent its exact grant. Layer 3 trade remains disabled.
- No strategy promotion, registry eligibility change, outcome-bearing trial, Stage 2B activation, production deployment, or live provider action without its exact separate Owner authorization.

## Roles and execution defaults

Sol WEB and Neon WEB are coequal Controllers; each family has Infrastructure and Strategy Research [bootstraps](../INDEX.md#choose-a-role-bootstrap). Name one accountable Controller per task. Default is `READ_ONLY_AUDIT_AND_PLANNING` / `NO_AUTO_DISPATCH`. Verify actual executed model family before opposite-family independent QA; Workers cannot self-accept or dispatch follow-on work. Apply R4.3/R5 routing (`MODEL_AND_RESOURCE_ROUTING.md`) targeting ~1:1:1 long-run substantive workload across Codex, AGY-A, and AGY-B with staggered batch launches.

## Read next

- [Active queue](ACTIVE_QUEUE.md) for current task ownership and next actions.
- [Strategy Research 2.0 Charter](STRATEGY_RESEARCH_2_0_CHARTER.md) for finalized 2.0 rules, Feature Parity tiers, and Phase 0–4 gates.
- [Strategy Research 2.0 Blueprint V1.3 FULL](STRATEGY_RESEARCH_2_0_BLUEPRINT.md) for the single locked full D1–D6 engineering/scientific spec, `NB-01..06`, `DRIFT-01..48`, `T0–T8` packages, and `X1 -> X2 -> X5 -> X3 -> X4` expansion design.
- [Runtime data consolidation](../architecture/RUNTIME_DATA_CONSOLIDATION.md) for the deployed 9-domain SQLite topology.
- [Project state](PROJECT_STATE.md) for detailed evidence lineage and limitations.
- [Research registry](../RESEARCH_REGISTRY.md) for formal research eligibility.
