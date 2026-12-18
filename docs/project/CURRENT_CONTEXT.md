# QUANT — Current Context

**Snapshot · 2026-12-18 (UTC+08).** Personal, local, noncommercial quantitative research and decision-support system. `CASH` remains incumbent; all four hard boundaries remain intact.

## Active pins & baseline

| Surface | Branch / Release | Exact Pin | State |
|---|---|---|---|
| **Engineering Core** | `main` & `origin/main` | `5488078` | 4-package Core Base (`quant_runtime`, `quant_transport`, `quant_core`, `quant_agent_bridge`); 5 frozen B2/clock files intact |
| **Installed Runtime** | `v1.3.0-runtime-f0e8e9e` | `f0e8e9e` | 9 consolidated domain SQLite stores; frozen legacy fallback only — **all follow-on Feishu card work retired** |
| **Offline Research Base** | `research/foundation` | `254da442` | R2.2 S1 over accepted R2.1 `4a9de232` (R1.0 archived `2c370ae`) |
| **Research 2.2 V2.0 Base** | `feat/r22-v20-base` | `25e8a76` | Clean local V2.0 base over `SHORT-EXT-72H 3787ea5` (`P2-72H-01` `74h10m` fixed, 95/95 offline tests passing) |
| **Infra 2.0 Candidates** | Isolated Phase I-1 branches | `b241a22` / `88520e3` | Clean-slate `apps/quant_api` & preview `apps/terminal` (Gate G0 approved); pending integration & QA |

Default universe: `BTCUSDT`, `ETHUSDT`, `SOLUSDT` (`HYPEUSDT`, `LINKUSDT` opt-in). Timeframes: 1D / 4H / 1H / 15m / 5m.

## Research 2.2 V2.1 summary

- **Closed V1.5 + 72H & V2.0 Wave 1:** `V15-JOINT` (`066ba5b`), `SHORT-EXT-72H` (`3787ea5` -> clean code base **`feat/r22-v20-base @ 25e8a76`**), `PORT-BASE` (`0bc03dc`, Neon opposite-family `ACCEPT_WITH_ADVISORIES`, `P1-PORT-01` 12.5% vs 10% cap to fix before A+B reuse, `KILL_P1` 0/4), and `B-PATH` (`123934f`, Astra opposite-family `HOLD` on engine for `P0-BPATH-01` funding mark look-ahead; `SKIP_V20_B_L3` upheld 0/50; `F1-F3` cache separately `ACCEPT_WITH_ADVISORIES`).
- **Frozen Sleeve A (`4H-72H`) baseline:** **`ETH Q40:X3@24H`**, **`BTC Q40:X3_PROT@72H`**, **`SOL Q40:X3@24H`** (`SOL X3_PROT@72H` conditional substitution under throttled/moderate tiers only).
- **Ratified R2.2 V2.1 architecture ([S2_HYBRID_ML_PLAN](S2_HYBRID_ML_PLAN.md)):** Dual-track parallel R&D + independent Execution & Shadow Lab (`TRADE_MODE=DISABLED`):
  - **Lane A (`4H-72H`):** `A1` MFE/MAE/counterfactual path diagnostics (`V21-A-PATH-DIAG`), `A2` Hybrid ML (fast-kill `ML-1` screen strictly vs `Batch-Weight`; core `ML-2` post-entry `Delta V_t`; `ML-3` execution), `A3` shared-margin `MOD_175/AGG_75 x Batch-Weight x DD-Throttle` exact replay (`V21-A-PORT`, `<= 10.0%` A+B cap), and `A4` execution telemetry.
  - **Lane B (`3D-14D`):** Repair `P0-BPATH-01` (`V21-B-ENGINE-FIX`) first, then redesigned P0 mechanisms (`B1` trend continuation + 14-tranche control; `B2` market stress/downtrend); `B3` funding/basis & `B4` universe expansion deferred to P2.
  - **Execution & Shadow Lab (`V21-EXEC-LAB`):** Offline safety/telemetry design for identical-signal synthetic execution and Shadow simulation; minimum-account figures are proxy-based, not verified live limits.
- **V2.1 execution checkpoint:** Astra accepted A Wave 1 with advisories and upheld B1/B2's negative screen. The B funding look-ahead is resolved on the repaired head; the general B engine remains on partial hold. A Wave 2 (`80827d2`) and offline Execution Lab (`87fc699`) have same-family corroboration; opposite-family QA is underway. ML-2 failed the worker screen, and simulated maker/stress results do not start Shadow or live execution.
- **Holdout & Shadow cadence:** Keep Sealed Holdout (`>= 2026-05-01 UTC`) locked and segregated from forward telemetry; reserve one-shot Holdout reveal for the converged final system.
- **Immutable accounting:** `M_global=34`, `M_2.0=1` (`F5_B_96H` closed), R2.1 WP4 ledger (`seq 2-313`, `m_delta=0`), closed identities (`F5_B_96H`, H33/H34, R21 F1, P1 filter, legacy B1-B4), and Registry `v0.3.12` (`OPPORTUNITY_ONLY`, `0` qualified Direction engines) stay untouched; track V2.1 families under `M_v21`.

## Infrastructure 2.0 summary

Gate G0 ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)) directs full transition to pure-stdlib 3-package Core + `apps/quant_api` (loopback REST/SSE, `ntfy` OS push, AI Option C-lite, simulation-only `TRADE-02`) + `apps/terminal` (Web -> Capacitor Android APK). **No further Feishu card, V6.11 UI, or Feishu/Hermes advisory development.** UI Lab R4.2 (Daybreak / Ouroboros themes) remains a local preview awaiting Android verification and WP-2 integration.

## Active roles & four hard boundaries

- **Roles:** `Neon Local` (`AGY gemini-4-neon xhigh`, Primary Local Controller) · `Astra Local` (`gpt-6.3-astra`, Architect for periodic audits/planning/design) · `Neon WEB` (optional Web/mobile Controller) · Local T3 Workers (**`AGY Neon` primary**; **`Astra`** only for extreme-difficulty tasks or explicit Owner request). See [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md).
- **Four hard boundaries (explicit Owner confirmation required):** (1) Sealed Holdout `>= 2026-05-01 UTC` & strategy/Registry promotion; (2) live trading, live providers, and production runtime/service changes (`TRADE_MODE=DISABLED`); (3) private credentials and Layer 2 reads; (4) `git push` / external publication. Local offline R&D is default-allowed under Owner direction.
