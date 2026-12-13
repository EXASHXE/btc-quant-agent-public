# QUANT — Current Context

**Snapshot:** 2026-12-13 (UTC+08), Research 2.1 Owner-ratified and INFRA-2.0 Gate G0 approved. **Purpose:** compact startup context. See PROJECT_STATE for evidence and ACTIVE_QUEUE for next actions.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system. Engineering `main` is at `5488078`; the installed legacy release last verified in the docs is `v1.3.0-runtime-f0e8e9e`. Local `research/foundation` fast-forwarded (`--ff-only`, Owner-authorized) from `5d04732` to `4a9de232` (`CTRL-CLOSEOUT-NEON-R21-WP3-20261213`, stacking accepted R2.1 WP1 `ea8326d`, WP2 `a76e2ff`, WP3-A `f479bc3` and WP3-B+C R2 `4a9de232` on Phase 0 base `5d04732`); Research 1.0 remains archived at `2c370ae`. Frozen B2 remains the deterministic production baseline, not proof of sustained Alpha.

The latest maintainer host inspection reports production upgraded to single-HEAD four-wheel **`v1.3.0-runtime-f0e8e9e`** with 9 consolidated domain SQLite stores active and 16 retired pre-cutover files backed up under `archive/data-consolidation-20261211T111406Z/`. V6.11 UI remains frozen at `e7df491` and Owner-accepted live. Production AI cost-containment switches remain in place (V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off). Natural Radar operation and recurring transport reliability (intermittent `TLS_OR_WIRE_FAILURE`) continue to be monitored; full Feishu provider ACK and production G-H5 automatic writeback remain open.

Default symbols are `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; `HYPEUSDT` and `LINKUSDT` are opt-in. Timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Strategy Research 2.1 — current baseline

- Sole active [Research 2.1 blueprint](STRATEGY_RESEARCH_2_1_BLUEPRINT.md): classic discrete opportunity + Hybrid-ML and continuous target exposure + risk control. Initial nine selectable policies: ETH 1h pullback, BTC 4h basis shock, BTC daily continuous risk/timing. SOL and standalone F4 deferred; Core-3 only; DATA-05/X2 expansion paused.
- Foundation `4a9de232` (fast-forwarded from `5d04732` with accepted WP1–WP3 offline platform); shared DATA-03/04 DEV [2021-12-01, 2026-05-01) UTC already exposed; 65 causal features (58 universal, 7 non-BTC cross-asset). Store-wide 1,119 partitions / 2,815,152 rows (Core-3: 795 partitions / 2,006,925 rows); WP2 verified all 477 BTC/ETH L1 study partitions. No acquisition grant.
- Immutable accounting: legacy `M_global=34`, `M_2.0=1` (sealed single-use F5_B_96H L2 result L2_FAIL / NO_STRATEGY_CHANGE; exact identity closed). Existing 36 discrete and 12 continuous explored configurations plus WP4 continuation ledger (`seq 2–313`, `m_delta=0`, `M_2.0=1`) remain disclosed. DATA-05 roster metadata retained without active follow-on. No strategy qualifies from these results.
- Research 2.1 DEV cycle closed at `NO_NOMINATION / STOP` (`K=0`): Neon closed WP1–WP3 (`CTRL-CLOSEOUT-NEON-R21-WP3-20261213`, binding `QA-NEON-R21-WP1-WP2-JOINT-20261213`, `QA-NEON-R21-WP3-A-20261213` and `QA-SOL-R21-WP3-BC-R2-20261213`) and independently accepted WP4 L1 DEV execution and evidence on `4a9de232` (`QA-NEON-R21-WP4-DEV-20261213`), not any strategy. A-ETH is inconclusive after off-grid funding collisions (`HOLD`); neither B-BTC nor A-BTC cleared frozen economic hurdles. WP5 is deferred, L3 (`>= 2026-05-01 UTC`) stays sealed, and no research or runtime promotion follows.
- Owner-selected model/package routing for remaining WP3–WP5 is recorded in [ACTIVE_QUEUE](ACTIVE_QUEUE.md#p1--strategy-research-21); consult it before dispatch. This is a planning preference, not a task grant.
- Registry policy remains v0.3.12, OPPORTUNITY_ONLY, zero qualified Direction engines (last documented state, not live runtime reverified). No machine registry mutation. Historical evidence and ledgers remain read-only; prior Research 2.0 plans are not active.

- Research 2.2 is in planning only: Astra V1.0 proposes policy lifecycle research and shared economic replay. Sol Controller review passed with refinements; Neon independent review and Owner ratification remain pending.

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
- [Research 2.1 Blueprint](STRATEGY_RESEARCH_2_1_BLUEPRINT.md) for all prospective research tasks.
- [Runtime data consolidation](../architecture/RUNTIME_DATA_CONSOLIDATION.md) for the deployed 9-domain SQLite topology.
- [Project state](PROJECT_STATE.md) for detailed evidence lineage and limitations.
- [Research registry](../RESEARCH_REGISTRY.md) for formal research eligibility.
