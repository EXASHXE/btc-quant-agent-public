# QUANT — Active Queue

**As of 2026-12-17 (UTC+08).** Sole live task queue. All follow-on Feishu card, V6.11 UI, and Feishu/Hermes advisory tasks are **retired**; legacy `v1.3.0-runtime-f0e8e9e` stays frozen untouched until INFRA-2.0 Android cutover.

## Strategy Research 2.2 (V1.5 Closeout -> S3 / V1.6 / Portfolio)

[V1.2 charter](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · [S2 work plan](S2_HYBRID_ML_PLAN.md) · [Registry](../RESEARCH_REGISTRY.md)

| Stage / Track | Status | Next action |
|---|---|---|
| P0 (`PATH bcb5be1`, `EXIT 9c864ac`, `H6R2 43ad406`, integrated `7e4ca6d`) | `ACCEPTED_OFFLINE` (closed) | Preserve read-only; `CASH` incumbent |
| P0.5 · `PKG-R22-V15-RISK-REVALIDATION` (`e7880e6`) | `VERIFIED_CORROBORATED_SAME_FAMILY` (closed) | **`2.5% NAV / 5.0x`** (`V15_RISK_25_LEV_5`) adopted; `cache_25_5x` read-only |
| P1 · `PKG-R22-V15-CONT` (`77617c1`) | `ACCEPTED_OFFLINE` (closed, Neon opposite-family QA) | **`X4` DROPPED** across ETH/BTC/SOL; `X3` retained as sole adaptive exit |
| **Closeout · `PKG-R22-V15-JOINT` (`066ba5b`)** | **`ACCEPTED_OFFLINE`** (closed; Codex Astra xHigh on `77617c1`; Neon opposite-family QA: 35/35 tests, Ruff clean, 12/12 out + 17/17 in SHA-256, 10/10 independent L3 recomputations `0.0` diff, 2 advisories `P2-JOINT-01/02`) | Closed. Rule champions cleared screen on all 3 assets (`ETH Q40:X0@12H` / `Q40:X3`, `BTC Q40:X3`, `SOL Q40:X3`); trigger **`Astra Local`** audit & planning for S3 confirmation (including ETH `X3` vs `X0@12H` decision & 2026 synchronized drawdown stress) vs `V1.6` |
| DEV follow-up · `PKG-R22-V15-SHORT-EXT-72H` | `RUNNING` in T3 (Neon xHigh requested; local starting head `066ba5b`; 2.5% NAV / 5x). ETH/BTC interim outputs present; SOL and final evidence pending at check. | Review the complete three-asset DEV bundle against the accepted JOINT baseline. No S3 entry, promotion or Holdout action inferred. |
| Next · **S3 Confirmation** | `READY_FOR_DESIGN` (`Astra Local`) | Freeze exact S3 confirmation spec (ETH `Q40:X3` vs `X0@12H`, 16-path + concurrent 2026 drawdown stress, multiplicity accounting, candidate parity) before any Owner-gated Holdout reveal |
| Next · **`V1.6` Adaptation & `Portfolio`** | `PLANNED` (post-`JOINT` QA) | `V1.6`: 3-architecture model comparison (independent vs pooled vs shared-backbone) + full-lifecycle adaptive parameters (including Hybrid/M2 follow-up); `Portfolio`: cross-asset ranking, dynamic capital allocation, and concurrent drawdown caps |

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

Use disjoint write sets, align idle T3 worktrees to exact base SHAs before sending prompts, and serialize heavy jobs across threads under the shared exclusive `flock` lock (allowing bounded intra-task multiprocessing of `3–6` workers dynamically capped by `min(6, max(1, (MemAvailable_MiB - 1536) // 700))`, with per-worker single-thread BLAS/OMP: `OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1`). Default T3 worker: **`AGY Neon`**; use **`Astra`** only for extreme-difficulty tasks or explicit Owner request. See [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md).
