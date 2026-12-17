# Research 2.2 · S2 Joint Policy & Full-Lifecycle Work Plan (V1.5 -> S3 / V1.6)

**Updated · 2026-12-17 (UTC+08).** Active execution plan under the [V1.2 scientific charter](STRATEGY_RESEARCH_2_2_BLUEPRINT.md). Live task status is owned by [ACTIVE_QUEUE](ACTIVE_QUEUE.md); verified evidence lives in [PROJECT_STATE](PROJECT_STATE.md). `CASH` remains incumbent; Holdout `>= 2026-05-01 UTC` remains sealed.

## 1. Shared V1.5 Execution & Evaluation Contract (`2.5% NAV / 5.0x`)

- **Approved risk baseline (`V15_RISK_25_LEV_5`):** `10,000 USDT` starting capital, **`2.5%` pre-order NAV risk** (`250 USDT` L2 reference budget), **`5.0x` max leverage**, `1.5 x completed ATR_4H(14)` frozen hard stop from signal close (upgraded from `1%/3x` after `PKG-R22-V15-RISK-REVALIDATION` `e7880e6` confirmed `0%` cap/capacity clipping and preserved rankings).
- **Execution & costs:** Effective-dated MECH filters, lot rounding, margin checks; `1s` activation -> next tradable `5m` open; `10%` prior-completed-bar conserved volume cap; `3s` cancel latency; `PROTECTIVE_FIRST` / `LOW_THEN_HIGH`; paired identical-decision `BASE_PROXY` (`6.5 bp/side`) and `ADVERSE_PROXY` (`10 bp/side`) plus actual funding and forced costs.
- **Calendar & controls:** December 2021 warm-up, 2022 training seed, expanding yearly OOS folds `2023/2024/2025/2026-stub` locked to one uniform `0h` OOS grid (`7,284` scheduled origins through `2026-04-28 UTC`; `50h10m` contractual purge before every split and `< 2026-05-01T00:00:00Z`). Keep `ETHUSDT`, `BTCUSDT`, and `SOLUSDT` independent.
- **Three-level separation:** `L1` calibration/MSE, `L2` paired R per scheduled clock + retrospective 19-shift intact full-day circular `ACTIVITY_MATCHED` null (`4..40` UTC days, 7d/14d block SE), and `L3` continuous single-slot account economics vs `CASH`, `MOMENTUM_24H_12H`, and `CONSTANT` peers. Disclose any SOL Nov 2023 mark-gap exposure explicitly.

## 2. Completed V1.5 Stages & Current Checkpoint

| Stage | Commit / Status | Key scientific takeaway |
|---|---|---|
| P0 · `PATH`, `EXIT`, `H6R2` | `7e4ca6d` (`ACCEPTED_OFFLINE`, 61/61 tests) | Retained `1.5x ATR` hard stop; `X3` causal state invalidation led adaptive exits; fixed `P1-H6-01` & `P1-H6R2-01`; `0/54` fixed-exit ML policies passed (`CASH` incumbent) |
| P0.5 · `RISK-REVALIDATION` | `e7880e6` (`VERIFIED_CORROBORATED_SAME_FAMILY`) | Verified `2.5% NAV / 5.0x` baseline: `0` PATH flips, `0%` leverage/capacity clipping, `CONT` gate 100% preserved, H6R2 `CASH` incumbent |
| P1 · `CONT` (Q4 `X4`) | `77617c1` (`ACCEPTED_OFFLINE`, Neon opposite-family QA) | **DROPPED `X4`** across ETH/BTC/SOL (`ETH -10.6%`, `BTC +10.6%` / LBWO `-3.4%`, `SOL -30.4%` / `0` HOLDs vs `X3` `+69.3% / +33.5% / +22.7%`). `X3` retained as sole adaptive exit |
| Closeout · `JOINT` | `066ba5b` (`ACCEPTED_OFFLINE`, Neon opposite-family QA) | Evaluated 3 entry paradigms (Rule-based vs Native ML vs Hybrid Meta-Policy) × `{X0, X3}` on uniform `7,284`-origin calendar (`35/35` tests, `10/10` independent L3 recomputations `0.0` diff). Rule champions cleared screen on all 3 assets (`ETH Q40:X0@12H` parsimony / `Q40:X3` dominant edge, `BTC Q40:X3`, `SOL Q40:X3`); `108/120` concurrent 2026-stub drawdown days |

## 3. Economic Promotion Bar & Parsimony Rule

A candidate qualifies for **S3 independent confirmation planning** (never Registry promotion) iff:
1. Beats `CASH`, `MOMENTUM_24H_12H`, and `CONSTANT` in L3 on both `BASE_PROXY` and `ADVERSE_PROXY`, with positive adverse L3 leave-best-week-out (LBWO) lead;
2. Beats `CASH` and 19-shift `ACTIVITY_MATCHED` null mean in L2 on both costs, with adverse timing lift `> 1` weekly (`7d`) block SE;
3. Zero unexplained SOL Nov 2023 mark-gap distortion;
4. **Parsimony:** A learned Native ML or Hybrid Meta-Policy supersedes a simpler clearing rule only if it beats that rule on both adverse L2 paired R/clock and adverse L3 (including positive LBWO lead vs that rule).

## 4. Forward Roadmap (`S3` Confirmation · `V1.6` Adaptation · `Portfolio`)

After Neon opposite-family QA of `V15-JOINT` (`066ba5b`) and `Astra Local` architectural/scientific audit:

1. **S3 Independent Confirmation (for verified `JOINT` rule champions):** Freeze exact candidate identities, execution contracts, 16-path stress matrix (cost, latency, fill/probe ordering, and synchronized 2026-style drawdown stress), multiplicity accounting, and candidate-specific parity before any Owner-gated Holdout reveal.
2. **`V1.6` Asset-Specific Models & Full-Lifecycle Adaptation (hypothesis-driven, no blind grid sweeps):**
   - *Three-architecture model comparison:* Asset-independent vs pooled shared vs shared-backbone + asset-specific heads (testing whether Hybrid Meta-Policy / `M2_CONT_REJ` setups gain incremental value over simple rules).
   - *Six adaptive decision levers (staged by evidence):* regime-adaptive entry thresholds, conditional structural stops, dynamic TP / partial scale-out beyond rigid 12-bar `X2`, dynamic horizon, finer `1H`/`15m` entry timing refinement, and `D3` dynamic risk allocation.
3. **Independent `Portfolio Optimization` (post-`V1.6` / S3):** Cross-asset opportunity ranking, shared-margin capital allocation, and concurrent correlation drawdown caps directly addressing synchronized multi-asset drawdowns.

Heavy DEV jobs serialize across threads under the shared exclusive `flock` lock; inside a single locked job, bounded intra-task multiprocessing (`3–6` workers dynamically capped by `min(6, max(1, (MemAvailable_MiB - 1536) // 700))`) is permitted with per-worker single-thread BLAS/OMP (`OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1`). Default T3 execution worker: **`AGY Neon`**; escalate to **`Astra`** only for extreme-difficulty engines or explicit Owner request.
