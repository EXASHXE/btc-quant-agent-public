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
- **Terminal visual direction:** Confirmed display baseline in `ui-lab/evidence/PKG-INFRA20-UI-R42-TOTK-POLISH/` (mobile preview `QUANT-R42-TOTK-Mobile-v3.html`): A+C finance aesthetic with refined **Daybreak** (warm parchment/jade/gold light theme) and **Ouroboros** (muted dark jade theme), high contrast, non-color-dependent gain/loss cues, equalized desktop metric panels, and >= 44 px mobile touch targets. Functional adaptation in `apps/terminal` adds multi-strategy cards, optional-TP / dynamic-exit previews, account/risk-lock banners, and Step-Up Kill Switch controls.

## 3. Priority tracks

1. **Strategy Research 2.2 · Consolidated 5+1 Stage Packages ([S2_HYBRID_ML_PLAN](S2_HYBRID_ML_PLAN.md), [ACTIVE_QUEUE](ACTIVE_QUEUE.md)):** Close `EXEC-LAB` safety audit (`PKG-R22-A1-QA`), run modular Alpha L1/L2 (`PKG-R22-B-ALPHA`), build & QA the unified shared 5m engine + causal Maker bounds (`PKG-R22-AC-ENGINE` -> `PKG-R22-AC-QA`), and complete L3 factorial / daily-loss / small-account validation (`PKG-R22-L3-JOINT` -> `PKG-R22-FINAL-QA`). Keep `SHADOW / SMALL LIVE = NOT_READY` until `Q`, S3 Holdout, and Registry gates pass.
2. **INFRA-2.0 Consolidated Phase I (`INFRA-1` + `INFRA-2`, [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)):**
   - **`INFRA-1` (`PKG-INFRA20-S1-CORE-SURFACE`):** Complete `apps/quant_api` (`b241a22`) offline QA + `apps/terminal` (`88520e3`) live-API integration + confirmed R4.2 TOTK UI polish + strategy-agnostic de-coupling + pure-stdlib `StrategyPluginV2` ABI / `L4 Shadow` lane + strategy-agnostic Option C-lite 6-tool AI (starts immediately, zero Research wait).
   - **`INFRA-2` (`PKG-INFRA20-S2-EXEC-ANDROID`):** Upon `Gate J1` (`PKG-R22-A1-QA`), promote `EXEC-LAB` stdlib core into `quant_core/execution_kernel.py` + `automation_policy.py` (`B09`/`B10`/`B12`) + `trade_fixture.py` (`GTX`/TTL/funding/faults) + `quant-execution-worker` (`SIMULATION`) + `/v1/commands` & full `/v1/attribution` (`execution_lift`) + Terminal Sim/Risk-Lock/Step-Up Kill-Switch UI + Capacitor Android APK (`ntfy`/UnifiedPush real-device qualification) + legacy `quant_agent_bridge` archival (`archive/infra-1.0-feishu-final`).
3. **Phase II — Live Pilot (`PILOT-1` · `PKG-INFRA20-P2-LIVE-PILOT`):** Upon `Gate J2` (`PKG-R22-FINAL-QA` + Owner S3/Registry decision), execute Stage A (bind candidate manifest into `StrategyPluginV2`, 0-diff Research↔Runtime parity, `>= 7d` live-feed `L4 Shadow` + `SIMULATION` Paper burn-in) followed by Owner-gated Stage B (bounded Binance USD-M Layer 3 live adapter, micro-order safety/Algo-SL/restart/Kill-Switch canary, and isolated small-capital Live Pilot). Owner accepts experimental principal loss, while execution correctness, stop protection, account safety, and fault recovery remain non-negotiable gates.

## 4. Operating boundaries

- Layer 1 public market GETs stay route-allowlisted; Layer 2 private GETs stay default-locked; Layer 3 `TRADE_MODE=DISABLED` (`SIMULATION` testing only until explicit live arming).
- Frozen B2 remains the deterministic baseline (`S9=DEFAULT_OFF`); Holdout `>= 2026-05-01 UTC` stays locked; second venue and live autonomy remain deferred until product and scientific gates justify them.
