# QUANT — Current Context

**Snapshot:** 2026-12-15 (UTC+08), Research 2.2 S2 work plan V1.3 reconciled; Phase 1 H12/H5-A offline repairs accepted; Phase 2 H3 Stage A offline/synthetic candidates delivered; INFRA-2.0 Gate G0 approved. **Purpose:** compact startup context. See PROJECT_STATE for evidence and ACTIVE_QUEUE for next actions.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system. Engineering `main` (local & GitHub) is at `5488078`; the installed production release last verified in docs is single-HEAD four-wheel **`v1.3.0-runtime-f0e8e9e`** with 9 consolidated domain SQLite stores active and 16 retired pre-cutover files archived under `archive/data-consolidation-20261211T111406Z/`. Local `research/foundation` is at **`254da442`** (offline Research 2.2 Stage 1 integration over the accepted Research 2.1 platform `4a9de232`); Research 1.0 remains archived at `2c370ae`. Frozen B2 remains the deterministic production baseline, not proof of sustained Alpha.

V6.11 deterministic UI remains frozen at `e7df491` (`OWNER_ACCEPTED_LIVE`). Production AI cost-containment switches remain in place (V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off). Natural Radar operation and recurring transport reliability (intermittent `TLS_OR_WIRE_FAILURE`) continue to be monitored; full Feishu provider ACK and production G-H5 automatic writeback remain open.

Default symbols are `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; `HYPEUSDT` and `LINKUSDT` are opt-in. Reference timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Strategy Research 2.2 — current baseline

- [Research 2.2 blueprint V1.2](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) remains the scientific charter; [S2 work plan V1.3](S2_HYBRID_ML_PLAN.md) is the consolidated execution roadmap. The main objective is per-opportunity Hybrid-ML net account value, with H3 PREP/PERF parallelized in Stage A and DEV separately authorized. H4/H5-B are result-driven; H6 Native ML remains open without requiring a profitable hand-built rule.
- Stage 1 is `ACCEPTED_OFFLINE`: synthetic lifecycle replay and bounded non-outcome DATA-03/04 qualification passed independent review and 94 integrated checks. Local foundation `254da442` retains WP1 Decimal oracle parity. Shared DEV `[2021-12-01, 2026-05-01)` UTC remains exposed; no empirical efficacy was established.
- Stage 2: isolated integration `c49baa3` is independently accepted offline. A-ETH and S2-E completed bounded DEV replays without demonstrating positive net value for their tested rules. D and F are blocked on data quality; S2-G has no historical result. Scheduler `6c1fa6f` and F Binder `29c9570` remain pending independent acceptance.
- Closed Research 2.1 baseline: archived at `docs/archive/legacy/project/STRATEGY_RESEARCH_2_1_BLUEPRINT.md`. R2.1 DEV closed at `NO_NOMINATION / STOP` (`K=0`, `QA-NEON-R21-WP4-DEV-20261213`); WP5 deferred.
- Immutable accounting: legacy `M_global=34`, `M_2.0=1` (single-use `F5_B_96H` L2 result `L2_FAIL / NO_STRATEGY_CHANGE`), 36 discrete + 12 continuous prior configurations, and WP4 continuation ledger (`seq 2–313`, `m_delta=0`, `M_2.0=1`) preserved read-only. Closed identities (`F5_B_96H`, H33/H34, R21 F1) remain closed.
- Registry policy remains `v0.3.12`, `OPPORTUNITY_ONLY`, zero qualified Direction engines (last documented state, not live runtime reverified). No machine registry mutation.

- Phase 1 offline engineering is closed: H12 repair `ef7d79f9` has Neon opposite-family exact-head receipt `QA-NEON-R22-S2-H12-REPAIR-20261215` (`ACCEPTED_OFFLINE`, 91/91 checks); H5-A repair `837cba6` has Sol opposite-family `ACCEPTED_OFFLINE` (98/98 checks, 34/34 synthetic parity) and Neon same-family corroboration. H3 Stage A PREP `d877dc7` and PERF `4dc80d2` were delivered against H12 repair `ef7d79f9`; opposite-family exact-head QA and integration remain pending. H3 DEV remains unauthorized; no new economic result.

## Infrastructure 2.0 checkpoint

[INFRA-2.0 Gate G0](../architecture/INFRA20_CONTRACTS.md) approves the pure-stdlib Core, separate API/SSE and Web/Android Terminal, private push and bounded advisory, with execution simulation only. API candidate `b241a22` and preview-only Web Terminal `88520e3` await independent Neon QA and integration. In UI Lab R4.2, the Owner favors Daybreak and Ouroboros; Direct WEB reports both refined for contrast, glass and stable account-panel sizing. This is a fixture preview, not WP-2 or a release. Feishu/Hermes remains the installed fallback.

## Non-negotiable invariants

- `HOLDOUT=LOCKED (>= 2026-05-01 UTC)`; `B2=FROZEN` (5 SHA-256 locked files); `S9=DEFAULT_OFF`; `F2-B=CLOSED`.
- `TRADE_MODE=DISABLED`; `TRADE_API_KEY=NOT_CONFIGURED`; `production.card_update=false`. Zero autonomous order execution.
- Layer 1 public market data is bounded to approved routes (`fapi.binance.com`). Layer 2 private user data is read-only and default-locked absent its exact grant. Layer 3 trade remains disabled.
- No strategy promotion, registry eligibility change, outcome-bearing trial, Stage 2B activation, production deployment, or live provider action without its exact separate Owner authorization.

## Roles and execution defaults

Sol WEB and Neon WEB are coequal Controllers; each family has Infrastructure and Strategy Research [bootstraps](../INDEX.md#choose-a-role-bootstrap). Name one accountable Controller per task. Default is `READ_ONLY_AUDIT_AND_PLANNING` / `NO_AUTO_DISPATCH`. Verify actual executed model family before opposite-family independent QA; Workers cannot self-accept or dispatch follow-on work. Apply [R4.3/R5 routing](../governance/MODEL_AND_RESOURCE_ROUTING.md): fixed model and reasoning effort per thread; Codex GPT-6.3 Astra only; AGY-A first and AGY-B only after quota exhaustion, one AGY account at a time. Keep staggered batch launches.

## Read next

- [Active queue](ACTIVE_QUEUE.md) for current task ownership and next actions.
- [Research 2.2 Blueprint (V1.2)](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) for scientific policy and [S2 work plan (V1.3)](S2_HYBRID_ML_PLAN.md) for the consolidated task roadmap.
- [Runtime data consolidation](../architecture/RUNTIME_DATA_CONSOLIDATION.md) for the deployed 9-domain SQLite topology.
- [Project state](PROJECT_STATE.md) for detailed evidence lineage and limitations.
- [Research registry](../RESEARCH_REGISTRY.md) for formal research eligibility.
