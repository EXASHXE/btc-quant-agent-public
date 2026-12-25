# QUANT — Code Repository Agent Instructions

Stateless code-repo contract for workers and controllers operating in this repository. Live pins, active queue, and routing/R5 details live on the `docs/engineering` branch (`AGENTS.md`, `CURRENT_CONTEXT.md`, `ACTIVE_QUEUE.md`, `OPERATING_CONTRACT.md`).

## Architecture (Dual-Track, Layered Acyclic DAG)

- **Pure-Stdlib Core Base (`packages/` — zero third-party or `quant_research` imports):**
  - `quant_runtime`: Runtime config, version-independent paths, and `quantctl`.
  - `quant_transport`: Allowlisted Layer 1 public GETs, Layer 2 read-only signed GETs, Layer 3 `FixtureExchange` / gated USD-M live adapter contracts, clock/budget guards, and SQLite utilities.
  - `quant_core`: Causal market admission, `5/5` frozen B2/clock kernel, Radar, Guardian, `trade_planner`, `StrategyPluginV2`, `L4 Shadow`, `venue_rules`, and `execution_kernel` (`quant` CLI).
  - `quant_agent_bridge`: **Frozen legacy fallback** (`v1.3.0-runtime-f0e8e9e`); zero forward Feishu/V6/Hermes development — retained read-only until physical Android `T1-T6` cutover.
- **Track 1 — Offline Research (`packages/quant_research/src/quant_research/studio/` on research branches):** Unified 6-module causal data/SDK/engine/compute/API/export platform (`spawn + mmap` `workers=4-6` under outer R5 `flock`, `$5,000 / $1,000 / $500` tiers). Zero reverse imports from `packages/{quant_runtime,quant_transport,quant_core}`.
- **Track 2 — Infra 2.0 Applications (`apps/` on infra branches):** `apps/quant_api` (loopback `127.0.0.1` FastAPI/SSE, `ntfy`/UnifiedPush, S2 exogenous feed, read/draft-only AI Option C-lite, `quant-execution-worker`) and `apps/terminal` (zero-Firebase Capacitor Android/web terminal).

## Branch Topology

- `main`: Pure-stdlib Core Base.
- Research branches (`feat/*`, `t3/*`): Offline `quant_research.studio` stacked on Core ABI (`research/foundation` superseded).
- Infra 2.0 branches (`feat/infra20-*`, `t3/*`): Converged `apps/`, `StrategyPluginV2`, `execution_kernel`, and offline Stage B adapter.
- `docs/engineering`: Canonical documentation, live pins, active queue, operating contract, and verified evidence index.

## Four Hard Boundaries & Non-Negotiable Locks

Explicit Owner confirmation is required for:
1. **Sealed Holdout & Promotion:** `>= 2026-05-01 UTC` stays locked and unread; no strategy or `configs/research_registry.json` promotion.
2. **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`; no live orders, live provider activations, production install/state mutations, or `systemctl` changes.
3. **Private Credentials & Account Data:** Never expose, stage, or log secrets, tokens, or private identifiers; Layer 2 private reads stay default-locked.
4. **External Publication:** No `git push` or public publishing.

Outside these four boundaries, Owner-directed offline R&D in disjoint worktrees is default-allow (zero ceremonial approval gates). Always preserve:
- **5/5 SHA-256 frozen files (never edit):** `quant_core/{model,engine_v1,strategy_v1,risk_v1}.py` and `quant_transport/clock.py`.
- **Core & runtime invariants:** Pure-stdlib `packages/{quant_runtime,quant_transport,quant_core}`, `quant_core.market_context` zero-IO, `127.0.0.1` API binding, `PRAGMA journal_mode=DELETE` on existing SQLite domains, and deterministic-over-AI authority (`WATCH`/`NO_SETUP` never promoted to `EXECUTABLE`).

## Data, Causality & Offline Verification

- Enforce strict causality (`available_ms <= decision_ms`): never use forming candles or post-fill fields as completed evidence; preserve gaps, freshness, and provenance; no synthetic fallback in live mode.
- Run QA offline via `scripts/qa/run_offline.sh <pytest targets>` (blocks non-loopback network, writes JUnit/logs outside git), pin BLAS/OMP/Polars threads to `1`, and serialize heavy jobs under outer R5 `flock`.
- Keep QA source worktrees and sealed evidence strictly read-only; separate `DIRECTLY_INSPECTED` / `REPRODUCED_OFFLINE` from `WORKER_REPORTED`.
