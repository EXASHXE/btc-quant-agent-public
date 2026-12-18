# QUANT — Product Roadmap V2.2

**Effective · 2026-12-18 (UTC+08).** Product baseline and priorities under Gate G0 ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)) and Strategy Research 2.2 ([STRATEGY_RESEARCH_2_2_BLUEPRINT](STRATEGY_RESEARCH_2_2_BLUEPRINT.md)). Does not authorize live trading, deployment, or Holdout access; live work status lives in [ACTIVE_QUEUE](ACTIVE_QUEUE.md).

## 1. Product direction

QUANT is a personal, local, noncommercial quantitative research and decision-support platform transitioning to **INFRA-2.0** (mobile-first Web -> native Capacitor Android terminal + loopback API/SSE + `ntfy` OS push + pluggable AI Option C-lite + simulation-first `TRADE-02`) paired with an eventually autonomous Research 2.2 strategy pipeline.

- **Feishu/Hermes retired from forward scope:** No further Feishu card, V6.11 UI, or Feishu/Hermes advisory development. Legacy `packages/quant_agent_bridge` stays frozen untouched as fallback during INFRA-2.0 bring-up and is archived read-only (`archive/infra-1.0-feishu-final`) upon Owner-approved Android cutover.
- **Universe & timeframes:** Default `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; `HYPEUSDT` and `LINKUSDT` opt-in. Reference stack: 1D / 4H / 1H / 15m / 5m.

## 2. Core product decisions

- **Fixed-R risk (manual/runtime):** 2% default per trade (configurable 2-4%, hard ceiling 4%); 6% aggregate portfolio risk (configurable 6-10%, hard ceiling 10%). Compute from account equity, protective stop distance, fees, and correlation checks; fail closed (`SIZING_UNAVAILABLE`) when inputs are missing. Automation defaults in `TRADE-02` remain separately bounded (`0.5%` Fixed-R simulation default).
- **Deterministic authority & fallback:** Deterministic `quant_core` owns market state, eligibility, and protective alarms. Model timeouts/failures never drop an eligible deterministic opportunity or critical Guardian alert, and a model never promotes `WATCH` / `NO_SETUP` to `EXECUTABLE`.
- **Privacy & persistence:** Authorized AI tools may inspect non-private market context and sanitized account/order/journal summaries, never API keys, secrets, tokens, or raw identifiers. Portfolio aggregates include all nonzero positions (including off-universe symbols); ordinary and Algo protective orders are both tracked; exchange observations, manual journal, and prospective scorecard stay distinct sources joined by stable IDs.
- **Terminal visual direction:** Retain the A+C finance aesthetic with refined **Daybreak** (warm parchment/jade/gold light theme) and **Ouroboros** (muted dark jade theme), high contrast, non-color-dependent gain/loss cues, equalized desktop metric panels, and >= 44 px mobile touch targets.

## 3. Priority tracks

1. **Strategy Research 2.2 · Post-W2 Three-Line Convergence ([S2_HYBRID_ML_PLAN](S2_HYBRID_ML_PLAN.md)):** Close `EXEC-LAB` safety remediation (Line A), evaluate zero-PnL distillation / multi-horizon `X3` enhancements in exact 5m Decimal replay (Line B), and resolve causal Maker execution, daily-loss coupling, and small-account risk on primary candidate `PORT_MOD_175+BATCH+SOL_SUB` (Line C). Keep `SHADOW / SMALL LIVE = NOT_READY` until Track A & C gates pass; gate runtime eligibility strictly via [RESEARCH_REGISTRY](../RESEARCH_REGISTRY.md) and demand-driven `StrategyPluginV2`.
2. **INFRA-2.0 Core Surface (`WP-1` + `WP-2`):** Complete offline QA and integration of `apps/quant_api` (REST/SSE/`ntfy` push) with `apps/terminal` (real-account coverage + Daybreak/Ouroboros tokens).
3. **INFRA-2.0 Intelligence, Simulation & Cutover (`WP-3`..`WP-6`):** Deliver Option C-lite 6-tool AI workbench (`WP-3`), simulation-only `TRADE-02` execution worker with mandatory `B09`/`B10`/`B12` safety fixes (`WP-4`), demand-driven `StrategyPluginV2` (`WP-5`), and Capacitor Android APK + legacy bridge archival (`WP-6`).

## 4. Operating boundaries

- Layer 1 public market GETs stay route-allowlisted; Layer 2 private GETs stay default-locked; Layer 3 `TRADE_MODE=DISABLED` (`SIMULATION` testing only until explicit live arming).
- Frozen B2 remains the deterministic baseline (`S9=DEFAULT_OFF`); Holdout `>= 2026-05-01 UTC` stays locked; second venue and live autonomy remain deferred until product and scientific gates justify them.
