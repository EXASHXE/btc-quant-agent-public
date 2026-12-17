# Research 2.2 · S2 Dual-Track Parallel R&D & Execution Lab Plan (V2.1)

**Ratified · 2026-12-18 (UTC+08).** Active V2.1 execution roadmap under the [V1.2 scientific charter](STRATEGY_RESEARCH_2_2_BLUEPRINT.md), reconciled from Owner direction, GPT/Astra V2.1 design review, and Neon Local Wave 1 forensic audit. Live queue: [ACTIVE_QUEUE](ACTIVE_QUEUE.md); verified evidence: [PROJECT_STATE](PROJECT_STATE.md). Local code base: **`feat/r22-v20-base` (`25e8a76`)** (`PORT-BASE @ 0bc03dc` accepted with `P1-PORT-01` advisory; `B-PATH @ 123934f` engine on `HOLD` for `P0-BPATH-01`, `F1-F3` cache `ACCEPT_WITH_ADVISORIES`). `CASH` remains incumbent; Sealed Holdout (`>= 2026-05-01 UTC`) remains locked; `TRADE_MODE=DISABLED`.

## 1. Strategic Pivot (V2.0 -> V2.1) & Verified Wave 1 Baseline

Wave 1 proved two structural facts on exposed DEV (`2023-01-01 .. 2026-04-27`, `889` paired Sleeve A trades):
1. **Sleeve A bottleneck is cost drag + bidirectional chop drawdown, not missing entry features:** `PORT_AGG_75` drops from `+494.65%` (`6.5 bp/side`) to `+205.28%` / `44.79%` MaxDD (`10.0 bp/side`, `70.6%` of L3 gross profit consumed by fees+impact, L3 break-even `13.92 bp/side`, `401` `X3_INVAL_4H` exits losing `-130.37 R`, annual mean R decaying `+0.137 -> +0.101 -> +0.073 -> -0.133`). Cross-asset synchronized entries (`batch >= 2`, `408` trades) generate `+68.22 R` across all 3 assets while isolated entries (`batch = 1`, `481` trades) net `-3.20 R`. All 7 net-new `F1-F3` features show `|t| <= 1.27` at entry (`t=0`). `P1` 1D slow-regime filter failed `0/4` gates (`KILL_P1`).
2. **Legacy `B1-B4` failed (`SKIP_V20_B_L3` upheld 0/50):** `B1` churned on 3-asset rank flips (`2.46d` avg hold); `B4@14D` concentrated `88%` of return in 2023 and `25.9%` in one SOL Nov 2023 mark-gap trade; `B-PATH` engine `123934f` carries `P0-BPATH-01` (off-boundary funding mark look-ahead) and must be repaired before any Sleeve B reuse.

**V2.1 Architecture:** Replace sequential V2.0 gating with **two independent research lanes + one early execution & shadow telemetry lab** (reflecting Owner's acceptance of small-account loss to gather real execution telemetry early):
- **Lane A (`4H-72H`):** Profit-capture diagnostics (`A1`) + tightly gated Hybrid ML (`A2`: fast-kill `ML-1` screen, core `ML-2` post-entry incremental value `Delta V_t`, live-fed `ML-3` execution) + shared-margin portfolio risk (`A3`) + execution cost telemetry (`A4`).
- **Lane B (`3D-14D`):** Repair B-engine causality first, then redesign orthogonal medium-horizon mechanisms (`B1` trend continuation, `B2` market stress/downtrend; `B3` funding/basis & `B4` universe expansion deferred to P2).
- **Execution & Shadow Lab (`V21-EXEC-LAB`):** Offline design and safety validation for a frozen Sleeve A benchmark running side-by-side in a small live account and identical-signal Shadow simulation. Live activation remains strictly Owner-gated (`TRADE_MODE=DISABLED`).

## 2. Frozen Wave 1 Reference Baseline & Target Envelope

- **Frozen Sleeve A rule reference (`25e8a76`):** `ETH M1_COMP_BO_Q40:X3@24H`, `BTC M1_COMP_BO_Q40:X3_PROT@72H`, `SOL M1_COMP_BO_Q40:X3@24H` (`SOL X3_PROT@72H` tracked as conditional substitution only under throttled/moderate tiers). Hard stop remains `1.5 x ATR_4H(14)`.
- **Verified `PORT_AGG_75 ADVERSE` baseline vs V2.1 research targets (non-binding goals; adjudicated on net economic quality & multi-year stability):**

| Metric | Verified `PORT_AGG_75` Adv Baseline | V2.1 Research Target |
|---|---:|---:|
| Mean Gross R / trade | `+0.158 R` | `>= +0.20 R` |
| Mean Friction R / trade | `0.0825 R` | `<= 0.060 R` |
| Mean Net R / trade | `+0.0731 R` (`25.08%` win, `3.73x` payoff) | `>= +0.12 R` (`28-32%` win, `>= 3.7x` payoff) |
| L3 Break-Even Cost | `13.92 bp/side` (`L2: 18.30 bp/side`) | `>= 18.0 bp/side` |
| Adverse MaxDD | `44.79%` (`MOD_175: 33.50%`) | `< 30.0%` |

## 3. Lane A (`4H-72H`) — Core Profitability, Hybrid ML & Portfolio Risk

1. **`A1 · Path Economics Diagnostic (`V21-A-PATH-DIAG`):**
   - Measure MFE, MAE, giveback ratio, post-exit continuation, and early divergence (`4H/8H/12H`) between tail winners and `X3_INVAL_4H` losers across all `889` DEV entries.
   - **Mandatory counterfactual output for `ML-2`:** Record both the frozen `X3` path and an uncensored `24H/72H` hard-stop-only baseline path so `ML-2` labels at `4H/8H/12H` are uncensored for early-exited trades. Strictly diagnostic; zero future metrics enter any decision feature.
2. **`A2 · Hybrid ML (Strict Scope, Zero Model Races):**
   - Models capped to **L2 Logistic** + **one strongly regularized shallow tree challenger** with minimal interpretable features; no deep learning, no feature dumps, origin-grouped temporal CV, and trade-grouped sample accounting (multiple clocks within one trade count as one cluster).
   - **`ML-1` Entry Quality (`V21-A-ML-ENTRY`, fast-kill pre-screen):** Test strictly against the **`Batch-Weight` rule baseline** (not only flat rules, since `batch_size` alone delivers `t=+2.84` while all 16 `F1-F3` features have `|IC|<=0.045`). Must beat `Batch-Weight` on OOS Brier/Log-loss (`> 1` block SE), lift realized Adv Net R across `>= 3/4` years, and preserve top-decile right-tail winners (`<= 10%` top-decile deletion). Fail -> **kill `ML-1` immediately**; do not iterate label grids.
   - **`ML-2` Post-Entry Position Management (`V21-A-ML-HOLD`, primary ML priority):** Conditional on `A1` counterfactual path dataset and Astra mathematical spec. Predict incremental continuation value `Delta V_t = E[R_continue - R_exit_now | X_t]` at `4H/8H/12H` using post-entry realized path state (breakout acceptance, realized MFE/MAE, volume continuation, spot-perp response, cross-asset sync persistence). Must outperform frozen `X3` at matched risk in exact Decimal order replay without repeating `X4` failure modes.
   - **`ML-3` Execution Model (coupled to `V21-EXEC-LAB`):** Offline micro-simulator first (strict fill-through penetration + adverse-selection timeout penalty on the `85.5%` non-emergency exits), calibrated once real small-account + Shadow telemetry exists.
3. **`A3 · Shared-Margin Portfolio Risk (`V21-A-PORT`):**
   - First fix `P1-PORT-01` (`combined_ab_gross_cap = 10.0%` in `s2_v20_port_risk.py`).
   - Run exact 5m Decimal shared-margin order replay comparing: (a) `PORT_AGG_75` & `PORT_MOD_175` equal-risk controls; (b) `Batch-Weight` (`0.5x` isolated `batch=1`, `1.0x` synchronized `batch>=2`) on `MOD_175` and `AGG_75`; (c) equity-curve `DD-Throttle` (`0.5x` risk when realized/4H-close `DD >= 15%` or `20%`, flat threshold stability check); (d) `MOD_175 x Batch x DD-Throttle` and conditional `SOL_SUB`.
   - **Hard kill gates:** `Batch-Weight` must improve `>= 3/4` periods (explicitly audit `2026_stub` `batch=3` weakness) and lift Adv `R/DD >= +15%`; `DD-Throttle` must cut Adv MaxDD `>= 15%` and `2026_stub` DD `>= 25%` across both `15%/20%` while retaining `>= 85%` of 2023-2025 gain.
4. **`A4 · Execution Telemetry & Micro-Cost Audit:**
   - Standardize per-order telemetry schema (fees, slippage, submit/cancel latency, unfilled adverse selection, partial fills, funding, post-fill drift) across offline replay, Shadow, and future small live lab.

## 4. Lane B (`3D-14D`) — Engine Repair & Redesigned Orthogonal Cashflows

1. **Mandatory Prerequisite (`V21-B-ENGINE-FIX`):** Repair `P0-BPATH-01` in `s2_v20_bpath_engine.py` (off-boundary funding must use strictly completed `m_close[k - 1]`, never unclosed bar `k` close, across float, Decimal, and pair-stop paths), fix A/B stop pricing consistency (`lifecycle.py` parity), and require dual-cost (`BASE` & `ADVERSE`) peer gates before any Sleeve B evaluation. Verify via independent opposite-family QA.
2. **Redesigned Candidate Priorities (strict `3D-14D` cap, `Purge >= 14D + 2h10m`, `0-2` fixed parameters):**
   - **P0 · `B1` Medium-Horizon Trend Continuation:** Lifecycle-based continuation (first pullback after 1D trend establishment, post-contraction trend resumption, structural break exit) plus a clean **14-day staggered daily-tranche** de-phased control on `7D_MOM@14D` to isolate calendar phase luck.
   - **P0 · `B2` Market Stress & Downtrend Cashflow:** Multi-asset synchronous trend deterioration, failed bounce, persistent deleveraging/vol expansion. Must include unconditional short, simple 14D trend, and `CASH` peers to eliminate 2026 hindsight bias.
   - **P2 (Deferred) · `B3` Funding/Basis & `B4` Cross-Sectional Universe Expansion:** Deferred until `B1/B2` close on verified 3-asset data (spot+perp VIP0 round-trip fees `12-30 bp` and unmargined spot capital lockup severely constrain `$10k` retail basis arb; new altcoin expansion requires clean `DATA-03/04` qualification and survivorship audit).
3. **Sleeve B Hard Advance Gate (unchanged rigor):** Beats `CASH` & simple peers (`BASE` & `ADVERSE`, positive `LBWO`/`LB14DO`), `> 1.0` SE on both `14D` & `28D` blocks vs `CASH` and circular-shift null, low/negative downside conditional correlation during Sleeve A drawdowns, and net Adv `R/DD >= +10%` lift + non-degraded MaxDD inside real 5m shared-margin `<= 10.0%` A+B replay.

## 5. Independent Execution & Shadow Lab (`V21-EXEC-LAB`)

- **Core design:** Run one frozen Sleeve A baseline signal simultaneously into a **small live account** and a **parallel Shadow simulator** to measure real fees, Maker fill rate, adverse selection, latency, and stop reliability (`~20-27` trades/month -> fast execution calibration, NOT short-horizon alpha proof).
- **Minimum Undistorted Account Floor (verified from Binance USD-M filters on 2025-2026 prices):** `BTCUSDT` (`lot = 0.001 BTC ~= $95`, `MIN_NOTIONAL = 100 USDT`) forces a minimum legal order of `0.002 BTC (~$190)` whenever BTC `< $100k` (`~$5.20` risk at p90 `2.73%` stop). Therefore minimum viable live lab equity is **`>= 500 USDT`** for unhalved `MOD_175`, and **`>= 800-1,000 USDT`** if `Batch-Weight` (`0.875%` isolated risk) is active, to prevent `> 25%` BTC lot-quantization distortion.
- **Hard Boundary Enforcement:** `V21-EXEC-LAB` Wave 1 delivers **offline architecture, safety state machine, and telemetry schema ONLY**. Live order engineering stays decoupled from research strategies; `TRADE_MODE` remains `DISABLED`, zero credentials are wired, and forward live telemetry remains strictly segregated from Sealed Holdout (`>= 2026-05-01 UTC`).

## 6. Two-Wave Parallel Execution Cadence & Governance

Serialize heavy DEV runs on the 8 GB WSL host under the shared exclusive `flock` lock (`max_workers = min(6, max(1, (MemAvailable_MiB - 1536) // 700))`, single-thread BLAS/OMP); parallelize lightweight design and offline coding across disjoint worktrees.

| Wave | Package | Owner / Worker | Dependency | Hard Output / Kill Gate |
|---|---|---|---|---|
| **Design** | `DESIGN-R22-V21-ASTRA` | `Astra Local` | None | Formal specs for `ML-2 (Delta V_t)`, redesigned `B1/B2` + engine fix checklist, and offline `V21-EXEC-LAB` safety/telemetry architecture |
| **Wave 1** | `V21-A-PATH-DIAG` | `AGY Neon` | Base `25e8a76` | MFE/MAE/giveback/counterfactual 24H-72H path dataset for `A1` & `ML-2` |
| **Wave 1** | `V21-A-PORT` | `AGY Neon` | `0bc03dc` + `P1-PORT-01` fix | Exact 5m Decimal replay of `MOD_175/AGG_75 x Batch-Weight x DD-Throttle` + `SOL_SUB` |
| **Wave 1** | `V21-B-ENGINE-FIX` | `AGY Neon` -> `Astra` QA | `123934f` + Astra spec | Fix `P0-BPATH-01` funding look-ahead & stop parity; independent opposite-family sign-off |
| **Wave 1** | `V21-A-ML-ENTRY` | `AGY Neon` | `25e8a76` + `F1-F3` cache | Fast-kill single-pass L2 Logistic screen strictly vs `Batch-Weight`; kill immediately on fail |
| **Wave 2** | `V21-A-ML-HOLD` | `AGY Neon` -> `Astra` QA | `V21-A-PATH-DIAG` + Astra spec | `Delta V_t` post-entry model vs frozen `X3` in exact Decimal replay |
| **Wave 2** | `V21-B-REDESIGN` | `AGY Neon` -> `Astra` QA | `V21-B-ENGINE-FIX` + Astra spec | Redesigned `B1` (incl. 14-tranche control) & `B2` stress/downtrend screen |
| **Wave 2** | `V21-A-EXEC-MICRO` & `STRESS-S3` | `AGY Neon` + `Astra` QA | `V21-A-PORT` / converged A | Conservative Maker-exit micro-sim (with adverse selection) + 16-path Stress & Parity before Owner-gated Shadow/Small-Live launch |

- **Immutable accounting & Holdout:** Preserve `M_global=34`, `M_2.0=1`, R2.1 ledger (`seq 2-313`), closed identities (`F5_B_96H`, `H33/H34`, `R21 F1`, `P1` filter, legacy `B1-B4`), and Registry `v0.3.12`; track all V2.1 evaluated families explicitly in a new `M_v21` counter. Reserve the one-shot Sealed Holdout (`>= 2026-05-01 UTC`) reveal strictly for the final converged system upon explicit Owner authorization.
- **Explicitly eliminated (never resurrected without new raw counter-evidence):** Full-clock Native ML direct return regression, 4H `X4` continuation, 15m entry micro-tuning, V1.6 3-architecture model race, `28D/60D` slow trends, standalone `48H` grid, ATR-multiplier sweeps, ETH `M2_FADE_REJ`, SOL bare `X3@72H`, round-1 `robust GK`, mandatory OI, `P1` 7D slow-regime filter, and unablated feature dumps.
