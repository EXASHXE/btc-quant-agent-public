> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

> Provenance note: Derived archival edition. The sealed pre-reveal verbatim file (`SHA-256 3a26cf43f74f370695bce279b4554998d579b935d507766f04373d8be4197bd0`) is preserved immutable in Git history at `a3e07c5` (one-shot S3 completed with verdict `DEFER`).

# PREREG-R22-S3-HOLDOUT-V1.0 — One-Shot Sealed Holdout Preregistration Protocol

**Status:** `OWNER_RATIFIED_PROTOCOL_FROZEN` · **Execution Grant:** `NOT_YET_AUTHORIZED` (requires separate explicit Owner command to unlock Holdout read)
**Ratified:** `2026-12-20 (UTC+08)` · **Governing Charter:** [STRATEGY_RESEARCH_2_2_BLUEPRINT](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) (V1.2, §5) & [RESEARCH_REGISTRY](../../../RESEARCH_REGISTRY.md) (`v0.3.12`)
**Pre-Reveal Attestation:** Zero files, partitions, bars, timestamps, or statistics at or after `2026-05-01T00:00:00Z` (`1777593600000`) were inspected in authoring or ratifying this protocol.

---

## 1. Immutable Artifact, Code & Accounting Pins

All pins below MUST verify byte-for-byte before any Holdout read begins. Any mismatch forces immediate `ABORT_INTEGRITY_FAIL` without revealing Holdout outcomes.

| Artifact / Pin | Exact Value / SHA-256 | Role |
|---|---|---|
| **Gate J2 Candidate Spec** | `evidence/QA-R22-FINAL-ASTRA-20261220/candidate_spec_j2.json` · `eb53757c330381f4001a8e2b3ce818fa8335e05dbfa4b4a20a4bf5021a98378b` | Canonical strategy, filter, cost, and risk definition |
| **Post-DEV Threshold Artifact** | `evidence/PKG-INFRA20-P2-STAGE-A-20261220/post_dev_threshold_artifact.json` · `46c8cb892da10c6cfdb4381b6692b402a6609ea54f73db6e8ff72634dc654400` | Frozen `PILOT1_J2_2026_01_01` carry-forward thresholds (`refit=false`) |
| **Research Reference Head** | `091f7e60483a9a88f4b6942d1e77313bae1a9fe2` (`qa/r22-final-astra-20261220`) | Audited R22 unified 5m research engine (`s2_v22_a2_engine.py`) |
| **Runtime Parity Head** | `09620931085de97ea86badc9e77e03bb3e4dbe89` (`J3-A`) / `d46def8b3b4aae5a80b835fefc55d1542c28636b` (`J3-B`) | Pure-stdlib `StrategyPluginV2` (`quant_core/pilot1.py`) + `execution_kernel` (`0dab1f0`) |
| **Frozen Core Files (5/5)** | Byte-identical to `main @ 5488078ddfaaa797b5ff3a09b183bf1481be5041` | `model.py`, `engine_v1.py`, `strategy_v1.py`, `risk_v1.py`, `clock.py` |
| **Research Registry Baseline** | `v0.3.12` (`018c46a34cc960dc53d53e96768d11ede39e5d973fd25175cbdaee240d170334`) | `OPPORTUNITY_ONLY`, `0` qualified Direction engines |
| **Immutable Trial Ledger** | `M_global=34` · `M_2.0=1` · R2.1 `seq 2-313` · `M_v21=16/18` (`4+6+2+4`) | Search family fixed prior to reveal; `K_S3 = 2` arms below |

---

## 2. Frozen Test Family (`K_S3 = 2`) & Zero-Refit Rule

Exactly **two** fixed strategy arms are evaluated; no mechanical selector, alternative risk tiers (`O`/`AGG`), or retired mechanisms (`ALPHA-02`, `Non-AI Exit`, `ML-1/2`, `DD-Throttle`, `Maker-exit`) may be evaluated on Holdout.

1. **Primary Candidate (`Arm 1` — `P`):** `PORT_MOD_175+BATCH+SOL_SUB`
   - **Universe & Cadence:** `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; entry clock `4h` UTC (`shift_ms=0`), active management clock `5m`.
   - **Signal (`M1_COMP_BO_Q40`):** Prior 12-bar completed 4h Donchian breakout gated by frozen `2026-01-01` carry-forward `q60_threshold` (`BTCUSDT=0.48019936927337403`, `ETHUSDT=0.48449982041614875`, `SOLUSDT=0.4985436207192796`).
   - **Stops & Exits:** `1.5 * Wilder_ATR(14)_4h` adverse-tick stop; `ETHUSDT: X3@24H`, `BTCUSDT: X3_PROT@72H`, `SOLUSDT: X3_PROT@72H`.
   - **Risk & Execution:** `MOD_175` (`1.75%` raw same-side `batch >= 2` / `0.875%` isolated `batch = 1`), Sleeve A cap `5.25%`, combined cap `8.75%`, max gross leverage `5.0x`; `TAKER` execution; daily-loss policy `D0` (`disabled`).
2. **Secondary Challenger (`Arm 2` — `ALPHA_01_ANY_HI_PLUS_04`):** Fixed Joint Only
   - Inherits `P` verbatim plus ONLY:
     - **`ALPHA-01` (`CLK_R_ANY_HI_UNI125`):** For finite same-side pre-admission batch groups `>= 2`, if any member has candle `R >= 0.7866785967796182` (frozen `2026-01-01` `q89`), multiply each member's target risk by `1.25` (`0.0175 -> 0.021875`, capped at `0.025`). Missing/non-finite `R` falls back to `P`.
     - **`ALPHA-04` (`E_EXACT_T_PLUS_5M`):** If `counter_wick > abs(close - open)`, defer `300,000 ms` freezing stop/channel/origin/batch/target; reject on wait-bar stop touch or close back inside frozen channel; otherwise confirm and re-size from completed wait close.
3. **Zero-Refit Rule:** `regime = FROZEN_2026_01_01_CARRY_FORWARD`, `refit = false`. Zero threshold updates, zero parameter recalibration, and zero online learning inside Holdout.

---

## 3. Evaluation Window, Segregation, Cost & Ambiguity Contract

- **Holdout Start (`T_start_S3`):** `2026-05-01T00:00:00Z` (`1777593600000` ms). First eligible decision clock is the first aligned 4H close at or after `1777593600000`.
- **Holdout End (`T_end_S3`):** **`2026-12-19T23:59:59Z`** (`1797724799000` ms; inclusive of the final completed 5m/4H bar closing at `2026-12-20T00:00:00Z` / `1797724800000` ms; `233` UTC calendar days, strictly prior to `PILOT-1 Stage A` live public-feed burn-in). Live forward Shadow/Paper telemetry (`>= 2026-12-20 UTC`) stays strictly segregated and MUST NOT be pooled with S3 Holdout.
- **Causal Warm-Up & Flat Boundary:** Pre-`2026-05-01` completed bars (`>= 250` 4H bars / `90` 1H bars) may be read solely for indicator warm-up (`Wilder ATR`, `BB_width_rank`, `RV_ratio`). Both arms start **100% flat in cash** at `1777593600000`. Open positions at `T_end_S3` are marked-to-market at the final completed 5m close at `1797724800000` (zero lookahead past `T_end_S3`; unrealized PnL disclosed separately from closed-trade PnL).
- **Primary Adjudication Cost Profile:** **`ADVERSE_PROXY` Taker (`10 bp/side`: `5.0 bp` fee + `2.5 bp` half-spread + `2.5 bp` slippage, `500 bp` forced gap)** at `10,000 USDT` reference NAV.
- **Mandatory Secondary Diagnostics (Non-Rescuing):**
  1. `BASE_PROXY` (`6.5 bp/side`) and `15 bp/side` cost sensitivity.
  2. Small-capital compounding replay at **`500 USDT` starting NAV** (`ADVERSE_PROXY`, `BTCUSDT min_notional = 100 USDT`).
  3. **Collision / Ambiguity `2x2` Grid:** Primary ordering `PROTECTIVE_FIRST + LOW_THEN_HIGH`; sensitivity grid `{PROTECTIVE_FIRST, FUNDING_FIRST} x {LOW_THEN_HIGH, HIGH_THEN_LOW}`.
  4. **Venue Filter Check:** Primary replay uses pinned terminal filters from `candidate_spec_j2.json` (`BTC 0.10/0.001/100`, `ETH 0.01/0.001/20`, `SOL 0.01/0.01/5`), plus an audit note on whether live Binance USD-M tick/lot/min-notional filters changed during `[2026-05-01, 2026-12-19]`.
  5. **Research <-> Runtime Dual-Engine Verification:** Execute Holdout on the `J3-A/J3-B` `StrategyPluginV2` + `execution_kernel` engine AND cross-check against `091f7e6` (`s2_v22_a2_engine.py` with identical pinned `2026-01-01` carry-forward thresholds), requiring `Delta NAV = 0` (`Decimal`).

---

## 4. Hierarchical Adjudication & `PILOT-1 Stage B` Admission Criteria

Evaluation proceeds **strictly in order** (`Step A -> Step B -> Step C`). No post-hoc switching, threshold relaxation, or pooling is permitted after reveal.

### Step A · Mandatory Integrity & Feasibility Gates (Apply to Both Arms)

| Gate ID | Criterion |
|---|---|
| **`G-INT-1`** | `0` causal/admission breaches, `0` unresolved positions, `0` uncovered protective residuals, exact `Decimal` cash/inventory/fee/funding conservation (`Delta = 0`), `0` insolvencies (`min_equity > 0`), and `0`-diff parity between `StrategyPluginV2` runtime engine and `091f7e6` research oracle. |
| **`G-INT-2`** | Holdout data partition completeness verified (zero silent gaps or synthetic fallbacks). Minimum realized sample floor: **`N_filled >= 40`** trades for `P` across `[T_start_S3, T_end_S3]`. If `N_filled < 40`, verdict is automatically **`S3_INCONCLUSIVE_HOLD`** (blocks Stage B). |
| **`G-INT-3`** | `500 USDT` starting-capital replay (`ADVERSE_PROXY`, `BTC min_notional = 100 USDT`) completes with `0` insolvencies and `0` margin/filter deadlocks (and net return `> 0%` when Step B passes). |
| **`G-INT-4`** | **Collision Invariance:** Step B / Step C pass/fail outcomes do NOT flip across any cell of the `2x2` `{PROTECTIVE_FIRST, FUNDING_FIRST} x {LOW_THEN_HIGH, HIGH_THEN_LOW}` grid. Any flip forces **`S3_INCONCLUSIVE_HOLD`**. |

### Step B · Primary Candidate `P` vs `CASH` (`ADVERSE_PROXY`, `10 bp/side`, `D0`)

`P` qualifies for **`PILOT-1 Stage B` (Isolated Small-Capital Live Pilot)** if and only if **`G-INT-1..4` ALL PASS** AND **ALL FIVE** criteria below pass:

| Metric ID | Stage B Admission Threshold (`P` under `ADVERSE_PROXY`) | Rationale |
|---|---|---|
| **`M1 · Net Expectancy`** | Compounded Net Return **`> 0.0%`** AND mean net R per filled trade **`>= +0.03 R`** | Positive economic margin over `CASH` after full adverse friction |
| **`M2 · Friction Buffer`** | Implied breakeven cost **`BE >= 11.5 bp/side`** | `>= +1.5 bp/side` live execution/latency safety buffer above `10 bp/side` |
| **`M3 · Risk & Tail Control`** | Peak-to-trough **`MaxDD <= 30.0%`** AND worst UTC daily mark drop **`<= 12.0%`** | Owner-locked ceiling consistent with DEV `28.16%` / 2026 stub `26.99%` |
| **`M4 · Concentration Guard`** | Leave-Best-Single-Trade-Out (**`LBTO`**) net return **`> 0.0%`** AND no single asset (`BTC`/`ETH`/`SOL`) suffers a standalone NAV drag worse than **`-20.0%`** | Prevents a single lucky outlier trade from clearing Stage B |
| **`M5 · Statistical Floor`** | Paired `14d` MBB `t_stat` vs `CASH` **`>= +0.50`** (`2,000` draws, deterministic seed `20261220`) | Anti-falsification floor calibrated for a `233`-day Holdout window (`t >= +1.96` recorded as `HIGH_CONFIDENCE_PASS`) |

- **Hierarchical Rule (No Post-Hoc Switching):** If `P` fails Step B, **`ALPHA_01_ANY_HI_PLUS_04` CANNOT be independently promoted to Stage B** (its Holdout metrics are still logged intact in the sealed receipt).

### Step C · Secondary Challenger `ALPHA_01_ANY_HI_PLUS_04` vs `P` (Evaluated ONLY if `P` PASSES Step B)

`P` remains the default unless `ALPHA_01_ANY_HI_PLUS_04` clears **ALL** of:

| Metric ID | Confirmatory Promotion Bar (`ALPHA_01_ANY_HI_PLUS_04`) |
|---|---|
| **`C1 · Standalone Bar`** | Passes `G-INT-1..4` and `M1..M4` independently under `ADVERSE_PROXY`. |
| **`C2 · Risk-Adjusted Lift`** | Compounded `log_NAV(Joint) > log_NAV(P)` AND **`R/DD(Joint) > R/DD(P)`** AND **`MaxDD(Joint) <= MaxDD(P) + 2.0 pp`**. |
| **`C3 · Right-Tail Integrity`** | Matched-origin top-decile winner net-R retention vs `P` **`>= 95.0%`** (verifies `ALPHA-04` t+5m wait preserves Holdout winners). |
| **`C4 · Confirmatory Paired Significance`** | Paired `14d` and `28d` MBB on daily `log(NAV_Joint / NAV_P)` (`2,000` shared draws, seed `20261220`): Owner-locked one-sided **`p_14d <= 0.10` (`t_14d >= +1.28`) AND `p_28d <= 0.10` (`t_28d >= +1.28`)**. |

---

## 5. Regime-Aware Verdict Matrix (`REGIME_AWARE_DISPOSITION_V1`)

Because 2026 (`-15.37% / 26.99% DD` in the exposed DEV stub `2026-01-01..2026-04-27`) may represent an unfavorable regime for 4H volatility-compression breakouts rather than proof that the mechanism lacks long-term economic value, this protocol strictly separates **immediate real-capital admission (`Stage B`)** from **permanent mechanism falsification**:

| Outcome Code | Condition | Operational & Scientific Disposition |
|---|---|---|
| **`S3_PASS_PROMOTE_JOINT_AND_P`** | `P` passes Step A+B AND `ALPHA_01_ANY_HI_PLUS_04` passes Step C | Eligible for Registry update (`v0.3.12 -> v0.4.0`) and Owner choice of `ALPHA_01_ANY_HI_PLUS_04` (or `P` primary + `Joint` secondary) for `PILOT-1 Stage B` (`J4` micro-order canary). |
| **`S3_PASS_KEEP_P_SHADOW_JOINT`** | `P` passes Step A+B; `ALPHA_01_ANY_HI_PLUS_04` fails Step C | `P` alone eligible for Registry update and `PILOT-1 Stage B` (`J4` micro-order canary); `ALPHA_01_ANY_HI_PLUS_04` remains `SHADOW_ONLY` or retires. |
| **`S3_INCONCLUSIVE_HOLD`** | `G-INT-2` (`N < 40`) or `G-INT-4` (collision flip) triggered | `CASH` remains incumbent; Stage B blocked; window consumed for `P` family. |
| **`S3_DEFER_STAGE_B_REGIME_OBSERVATION`** | `G-INT-1..4` pass and no structural blowup (`MaxDD <= 35.0%`, `0` insolvencies/accounting defects), but `P` misses Step B `M1..M5` PnL/BE/t hurdles | **Immediate Stage B live capital BLOCKED** (`CASH` stays incumbent; zero live orders). Mechanism is **NOT** declared permanently dead: `P` and `ALPHA_01_ANY_HI_PLUS_04` are retained as **non-capital `L4 Shadow` / regime-sleeve baselines** for Stage 3 multi-regime conditioning and portfolio diversification. |
| **`S3_REJECT_STRUCTURAL_FAILURE`** | Integrity `G-INT-1`/`G-INT-3` fails, `MaxDD > 35.0%`, or catastrophic execution/tail breakdown occurs | Immediate Stage B blocked AND candidate family formally retired from live consideration. |

---

## 6. Scoped Exposure Policy (`SCOPED_EXPOSURE_V1`) & Governance Boundaries

1. **Family-Scoped Holdout Exposure:**
   - **For `P` (`M1_COMP_BO_Q40` family) and all its derivatives/variants:** Upon reveal, `[2026-05-01T00:00:00Z, 2026-12-19T23:59:59Z]` is permanently marked **`EXPOSED_CONSUMED`** in [RESEARCH_REGISTRY](../../../RESEARCH_REGISTRY.md) and [DECISION_LOG](../../../project/DECISION_LOG.md). Zero retries, zero parameter retuning, and zero post-hoc rescue on this window.
   - **For genuinely orthogonal future strategy families (Stage 3):** New mechanisms, expanded cross-sectional universes, or non-price/event-driven families developed without inspecting or fitting on `[2026-05-01, 2026-12-19]` data retain `[2026-05-01, 2026-12-19]` as provisionally **`UNEXPOSED_TO_ORTHOGONAL_FAMILIES`**.
   - **Anti-Adaptive-Leakage Discipline:** To keep that unexposed status valid, **do not perform post-reveal exploratory slicing of 2026 market/regime microstructure to engineer Stage 3 features**. Because human-in-the-loop awareness of 2026 macro conditions cannot be zeroed once revealed, future Stage 3 confirmation should prioritize a fresh post-design forward window (`>= 2026-12-20 UTC`) as primary blind confirmation, with `[2026-05-01, 2026-12-19]` serving as secondary pre-launch OOS when zero 2026 data inspection occurred.
2. **Precondition & Two-Family Verification:** Recommended precondition is completing `PILOT-1 Stage A` (`INFRA-2` Android `T1-T6` + `>= 7d` live public-feed burn-in). Execute via one bounded offline runner (`scripts/qa/run_offline.sh` / R5 `flock`, zero network) with mandatory **opposite-family independent reproduction** (`Astra Local` <-> `Neon`) and sealed `SHA256SUMS`.
3. **Strict Separation of Authorities:** An `S3_PASS_*` receipt grants **scientific confirmation only**. It does NOT modify `configs/research_registry.json`, enable `TRADE_MODE=LIVE_OWNER_CONFIRMED`, access Layer 2/3 credentials, or deploy live services — each remains behind explicit Owner authorization and `PILOT-1 Stage B` (`Gate J4` micro-order canary).
