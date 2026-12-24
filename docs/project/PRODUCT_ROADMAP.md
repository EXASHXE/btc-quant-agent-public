# QUANT — Product Roadmap V3.0

**Effective · 2026-12-23 (UTC+08).** Product baseline and Dual-Track execution roadmap uniting Offline Strategy Research ([STEP42_POST_R1_RESEARCH_PLAN](STEP42_POST_R1_RESEARCH_PLAN.md)) and Trading Infrastructure ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)). Does not authorize live trading, deployment, Registry promotion, or Holdout access; live task ownership lives in [ACTIVE_QUEUE](ACTIVE_QUEUE.md).

## 1. Product Direction

QUANT is a personal, local, noncommercial quantitative research and automated trading platform organized into two cleanly bridged tracks:
- **Track 1 — Offline Strategy Research (`quant_research.studio @ 13f170f`):** Unified causal data, 3-mode SDK, R3.1 exact-5m physics engine, local compute controller, and fail-closed `StrategyPluginV2` exporter (`ACCEPT_WITH_ADVISORIES`, `workers=1` default).
- **Track 2 — Trading Infrastructure (`Infra 2.0 @ 967fb69` + `P1-B @ 37f363c`):** Pure-stdlib 3-package Core (`quant_runtime`, `quant_transport`, `quant_core`), loopback FastAPI/SSE + `ntfy`/UnifiedPush + Option C-lite AI (`apps/quant_api`), Capacitor Android terminal (`apps/terminal`, confirmed R4.2 TOTK Daybreak/Ouroboros UI), and decoupled offline Layer 3 Binance USD-M live adapter (`TRADE_MODE=DISABLED`).
- **Feishu/Hermes retired from forward scope:** Legacy `packages/quant_agent_bridge` (`v1.3.0-runtime-f0e8e9e`) stays frozen untouched as fallback only until physical Android 15 `T1–T6` passes, then archives read-only to `archive/infra-1.0-feishu-final`.

## 2. Core Product Decisions

- **3-Tier Research Capital Standard:** `$5,000` primary objective strategy acceptance / `$1,000` intermediate scaling / `$500` micro live-pilot (shadow-replacement; `$500` micro-skip alone is not an alpha veto).
- **Fixed-R Risk & Deterministic Authority:** Manual/runtime risk caps remain 2% default per trade (hard ceiling 4%) and 6% portfolio default (hard ceiling 10%); `TRADE-02` simulation defaults remain separately bounded (`0.5%` Fixed-R). Deterministic `quant_core` owns market state, eligibility, and protective alarms; AI layers are read/draft-only and never promote `WATCH`/`NO_SETUP` to `EXECUTABLE` or submit orders.
- **Privacy & Persistence:** Authorized AI tools may inspect non-private market context and sanitized summaries, never API keys, secrets, tokens, or raw identifiers. Portfolio aggregates include all nonzero positions (including off-universe symbols); ordinary and Algo protective orders are both tracked.

## 3. End-to-End Execution Roadmap (4 Phases)

| Phase | Gate / Sequencing | Concrete Scope & Target Outcome |
|---|---|---|
| **Phase 1 · Strategy Discovery & Leaderboard** | **ACTIVE NOW** (`Studio V1 @ 13f170f` accepted offline) | Complete Batch 1 Tier 1 exact-5m reproduction (`PKG-STUDIO-BATCH1-REPRO`), unlock safe `workers=4–6` via `spawn + mmap` (closing QA P2-2), integrate lightweight S1/S2 exogenous PIT feeds (macro, US equities `SPY/QQQ/VIX/DXY/US10Y/COIN/MSTR`, stablecoin/ETF flows, FOMC/CPI/NFP calendar — also establishing US-session alignment), and run Heterogeneous Swarm Round 1 (`R1–R7`) to surface **1–3** robust after-cost strategies at the `$5,000` primary tier. |
| **Phase 2 · Repo Slimming & Infra Cutover** | Parallel (`P1-B` QA now; Wave 2 after Batch 1; Android cutover on physical device) | (1) Complete independent Neon opposite-family QA of `P1-B` (`37f363c`); (2) execute Wave 2 legacy cleanup (immutable Git archive tags, retire `~132k LOC` superseded research runners, prune archived branches, compress cold evidence); (3) pass physical Android 15 `T1–T6` on real `ntfy`, deploy converged Stage A runtime (`967fb69`), and archive `quant_agent_bridge`. |
| **Phase 3 · Export -> Micro Live-Pilot -> Automated Trading** | Strictly gated on winning Strategy QA + `P1-B` QA + Owner explicit authorization | Export winning strategy via `studio.export` -> `candidate_manifest.json` + pure-stdlib `StrategyPluginV2` -> pass `J3` `0`-diff Research↔Runtime parity -> run `L4 Shadow` / `$500` micro live-pilot & `J4` micro-order canary -> scale to `$1,000–$5,000+` Owner-authorized `Stage B` automated execution. |
| **Phase 4 · Future Upgrades** | **Strictly deferred** until Phase 3 proves core crypto strategy profitability | Add S4 unstructured news/LLM event analysis strictly as a **read-only advisory reference** (`Infra 2.0` Option C-lite context, never a historical backtest input or deterministic stop override), and expand into US-equity linked contracts building on Phase 1 S2 session-calendar infrastructure. |

## 4. Operating Boundaries

Four hard boundaries govern all phases: (1) Sealed Holdout `>= 2026-05-01 UTC` & Registry promotion locked; (2) `TRADE_MODE=DISABLED` default (no live orders, live provider activations, or production runtime changes without explicit Owner grant); (3) private credentials & Layer 2 reads default-locked; (4) no `git push` or external publication without explicit Owner instruction.
