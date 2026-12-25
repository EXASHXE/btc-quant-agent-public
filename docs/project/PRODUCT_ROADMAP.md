# QUANT — Product Roadmap V3.1

**Effective · 2026-12-25 (UTC+08).** Product baseline and Dual-Track execution roadmap uniting Offline Strategy Research ([STEP42_POST_R1_RESEARCH_PLAN](STEP42_POST_R1_RESEARCH_PLAN.md)) and Trading Infrastructure ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)). Live task ownership stays in [ACTIVE_QUEUE](ACTIVE_QUEUE.md); this document grants no live trading, deployment, Registry promotion, or Holdout access.

## 1. Product Direction

QUANT is a personal, local, noncommercial quantitative research and automated trading platform organized into two bridged tracks:
- **Track 1 — Offline Strategy Research (`quant_research.studio @ e252960` + Astra `P1-R1`):** Unified causal data (`studio_ref_panel_v2` + `exogenous_s2_v1`), 3-mode SDK, exact-5m physics engine, `spawn + mmap` local compute (`workers=4-6` under R5 `flock`), and fail-closed `StrategyPluginV2` exporter.
- **Track 2 — Trading Infrastructure (`Infra 2.0 @ 967fb69` + `cdebdff`):** Pure-stdlib 3-package Core (`quant_runtime`, `quant_transport`, `quant_core`), loopback FastAPI/SSE + `ntfy`/UnifiedPush + Option C-lite AI + `FOUND-I`/`S2_UPGRADE` (`apps/quant_api`), Capacitor Android terminal (`apps/terminal`, R4.2 TOTK Daybreak/Ouroboros UI), and converged offline Layer 3 Binance USD-M live adapter (`TRADE_MODE=DISABLED`).
- **Feishu/Hermes retired from forward scope:** Legacy `packages/quant_agent_bridge` (`v1.3.0-runtime-f0e8e9e`) stays frozen untouched as fallback only until physical Android 15 `T1-T6` passes, then archives read-only to `archive/infra-1.0-feishu-final`.

## 2. Core Product Decisions

- **3-Tier Research Capital Standard:** `$5,000` primary objective acceptance / `$1,000` intermediate scaling / `$500` micro live-pilot (shadow-replacement; `$500` skip alone is not an alpha veto).
- **Fixed-R Risk & Deterministic Authority:** Manual/runtime risk caps remain `2%` default per trade (`4%` hard ceiling) and `6%` portfolio default (`10%` hard ceiling); `TRADE-02` simulation defaults remain separately bounded (`0.5%` Fixed-R). Deterministic `quant_core` owns market state, eligibility, and protective alarms; AI layers are read/draft-only and never promote `WATCH`/`NO_SETUP` to `EXECUTABLE` or submit orders.
- **Privacy & Persistence:** AI tools inspect non-private market context and sanitized summaries only — never API keys, secrets, tokens, or raw identifiers. Portfolio aggregates include all nonzero positions (including off-universe symbols); ordinary and Algo protective orders are both tracked.

## 3. End-to-End Execution Roadmap (4 Phases)

| Phase | Status | Concrete Scope & Target Outcome |
|---|---|---|
| **Phase 1 · Strategy Discovery, Data Repair & Global Revalidation** | **OFFLINE COMPLETE** (`e252960` + Astra `QA-STAGE-CLOSEOUT-ASTRA-20261225` / `P1-R1`) | Completed `Studio V1` hardening (`spawn + mmap` `workers=4-6`), S1/S2 PIT integration, Swarm R1/R2, S-PACK-1/2, Data Integrity R1/R1B (`studio_ref_panel_v2`), and 123-identity Global Revalidation V1. Two `$5k` DEV finalists admitted for isolated `J3` prep only (`SP2_DEFENSIVE_RB5_R1B_3M` primary, `SP2_BALANCED_RB5_R1B_3M` secondary; `Alpha` `HOLD`, `0` slot replacements). |
| **Phase 2 · Repo Slimming & Infra Cutover** | **OFFLINE COMPLETE / HARDWARE GATE ACTIVE** (`de4b512` & `cdebdff`) | Wave 2 legacy retirement merged (`de4b512`); `P1-B` live adapter, `FOUND-I`, `E-BRIDGE M2`, and `S2_UPGRADE` cache guard integrated and verified offline (`cdebdff`, `261/261`). Remaining gates: clean-cache upgrade rehearsal, physical Android 15 `T1-T6` on real `ntfy`, private Tailscale Serve VPS deploy, and `quant_agent_bridge` archival. |
| **Phase 3 · Isolated `J3` Export -> Shadow / Pilot -> `Stage B`** | **NEXT ACTIVE GATE** *(live/Holdout strictly Owner-gated)* | Encode explicit 3M swap into `studio.export` -> emit `candidate_manifest.json` + pure-stdlib `StrategyPluginV2` for `DEF-3M`/`BAL-3M` -> pass `J3` `0`-diff Research↔Runtime parity -> Owner-authorized `L4 Shadow` / `$500` micro live-pilot & real venue-wire `J4` micro-order canary -> scale to `$1,000-$5,000+` `Stage B`. |
| **Phase 4 · Future Upgrades & Broad Refactoring** | **DEFERRED** until Phase 3 pilot is operational | Add S4 unstructured news/LLM context strictly as read-only advisory (`Option C-lite`, never historical backtests), expand to US-equity linked contracts using S2 session calendars, and run broad post-pilot codebase consolidation. |

## 4. Operating Boundaries

Four hard boundaries govern all phases: (1) Sealed Holdout `>= 2026-05-01 UTC` & Registry promotion locked; (2) `TRADE_MODE=DISABLED` default (no live orders, live provider activations, or production runtime changes without explicit Owner grant); (3) private credentials & Layer 2 reads default-locked; (4) no `git push` or external publication without explicit Owner instruction.
