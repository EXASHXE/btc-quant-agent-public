# QUANT — Active Queue

**As of 2026-12-17 (UTC+08).** Sole live task queue. All follow-on Feishu card, V6.11 UI, and Feishu/Hermes advisory tasks are **retired**; legacy `v1.3.0-runtime-f0e8e9e` stays frozen untouched until INFRA-2.0 Android cutover.

## Strategy Research 2.2 · V2.0 (Dual-Horizon + Shared Margin + Feature 2.0 + Meta-ML)

[V1.2 charter](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · [V2.0 work plan](S2_HYBRID_ML_PLAN.md) · [Registry](../RESEARCH_REGISTRY.md)

| Stage / Track | Status | Next action |
|---|---|---|
| Closed V1.5 + 72H (`066ba5b` -> `3787ea5` -> **`25e8a76`**) | **`ACCEPTED_OFFLINE` / `ACCEPT_WITH_ADVISORIES`** (`V15-JOINT` Neon QA; `SHORT-EXT-72H` Astra Local opposite-family QA; `feat/r22-v20-base @ 25e8a76` fixes `P2-72H-01` `74h10m`, 95/95 tests) | Sleeve A frozen as **`ETH Q40:X3@24H`**, **`BTC Q40:X3_PROT@72H`**, **`SOL Q40:X3@24H`** (`SOL PROT@72H` single shared-account substitution test only). `CASH` remains incumbent. |
| **Step 1 · `PKG-R22-V20-PORT-BASE`** | **`READY_TO_DISPATCH`** (`AGY Neon` on `25e8a76`) | Run single `10,000 USDT` shared-margin Sleeve A account: **`7.5%` total risk primary** vs **`5.0%` control** (`<= 5.0x` gross leverage), 1x `SOL PROT@72H` substitution, plus P1 1D slow-regime filter (strict 2023-2025 harmlessness gate). |
| **Step 2 · `PKG-R22-V20-B-PATH`** | **`READY_TO_DISPATCH`** (`AGY Neon` on `25e8a76`, R5 3-6 workers) | Vectorized `3/5/7/10/14D` path screen (net of real funding, `DATA-03` + `DATA-04 1d`) for `B1` (cross-sectional RS: spread vs leg stop + pair composition), `B2` (spot-led active flow), `B3` (crowding: long/short split + carry control), `B4` (trend-efficiency control), plus 2026 downside conditional correlation vs Sleeve A. |
| Step 3 · `PKG-R22-V20-B-L3` | `PLANNED` (post-`B-PATH`) | Full `lifecycle.py` L3 + shared-margin (`<= 10.0%` A+B total risk) test for `B-PATH` survivors only; enforce 14D/28D block SE `> 1`, `corr(rA, rB | rA<0) <= 0.30`, and `>= +10%` portfolio Ret/DD lift. |
| Step 4 · `PKG-R22-V20-FE-ABLATION` | `PLANNED` (post-`PORT-BASE`) | One-Block-At-A-Time ablation of 3 orthogonal feature blocks (`F1` Spot-led/absorption, `F2` Crowding/carry, `F3` Relative value/breadth; 7 net-new features) on Sleeve A & passing Sleeve B; kill entire block on failure. |
| Step 5 · `PKG-R22-V20-META` | `PLANNED` (post-`FE-ABLATION`) | Hybrid Meta-ML strictly on Sleeve A rule setups: 3-asset pooled L2 Logistic (`Y = 1[adv net R > 0]`) learnability pre-gate -> continuous sizing `w in [0.5, 1.25]` with **`mean(w) = 1.0`** anti-pseudo-leverage normalization. |
| Step 6 · `PKG-R22-V20-STRESS-S3` | `PLANNED` (`Astra Local` audit + `AGY Neon` exec) | 16-path stress + parity on converged system (`A + passing B/Meta` or `A-only` shared portfolio). Sleeve A may enter `L4 Forward Shadow` early; reserve one-shot Sealed Holdout (`>= 2026-05-01 UTC`) reveal for final converged system. |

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
