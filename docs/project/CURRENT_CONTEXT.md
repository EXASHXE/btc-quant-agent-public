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

## Research 2.2 V2.0 summary

- **Closed V1.5 + 72H extension:** `V15-JOINT` (`066ba5b`, Neon opposite-family `ACCEPTED_OFFLINE`) and `SHORT-EXT-72H` (`3787ea5`, Astra Local opposite-family `ACCEPT_WITH_ADVISORIES`, Neon corroborated) closed with clean code base **`feat/r22-v20-base` (`25e8a76`)**.
- **Frozen Sleeve A (`4H-72H`) baseline:** **`ETH Q40:X3@24H`**, **`BTC Q40:X3_PROT@72H`**, **`SOL Q40:X3@24H`** (`SOL X3_PROT@72H` retained as sole single-test substitution in `V20-PORT-BASE`; ETH `M2_FADE_REJ` and SOL bare `X3@72H` dropped).
- **Approved R2.2 V2.0 architecture & risk budget:** Shared single-account `10,000 USDT` capital, **`2.5% NAV` per-trade risk**, **`<= 7.5% NAV` Sleeve A total committed risk** (with `5.0%` control), **`<= 10.0% NAV` Sleeve A+B combined risk**, **`<= 5.0x` gross notional leverage**. PORT-BASE (`0bc03dc`) passed opposite-family offline QA with advisories; Astra Local put the B-PATH engine (`123934f`) on `HOLD` for funding look-ahead but independently upheld `SKIP_V20_B_L3`. The proposed V2.1 roadmap is not ratified. See ACTIVE_QUEUE for next actions.
- **Holdout & Shadow cadence:** Keep Sealed Holdout (`>= 2026-05-01 UTC`) untouched now; Sleeve A may enter `L4 Forward Shadow` after 16-path stress & parity; reserve one-shot Holdout reveal for the converged final system.
- **Immutable accounting:** `M_global=34`, `M_2.0=1` (`F5_B_96H` closed), R2.1 WP4 ledger (`seq 2-313`, `m_delta=0`), closed identities (`F5_B_96H`, H33/H34, R21 F1), and Registry `v0.3.12` (`OPPORTUNITY_ONLY`, `0` qualified Direction engines) stay untouched.

## Infrastructure 2.0 summary

Gate G0 ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)) directs full transition to pure-stdlib 3-package Core + `apps/quant_api` (loopback REST/SSE, `ntfy` OS push, AI Option C-lite, simulation-only `TRADE-02`) + `apps/terminal` (Web -> Capacitor Android APK). **No further Feishu card, V6.11 UI, or Feishu/Hermes advisory development.** UI Lab R4.2 (Daybreak / Ouroboros themes) remains a local preview awaiting Android verification and WP-2 integration.

## Active roles & four hard boundaries

- **Roles:** `Neon Local` (`AGY gemini-4-neon xhigh`, Primary Local Controller) · `Astra Local` (`gpt-6.3-astra`, Architect for periodic audits/planning/design) · `Neon WEB` (optional Web/mobile Controller) · Local T3 Workers (**`AGY Neon` primary**; **`Astra`** only for extreme-difficulty tasks or explicit Owner request). See [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md).
- **Four hard boundaries (explicit Owner confirmation required):** (1) Sealed Holdout `>= 2026-05-01 UTC` & strategy/Registry promotion; (2) live trading, live providers, and production runtime/service changes (`TRADE_MODE=DISABLED`); (3) private credentials and Layer 2 reads; (4) `git push` / external publication. Local offline R&D is default-allowed under Owner direction.
