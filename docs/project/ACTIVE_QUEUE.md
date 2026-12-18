# QUANT — Active Queue

**As of 2026-12-18 (UTC+08).** Sole live task queue. All follow-on Feishu card, V6.11 UI, and Feishu/Hermes advisory tasks are **retired**; legacy `v1.3.0-runtime-f0e8e9e` stays frozen untouched until INFRA-2.0 Android cutover.

## Strategy Research 2.2 · V2.1 (Dual-Track Parallel R&D + Execution & Shadow Lab)

[V1.2 charter](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · [V2.1 work plan](S2_HYBRID_ML_PLAN.md) · [Registry](../RESEARCH_REGISTRY.md)

| Stage / Track | Status | Next action |
|---|---|---|
| Closed V1.5 + 72H + V2.0 Wave 1 (`25e8a76`, `0bc03dc`, `123934f`) | `PORT-BASE @ 0bc03dc` `ACCEPT_WITH_ADVISORIES` (Neon QA; `KILL_P1` 0/4; fix `P1-PORT-01` 12.5% -> 10% cap); `B-PATH @ 123934f` engine `HOLD` (`P0-BPATH-01`), `SKIP_V20_B_L3` upheld 0/50, `F1-F3` cache `ACCEPT_WITH_ADVISORIES` | Preserve negative results (`P1`, legacy `B1-B4`); supersede legacy V2.0 `FE-ABLATION` / `mean(w)=1.0 META` with ratified V2.1 plan. `CASH` remains incumbent. |
| **Design · `DESIGN-R22-V21-ASTRA`** | `DESIGN_READY` (Astra Local, offline only) | Formal A/ML-2, B-engine/redesign and Execution Lab contracts delivered. |
| **`PKG-V21-A-WAVE1` · A-PORT / PATH-DIAG / ML-1** | Astra `ACCEPT_WITH_ADVISORIES` (`d763011`); 10% combined cap resolved; Batch-Weight retained, standalone DD-Throttle and ML-1 rejected. | Keep conclusions scoped to tested risk configurations; correct giveback and post-exit diagnostics before reuse. |
| **`PKG-V21-B-WAVE1` · B-ENGINE-FIX / B-REDESIGN** | Astra `P0_RESOLVED / PARTIAL_HOLD` (`8477ee8`); B1/B2 negative screen accepted; `SKIP_V21_B_L3`. | General engine remains on hold for pair capacity, cross-day partial-close NAV, and settlement tail. No shared A+B replay or promotion. |
| **`PKG-V21-A-WAVE2` · ML-2 / Maker micro-sim / STRESS-S3** | `PARTIAL_QA_EVIDENCE` (`80827d2`): ML-2 rejection independently reproduced; review interrupted on quota. | Check same-bar Maker fill eligibility and stress interpretation before any Shadow readiness claim. |
| **`PKG-V21-EXEC-LAB` · Offline execution/Shadow telemetry** | Interim `HOLD` (`87fc699`); opposite-family review interrupted on quota. | Preserve three safety findings: disconnected submit, undersized protection reconciliation, and non-sticky daily-loss halt. No live activation or forward telemetry. |
| **`V21-W1-QA-FIX`** | Local candidates `20e8a40` (A diagnostics) and `2f4b89b` (B engine); complete sealed bundle and exact-head QA not verified. | Check the repair evidence; do not infer strategy qualification, DD-Throttle acceptance or a lifted B engine hold. |
| **LLM-prior sizing pilot** | `PILOT_COMPLETED_LOCAL` per local report; simplified DEV replay only. | Verify blinding and frozen selection; exact shared-margin replay and independent QA are still open. No hard trade pruning or strategy promotion. |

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
