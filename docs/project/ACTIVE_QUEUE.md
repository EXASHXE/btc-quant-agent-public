# QUANT — Active Queue

**As of 2026-12-18 (UTC+08).** Sole live task queue. All follow-on Feishu card, V6.11 UI, and Feishu/Hermes advisory tasks are **retired**; legacy `v1.3.0-runtime-f0e8e9e` stays frozen untouched until INFRA-2.0 Android cutover.

## Strategy Research 2.2 · V2.1 (Dual-Track Parallel R&D + Execution & Shadow Lab)

[V1.2 charter](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · [V2.1 work plan](S2_HYBRID_ML_PLAN.md) · [Registry](../RESEARCH_REGISTRY.md)

| Stage / Track | Status | Next action |
|---|---|---|
| Closed V1.5 + 72H + V2.0 Wave 1 (`25e8a76`, `0bc03dc`, `123934f`) | `PORT-BASE @ 0bc03dc` `ACCEPT_WITH_ADVISORIES` (Neon QA; `KILL_P1` 0/4; fix `P1-PORT-01` 12.5% -> 10% cap); `B-PATH @ 123934f` engine `HOLD` (`P0-BPATH-01`), `SKIP_V20_B_L3` upheld 0/50, `F1-F3` cache `ACCEPT_WITH_ADVISORIES` | Preserve negative results (`P1`, legacy `B1-B4`); supersede legacy V2.0 `FE-ABLATION` / `mean(w)=1.0 META` with ratified V2.1 plan. `CASH` remains incumbent. |
| **Design · `DESIGN-R22-V21-ASTRA`** | `READY_FOR_DISPATCH` (`Astra Local`) | Complete formal design specs for `ML-2 (Delta V_t)` + counterfactual path contract, redesigned `B1/B2` + `P0-BPATH-01` repair checklist, and offline `V21-EXEC-LAB` safety/telemetry architecture. |
| **Wave 1 · `V21-A-PATH-DIAG`** | `READY_FOR_DISPATCH` (`AGY Neon`, base `25e8a76`) | Run MFE/MAE/giveback/early-divergence path economics + uncensored `24H/72H` counterfactual path dataset on all `889` DEV entries (`A1` & `ML-2` input). |
| **Wave 1 · `V21-A-PORT`** | `READY_FOR_DISPATCH` (`AGY Neon`, over `0bc03dc`) | Fix `P1-PORT-01` (`10%` A+B cap) and run exact 5m Decimal shared-margin replay of `MOD_175/AGG_75 x Batch-Weight x DD-Throttle (15%/20%)` + conditional `SOL_SUB` vs equal-risk controls. |
| **Wave 1 · `V21-B-ENGINE-FIX`** | `READY_FOR_DISPATCH` (`AGY Neon` -> `Astra` QA, over `123934f`) | Repair `P0-BPATH-01` off-boundary funding mark look-ahead across float/Decimal/pair-stop paths, align A/B stop parity, and enforce dual-cost peer gates. |
| **Wave 1 · `V21-A-ML-ENTRY`** | `READY_FOR_DISPATCH` (`AGY Neon`, fast-kill screen) | Single-pass L2 Logistic entry screen strictly vs `Batch-Weight` baseline (`> 1` block SE OOS Brier/Log-loss, `>= 3/4` years Adv R lift, `<= 10%` right-tail decile loss); kill immediately on fail. |
| **Wave 2 · `V21-A-ML-HOLD`** | `PLANNED` (post-`PATH-DIAG` & Astra spec) | Train & exact-replay `Delta V_t` post-entry position manager at `4H/8H/12H` vs frozen `X3` at matched risk (trade-grouped CV, zero `X4` repeat). |
| **Wave 2 · `V21-B-REDESIGN`** | `PLANNED` (post-`B-ENGINE-FIX` & Astra spec) | Screen redesigned P0 `B1` (trend continuation + 14-tranche `7D_MOM@14D` control) and `B2` (stress/downtrend vs unconditional short/trend/CASH); `B3`/`B4` stay deferred P2. |
| **Wave 2 · `V21-A-EXEC-MICRO` & `STRESS-S3`** | `PLANNED` (`AGY Neon` + `Astra` QA) | Conservative Maker-exit micro-sim (fill-through + adverse selection) + 16-path Stress & Parity on converged Sleeve A before Owner-gated Shadow / small-live (`>= 500-1,000 USDT`) launch. Sealed Holdout (`>= 2026-05-01 UTC`) remains locked. |

## Infrastructure 2.0 (Gate G0 -> Android Terminal Cutover)

[INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md) · [PRODUCT_ROADMAP](PRODUCT_ROADMAP.md)

| Workstream | Status | Next action |
|---|---|---|
| Phase I-1 · `apps/quant_api` (`b241a22` on `5488078`) | `WORKER_DELIVERED` (40 offline tests reported) | Run offline QA (`Neon WEB` / `Astra Local`), verify API/SSE/`ntfy` contracts and workspace read-only projection |
| Phase I-1 · `apps/terminal` (`88520e3` on `5488078`) | `WORKER_DELIVERED` (preview-only; 21 tests + 8 browser checks reported) | Integrate with `apps/quant_api` offline (`AGY Neon` worker); verify real-account coverage |
| UI Lab R4.2 (Daybreak & Ouroboros themes) | `LOCAL_PREVIEW` | Confirm visual choice on physical Android and port approved tokens into WP-2 `apps/terminal` (keep local-only textures non-redistributed) |
| Phase I-2..I-4 (AI Option C-lite, `TRADE-02` Sim, `StrategyPluginV2`, Android APK & cutover) | `PLANNED` | Dispatch sequentially to `AGY Neon` workers (escalate only extreme-difficulty engines to `Astra`); archive legacy `quant_agent_bridge` upon Owner-approved Android cutover |
| Core Base C03 Hygiene (`5488078`) | `MERGED_LOCAL_AND_GITHUB` | Confirm hosted CI green; no live deployment without Owner approval |

## Execution rules

Use disjoint write sets, align idle T3 worktrees to exact base SHAs (`25e8a76`) before sending prompts, and serialize heavy jobs across threads under the shared exclusive `flock` lock (allowing bounded intra-task multiprocessing of `3-6` workers dynamically capped by `min(6, max(1, (MemAvailable_MiB - 1536) // 700))`, with per-worker single-thread BLAS/OMP: `OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1`). Default T3 worker: **`AGY Neon`**; use **`Astra`** only for extreme-difficulty tasks or explicit Owner request. See [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md).
