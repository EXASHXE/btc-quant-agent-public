# Research 2.2 · S2 Dual-Horizon, Shared-Margin & Meta-ML Work Plan (V2.0)

**Updated · 2026-12-17 (UTC+08).** Active V2.0 execution roadmap under the [V1.2 scientific charter](STRATEGY_RESEARCH_2_2_BLUEPRINT.md), reconciled from `Astra Local` QA/design and `Neon WEB` / Owner review. Live queue: [ACTIVE_QUEUE](ACTIVE_QUEUE.md); verified evidence: [PROJECT_STATE](PROJECT_STATE.md). Local code base: **`feat/r22-v20-base` (`25e8a76`)**. `CASH` remains incumbent; Sealed Holdout (`>= 2026-05-01 UTC`) remains locked.

**2026-12-18 review checkpoint (not a V2.1 approval).** Astra Local held the B-PATH engine while independently upholding `SKIP_V20_B_L3`; see [PROJECT_STATE](PROJECT_STATE.md). For Sleeve A, Astra proposes testing `MOD_175 × Batch-Weight` against an equal-risk control in the order engine before stress/parity. Its favorable fixed-fill revaluation is not a fresh replay. The exposed 2026 segment weakened even before costs, and maker exits lack fill evidence. Later discussion keeps new medium-horizon mechanisms and a narrowly scoped churn-hazard challenger open as research ideas, not prerequisites for A or approved tasks. V2.0 remains the planning baseline.

## 1. Completed V1.5 + 72H Baseline & Frozen Sleeve A

| Stage | Pin & QA Verdict | Verified scientific takeaway |
|---|---|---|
| V1.5 P0 + Risk Reval + CONT | `7e4ca6d` -> `e7880e6` -> `77617c1` (`ACCEPTED_OFFLINE`) | `2.5% NAV / 5.0x` validated (`0%` cap/capacity clipping); `X4` dropped across all 3 assets; `X3` retained as sole adaptive exit |
| `PKG-R22-V15-JOINT` | `066ba5b` (Neon opposite-family `ACCEPTED_OFFLINE`, 35/35 tests) | Rule champions cleared screen on all 3 assets; Native ML and Hybrid failed to supersede simple rules; `108/120` concurrent drawdown days in 2026 stub |
| `PKG-R22-V15-SHORT-EXT-72H` | `3787ea5` -> **`25e8a76`** (Astra Local opposite-family `ACCEPT_WITH_ADVISORIES`, 37/37 tests; `P2-72H-01` `74h10m` fixed, 95/95 tests) | **BTC** upgraded cleanly to `Q40:X3_PROT@72H` (`+73.6%`, LBWO `+24.4%`, beat 24H all 4 years); **ETH** retained `Q40:X3@24H` (`+69.3%`, 72H gains came from 2025 only); **SOL** retained `Q40:X3@24H` (`+23.5%`, `PROT@72H` kept as 1x shared-account substitution only); ETH `M2_FADE_REJ` and SOL bare `X3@72H` dropped |

**Frozen Sleeve A (`4H-72H`, pure rules, never muddied with ad-hoc features):**
- **ETHUSDT:** `M1_COMP_BO_Q40:X3@24H` · **BTCUSDT:** `M1_COMP_BO_Q40:X3_PROT@72H` · **SOLUSDT:** `M1_COMP_BO_Q40:X3@24H` (`X3_PROT@72H` single test in `V20-PORT-BASE`).
- Hard stop remains frozen `1.5 x ATR_4H(14)` (functions as a `3.6%-9.0%` tail-risk fuse under `X3`; `2.0x ATR` already falsified in `V15-PATH`; zero ATR-multiplier grid sweeps). A structural box-anchored stop (clamped to `[1.0, 2.5]x ATR`) is deferred as low-priority future work only after core V2.0 stages close.

## 2. Shared-Margin Account & Layered Risk Budget (Pre-Staged Priority #1)

All sleeves execute on **one shared `10,000 USDT` account** under paired identical-decision `BASE_PROXY` (`6.5 bp/side`) and `ADVERSE_PROXY` (`10 bp/side`) with actual funding, `1s` activation -> next tradable `5m` open, `10%` prior-bar capacity, `3s` cancel latency, and `PROTECTIVE_FIRST / LOW_THEN_HIGH`:

- **P0 parameter-free risk guardrails (Owner-locked):**
  - Per-trade risk: **`2.5% NAV`** (`250 USDT` L2 reference budget).
  - **Sleeve A total committed risk:** **`<= 7.5% NAV`** primary (allows full 3-asset concurrency with zero artificial cross-asset blocking), compared against **`<= 5.0% NAV`** control (max 2 full concurrent slots; simultaneous triggers split pro-rata).
  - **Sleeve A + B combined committed risk:** **`<= 10.0% NAV`** (guarantees `>= 2.5%` headroom for Sleeve B even when Sleeve A holds 3 concurrent trades).
  - **Total gross notional leverage:** **`<= 5.0x`** (sum of absolute notionals). Same-symbol rules: no same-direction stacking, reject opposite-direction additions; `B1` dual-leg pair consumes one `2.5%` budget atomically.
- **P1 1D slow-regime filter (single transparent rule, no parameter search):** Daily UTC `00:00` check — if BTC trailing 7D return `< 0` and `>= 2/3` symbols fell over trailing 7D, halve next-day new net-long risk (shorts and market-neutral pairs unchanged). **Hard kill gate:** must not reduce any of 2023/2024/2025 annual return by `> 5 pp`, must retain `>= 90%` of 2023-2025 cumulative return, lift full-DEV adverse `Ret/DD >= +10%`, and cut 2026 stub DD by `>= 15%`. Fail any condition -> delete immediately.

## 3. Sleeve B (`3D-14D` Hard Cap — Orthogonal Second Cashflow)

Reject `28D+/60D` slow trends. Daily UTC `00:00` decision clock, `1.5 x ATR_1D(14)` stop scale, **`Purge >= 14D + 2h10m`**, `14D/28D` contiguous-block SEs, non-overlapping `>= 14D` circular day shifts, explicit cumulative funding accounting, and **low degrees of freedom (`0-2` fixed parameters, zero per-asset ML on sparse 14D trades)**.

| Priority | Candidate | Economic mechanism & specific audit requirement |
|---|---|---|
| **B1** | Cross-sectional relative strength | Rank BTC/ETH/SOL by 7D vol-normalized return; long #1 / short #3 equal-vol paired (`1 x 2.5%` budget); exit on rank flip or 7D. `B-PATH` compares unstopped vs pair-spread stop vs single-leg `1.5x ATR_1D` linked stop and audits pair-composition concentration (check SOL/BTC degeneration). |
| **B2** | Spot-led active flow | 3D standardized spot net taker flow aligned with price and stronger than perp flow; exit when divergence closes or 7D. Reuses local 53-month `DATA-03` spot/perp `5m` klines. |
| **B3** | 3D crowding (diagnostic) | 3D settled funding + published premium both at rolling 90/10 extremes; **mandatory long/short split** (short-squeeze long vs overheated short) plus **momentum-carry control** to avoid repeating `M3_DISLOC_FADE`. |
| **B4** | 7D-14D trend-efficiency (control) | 7D net displacement + path efficiency; exit on daily direction failure or 14D. Retained only if delivering material portfolio lift. |

**Sleeve B hard advance gate:** (1) beats `CASH` and simple peers in both `BASE` & `ADVERSE` L3 with positive adverse LBWO; (2) adverse L2 timing lift `> 1` SE on both `14D` and `28D` blocks; (3) **2026 stub downside conditional correlation `corr(rA, rB | rA < 0) <= 0.30`** and mean B return `>= 0` on A's worst 20% days; (4) adding B to the shared account lifts adverse `Ret/DD >= +10%` with positive LBWO over A-only.

## 4. Feature Engineering 2.0 (3 Blocks, 7 Net-New Features, Zero Downloads)

Reuse verified local `DATA-04` (`frame=1d/4h` causal features) and `DATA-03` (`5m` spot/perp klines; 53 months `2021-12..2026-04`). Drop `robust GK` in round 1.

| Block | Reused `DATA-04` | Net-new causal features | Primary target |
|---|---|---|---|
| **F1 · Spot-led & absorption** | `taker_buy_imbalance`, `bar_signed_quote_flow`, `cvd_quote_norm_20` | (1) 3D standardized spot-minus-perp flow diff; (2) active-flow price-response residual; (3) 3D flow-direction persistence | `B2`, Sleeve A Meta-ML |
| **F2 · Crowding & carry** | `funding_event_carry_bps_day`, `premium_index_bps` | (4) 3D cumulative settled funding; (5) standardized premium vs settled funding deviation | `B3`, carry filter |
| **F3 · Relative value & breadth** | `rel_return_vs_btc_6/24`, `btc_residual_return_24`, `trend_efficiency_20` | (6) 7D vol-adjusted relative return; (7) 3-asset directional breadth | `B1`, portfolio regime |

**One-Block-At-A-Time kill gate:** Test `parent + single block` on identical calendar/signals/capital. A block advances only if `ADVERSE ΔL2 > 1 block SE`, `ADVERSE ΔL3 > 0`, `ΔRet/DD > 0`, `LBWO > 0` vs parent, `BASE` agrees in sign, and dropping the best year does not flip sign. Failed blocks are deleted whole (no cherry-picking columns).

## 5. Hybrid Meta-ML (Sleeve A Setups Only) & Anti-Pseudo-Leverage Rule

Apply ML strictly on Sleeve A rule setups (`~1,016` pooled OOS `Q40` events / `~2,570` `M1_UNCOND` events; never on sparse 14D Sleeve B):
1. **Priority #1 — 3-asset pooled L2 Logistic (`Y = 1[full rule path adverse net R > 0]`):** Origin-grouped cross-asset temporal splits with mature-train calibration. **Learnability pre-gate:** must beat per-asset constant training probability on both OOS Brier and Log-loss (at least one `> 1` block SE) AND show `> 1 SE` realized adverse net R spread between top/bottom probability buckets before entering L3.
2. **Priority #2 — Continuous sizing `w in [0.5, 1.25]` (conditional on #1 passing):** Causal training-mapped scaling with **mandatory `mean(w) = 1.0` normalization** (batch pro-rata or pre-allocated causal budget blocks; zero future OOS rescaling). Must improve **both** return per committed risk (`sum(net_PnL) / sum(committed_risk)`) and compounded `Ret/MaxDD` at matched average risk, or drop and keep pure rules.

## 6. Holdout Conservation, Eliminated Work & Execution Discipline

- **Holdout & L4 Shadow:** Do **not** unseal Holdout (`>= 2026-05-01 UTC`) on single-sleeve A alone. Freeze Sleeve A identity and optionally run `L4 Forward Shadow` after 16-path stress & parity; reserve **one single system-level Holdout reveal** after `PORT-BASE`, `B`, `FE`, and `META` converge (`A + passing B/Meta` or `A-only` shared portfolio).
- **Explicitly eliminated:** Full-clock Native ML direct return regression, 4H `X4` continuation, 15m entry micro-tuning, V1.6 3-architecture model race, `28D/60D` slow trends, standalone `48H` grid, ATR-multiplier grid sweeps, ETH `M2_FADE_REJ`, SOL bare `X3@72H`, round-1 `robust GK`, mandatory `OI`, and unablated feature dumps.
- **Compute & routing:** R5 outer exclusive `flock` lock + bounded `3-6` intra-task workers (`min(6, max(1, (MemAvailable_MiB - 1536) // 700))`, per-worker single-thread BLAS/OMP); `float64` vectorized screening + stratified & final-champion exact Decimal `lifecycle.py` parity (`0` decision flips). Default T3 worker: **`AGY Neon`**; `Astra` only for extreme difficulty or Owner request.
