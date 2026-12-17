# QUANT — Current Context

**Snapshot · 2026-12-17 (UTC+08).** Personal, local, noncommercial quantitative research and decision-support system. `CASH` remains incumbent; all four hard boundaries remain intact.

## Active pins & baseline

| Surface | Branch / Release | Exact Pin | State |
|---|---|---|---|
| **Engineering Core** | `main` & `origin/main` | `5488078` | 4-package Core Base (`quant_runtime`, `quant_transport`, `quant_core`, `quant_agent_bridge`); 5 frozen B2/clock files intact |
| **Installed Runtime** | `v1.3.0-runtime-f0e8e9e` | `f0e8e9e` | 9 consolidated domain SQLite stores; frozen legacy fallback only — **all follow-on Feishu card work retired** |
| **Offline Research Base** | `research/foundation` | `254da442` | R2.2 S1 over accepted R2.1 `4a9de232` (R1.0 archived `2c370ae`) |
| **Research 2.2 V1.5 Tip** | `feat/r22-v15-joint-20261217` | `066ba5b` | `V15-JOINT` **`ACCEPTED_OFFLINE`** (Neon opposite-family QA over `CONT 77617c1` -> `RISK e7880e6` -> `P0 7e4ca6d`); ready for `Astra Local` S3/V1.6 design |
| **Infra 2.0 Candidates** | Isolated Phase I-1 branches | `b241a22` / `88520e3` | Clean-slate `apps/quant_api` & preview `apps/terminal` (Gate G0 approved); pending integration & QA |

Default universe: `BTCUSDT`, `ETHUSDT`, `SOLUSDT` (`HYPEUSDT`, `LINKUSDT` opt-in). Timeframes: 1D / 4H / 1H / 15m / 5m.

## Research 2.2 V1.5 summary

- **Approved risk baseline:** **`2.5% NAV / 5.0x` max leverage** (`V15_RISK_25_LEV_5`), validated in `PKG-R22-V15-RISK-REVALIDATION` (`e7880e6`, 0 PATH flips, 0% leverage-cap/capacity clipping, `CONT` gate 100% preserved).
- **Closed stages:** P0 (`PATH bcb5be1`, `EXIT 9c864ac`, `H6R2 43ad406`, integrated `7e4ca6d`), `RISK-REVALIDATION` (`e7880e6`), and `CONT` (`77617c1`, Neon opposite-family `ACCEPTED_OFFLINE`: **DROP `X4`** across ETH/BTC/SOL; `X3` retained as sole adaptive exit alongside `X0` and `CASH`).
- **V1.5 closeout (`PKG-R22-V15-JOINT`, `066ba5b`, Neon opposite-family `ACCEPTED_OFFLINE`):** Verified 35/35 offline tests, Ruff clean, 12/12 output + 17/17 input SHA-256 hashes, strict `< 2026-05-01 UTC` bounds, and 10/10 independent L3 recomputations (`0.0` diff). All three assets cleared V1.5 screen via rule policies (`ETH Q40:X0@12H +36.2%` parsimony pick / `Q40:X3 +69.3%` highest edge, `BTC Q40:X3 +33.5%`, `SOL Q40:X3 +22.7%` adverse L3; neither Native ML nor Hybrid superseded simple rules); `108/120` concurrent drawdown days in 2026 stub (`P2-JOINT-01/02`). Ready for `Astra Local` S3 confirmation vs V1.6 audit.
- **72H extension:** Separate V1.5 DEV follow-up is running from `066ba5b`; interim ETH/BTC outputs are not the final three-asset readout. The accepted JOINT result and S3 design status are unchanged.
- **Immutable accounting:** `M_global=34`, `M_2.0=1` (`F5_B_96H` closed), R2.1 WP4 ledger (`seq 2-313`, `m_delta=0`), closed identities (`F5_B_96H`, H33/H34, R21 F1), and Registry `v0.3.12` (`OPPORTUNITY_ONLY`, `0` qualified Direction engines) stay untouched.

## Infrastructure 2.0 summary

Gate G0 ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)) directs full transition to pure-stdlib 3-package Core + `apps/quant_api` (loopback REST/SSE, `ntfy` OS push, AI Option C-lite, simulation-only `TRADE-02`) + `apps/terminal` (Web -> Capacitor Android APK). **No further Feishu card, V6.11 UI, or Feishu/Hermes advisory development.** UI Lab R4.2 (Daybreak / Ouroboros themes) remains a local preview awaiting Android verification and WP-2 integration.

## Active roles & four hard boundaries

- **Roles:** `Neon WEB Infra` & `Neon WEB Research` (Controllers) · `Astra Local` (`gpt-6.3-astra`, Architect for periodic audits/planning/design; replaces retired `Sol WEB`) · Local T3 Workers (**`AGY Neon` primary**; **`Astra`** only for extreme-difficulty tasks or explicit Owner request). See [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md).
- **Four hard boundaries (explicit Owner confirmation required):** (1) Sealed Holdout `>= 2026-05-01 UTC` & strategy/Registry promotion; (2) live trading, live providers, and production runtime/service changes (`TRADE_MODE=DISABLED`); (3) private credentials and Layer 2 reads; (4) `git push` / external publication. Local offline R&D is default-allowed under Owner direction.
