# QUANT — Current Context

**Snapshot:** 2026-12-12 (UTC+08), post-R5 + 9-domain runtime consolidation (`f0e8e9e`), Research 2.0 Charter finalization, and accepted Option B research slimming (`research/foundation` fast-forwarded to `ceb4b9d`). **Purpose:** compact startup context. See PROJECT_STATE for evidence and ACTIVE_QUEUE for next actions.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot. Engineering `main` (local and remote `origin/main` at **`5488078`** after the C03 R4 fast-forward) houses the minimal four-package production Core Base (`quant_transport`, `quant_runtime`, `quant_core`, `quant_agent_bridge`; 114 Python source files / 52,255 lines), including R5 core minimization (`24bd072`), P0 outbox/ingress fixes (`6e0cfaf`), and 23-to-9 runtime SQLite domain consolidation (`f0e8e9e`). Offline `quant_research` is physically separated on local branch `research/foundation` (**`ceb4b9d`**, `40` Python source files / `17,558` lines after Option B slimming and independent Neon QA), with Research 1.0 permanently archived at immutable Git tag `archive/research-1.0-v1.5-final` (`2c370ae`) and branch `archive/research-1.0` (`2c370ae`). Frozen B2 remains the deterministic production decision baseline; this is an engineering baseline, not proof of sustained Alpha.

The latest maintainer host inspection reports production upgraded to single-HEAD four-wheel **`v1.3.0-runtime-f0e8e9e`** with 9 consolidated domain SQLite stores active and 16 retired pre-cutover files backed up under `archive/data-consolidation-20261211T111406Z/`. V6.11 UI remains frozen at `e7df491` and Owner-accepted live. Production AI cost-containment switches remain in place (V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off). Natural Radar operation and recurring transport reliability (intermittent `TLS_OR_WIRE_FAILURE`) continue to be monitored; full Feishu provider ACK and production G-H5 automatic writeback remain open.

Default symbols are `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; `HYPEUSDT` and `LINKUSDT` are opt-in. Timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Strategy Research 2.0 & slimming checkpoint

- **Charter finalized (`CHARTER-QUANT-RESEARCH-2.0-FINAL`):** Owner finalized [STRATEGY_RESEARCH_2_0_CHARTER](STRATEGY_RESEARCH_2_0_CHARTER.md) after reconciling Sol's independent review (`QA-SOL-RESEARCH-2-0-CHARTER-20261211`). Research 1.0 ledgers (`M_global=34`, Trials #30–#34) and legacy `dev_research.sqlite` exit default workflows and remain read-only archived; Research 2.0 starts with a lightweight JSONL ledger at `M_2.0 = 0` (preserving read-only historical pointer `M=34` and honest L1 exposure disclosure), 4-layer data pools (`L1` BTC/ETH/SOL 53m, `L2` LINKUSDT 53m, `L3` LOCKED Holdout `>= 2026-05-01 UTC`, `L4` Forward Shadow), Dual-Track A/B gates, F1–F6 base families, and `ML-04..ML-06` (`PROPOSED_PLANNING_ID` only).
- **Shared data foundation (`DATA-04 R2` `fc1db68`, Sol `ACCEPTED_OFFLINE`):** Full v2 causal feature store (`1,119` partitions, `2,815,152` rows, `65` features across `2021-12` to `2026-04`; `58` universal + `7` non-BTC cross-asset). Production Feature Parity pre-audit completed (`47` Tier A ready, `2` A-Snap/B1-Series, `10` Tier B1 window/cache extensions, `2` Tier B2 spot-host, `4` Tier C prohibited for graduating base strategies), with live Binance USD-M tick sizes verified (`SOLUSDT=0.01`, `LINKUSDT=0.001`).
- **Option B research slimming (`PKG-R20-PRE0-SLIM-RESEARCH` — `ACCEPTED_OFFLINE` & locally fast-forwarded):** Independent opposite-family Neon WEB QA (`QA-NEON-R20-PRE0-SLIM-RESEARCH-20261212-R2`) accepted Codex Sol (`gpt-6.2-sol`, `high`) commit **`ceb4b9d`** offline (`10/10` checks PASS: `82/82` reproduced offline tests via `run_offline.sh` in `34.04s`, Ruff `0.17.0` clean, `5/5` frozen B2 SHA-256 intact, `5/5` archived `ExitContract.contract_hash` + `common_stop_wrapper_hash` byte-identical, `ml_data/` byte-identical to `2c370ae`, `40` Python source files / `17,558` LOC `-80.9%`, `0` AST hits across 89 deleted paths and `cryptography`, `40/40` module imports verified, `0` diff on protected paths vs `main @ f0e8e9e`). Under explicit Owner authorization, local `research/foundation` fast-forwarded (`--ff-only`) from `2c370ae` to **`ceb4b9d`** with `main` (`f0e8e9e`) and `archive/research-1.0-v1.5-final` (`2c370ae`) unchanged (no push, no production change). Five obsolete worktrees were subsequently removed, leaving only `main` and `research/foundation` active alongside `docs/engineering`.
- **A-00 master blueprint:** V1.1 delivered for Owner review after V1 review feedback. Phase 0 is not dispatched; see PROJECT_STATE for execution and approval evidence.
- **Research qualification authority:** Machine-readable `configs/research_registry.json` remains `v0.3.12` (`OPPORTUNITY_ONLY`, `0` qualified Direction engines, Final Holdout `SEALED`). Historical Trials #30, #32, #33, #34 remain closed negative; Trial #31 (`CROWDING_EXHAUSTION_SWING_REV_V1`) remains a limited price-only `L2_PASS` / prospective Stage 2B shadow candidate (default-off).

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
- [Runtime data consolidation](../architecture/RUNTIME_DATA_CONSOLIDATION.md) for the deployed 9-domain SQLite topology.
- [Project state](PROJECT_STATE.md) for detailed evidence lineage and limitations.
- [Research registry](../RESEARCH_REGISTRY.md) for formal research eligibility.
