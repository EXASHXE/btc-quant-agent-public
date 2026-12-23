# Step 4.2 Post-R1 Strategy Research Plan

**Status:** Approved Research Plan (Astra Adjudication, 2026-12-23) · **Lane:** Offline Strategy Research (`DEV < 2026-05-01 UTC`)

**Boundaries:** `TRADE_MODE=DISABLED` · Sealed Holdout (`>= 2026-05-01 UTC`) LOCKED · `CASH` incumbent · No Registry promotion or `git push` without explicit Owner approval.

---

## 1. Guiding Policy & Dual Risk Control

- **Core posture:** Broad exploration, deep verification, light governance, economic value first.
- **Dual risk control:**
  1. Avoid premature local optimization around PACK-2 candidates (`SYS-A1`, `SYS-A2`, `SYS-B1`).
  2. Avoid overestimating statistical confidence on consumed DEV (`[2021-12-01, 2026-04-01)` UTC; April 2026 mixed-wall partition remains pre-open denied).
- **Success bar:** Even **one reliable single-asset, single-side system** that survives exact after-cost execution, small-account fidelity, and independent QA counts as Step 4.2 success.

---

## 2. Single-Asset & Short-Horizon Elevation (P0)

### 2.1 Four Modeling Structures
Research explicitly supports all four cross-asset structures without forcing uniform multi-asset pooling:
1. **Shared mechanism / shared parameters** across assets.
2. **Shared mechanism / per-asset parameters** reflecting distinct microstructure or volatility regimes.
3. **Partial sharing / asset conditioning** (shared core signal modulated by asset- or market-level state).
4. **Fully independent single-asset, single-side systems** (e.g., ETH-only, SOL-short, BTC-long) permitted to condition on full-market causal context (cross-asset breadth, BTC anchor, relative flow/basis).

### 2.2 Short-Horizon Priority (`6h–3d`)
- Prioritize **`1–3d`** holding horizons where signal-to-cost ratio naturally clears exchange fees.
- Reserve dedicated exploration space for **`6–24h`** horizons, explicitly accounting for `~20 bp` round-trip taker cost (`10 bp/side`): favor large conditional moves, selective event/impulse triggers, and high `CASH` abstention rather than continuous high-turnover trading.

---

## 3. Adaptive Budget & Researcher Overfitting Discipline

- **No hard caps** on trial count, parameter dimensions, or global search breadth.
- **Wave pre-registration & adaptive allocation:** Pre-register each wave's hypothesis, economic comparator, scope, and initial budget. The Research Leader allocates each subsequent compute unit strictly by expected decision-changing value.
- **Honest search accounting:**
  - Count manual filtering, coin/side picks, and post-diagnostic revisions inside search degrees of freedom (DOF).
  - Cluster correlated variants to report effective independent trial count (`M_eff` sensitivity).
  - Validate parameter-generation and selection procedures via **Nested Walk-Forward** — explicitly noting that Nested WF enforces strict causality, **not** fresh out-of-sample independence on consumed DEV.
  - Use Deflated Sharpe Ratio (DSR), block bootstrap, and plateau stability strictly as **risk diagnostics**, never as mechanical vetoes.

---

## 4. Four-Tier Dynamic Mechanism Hierarchy (Cross-Cutting P0)

| Tier | Mechanism Class | Examples |
|---|---|---|
| **Tier 1** | Static robust structure | Broad parameter plateaus, absolute thresholds, volatility normalization |
| **Tier 2** | Light causal conditioning | Rolling quantiles with absolute floors, parameter ensembles, exogenous regime conditioning |
| **Tier 3** | Adaptive refitting & allocation | Rolling refits, dynamic factor weights, regime-driven strategy switching |
| **Tier 4** | Learned & nonlinear policies | Online learning, nonlinear decision models |

- **Cross-tier exploration is explicitly allowed without sequential gating** (higher tiers do not require exhausting lower tiers first).
- **Economic discipline:** Every dynamic mechanism must state the specific economic problem it solves and account for detection lag, false switches, extra turnover, and estimation error. Prefer the simpler system on equivalent after-cost economics.
- **Four decoupled timescales:** Separate (1) feature windows (`1H–30D`), (2) decision cadence (`5m–4H`), (3) holding horizons (`6H–21D`), and (4) parameter update cadence (`1D–1M`).

---

## 5. Research Tracks (`R0–R8`) & Adaptive Initial Allocation

| Track | Priority | Scope & Rules |
|---|---|---|
| **`R0`** | **P0** | PACK-2 R1 remediation and independent opposite-family QA. |
| **`R1`** | **P0** | Single-asset / single-side discovery across BTC, ETH, and SOL (all 4 modeling structures). |
| **`R2`** | **P0** | Short-horizon discovery (`1–3d` primary; dedicated `6–24h` selective high-move slot). |
| **`R3`** | **P1** | Medium-horizon discovery (`3–21d`). |
| **`R4`** | **P1** | New alpha families and disciplined mechanism revival (preserve closed identities and negative evidence; no rename-only retries). |
| **`R5`** | **Cross-Cutting P0** | Complete 7-link system design and Tiers 1–4 dynamic mechanisms; every component must prove after-cost value via addition/ablation. |
| **`R6`** | **Conditional P0** | Small-account (`$500` / `$1,000`) and unified-account portfolio construction; verify simple unified netting first, retain a single-system path if only one survives, and do not presuppose `A1 + B1`. |
| **`R7`** | **Cross-Cutting P0** | Lightweight permanent research registry and compute efficiency (flat JSONL + concise seed matrix; no standalone engineering platform). |
| **`R8`** | **Parallel P0** *(Owner-gated)* | Zero-capital forward Shadow upon explicit Owner authorization; judge sufficiency by independent trades, regime coverage, and statistical uncertainty — no fixed day target. |

- **Initial compute allocation:** `40%` `R1 + R2` · `20%` `R3 + R4` · `15%` `R5` · `15%` `R6` · `10%` `R7`. The Leader reallocates freely as evidence arrives.

---

## 6. L1 / L2 / L3 Funnel & L2 Shift-Left

- Retain clean separation between predictive evidence (`L1`), paired decision lift (`L2`), and continuous account replay (`L3`), while allowing direct whole-system testing when warranted.
- **L2 Shift-Left:** Surface lightweight small-account executability diagnostics—lot-size granularity, minimum-notional constraints, active leg count, skip rate, step distortion, and cost headroom (`10` / `15 bp/side`)—directly inside `L2` as **decision diagnostics** before expensive `L3` replays, never as mechanical numeric vetoes.

---

## 7. Execution Sequence

1. **`R0`:** Complete PACK-2 R1 remediation, local commit, and independent opposite-family QA.
2. **Parallel Launch:** Once `R1` commits and frees the host R5 `flock`, launch **`R1 + R2` Wave 1 discovery** in parallel with **`R6` candidate verification** (after `R1` QA completes).
3. **Evidence-Driven Deepening:** Reallocate compute across `R1–R7` based on verified after-cost decision lift, ablation proof, and small-account diagnostics.
4. **Owner-Authorized `R8` Shadow:** Run zero-capital forward Shadow on surviving systems (if any) once authorized by the Owner.
5. **Convergence:** Select **0–3** systems for final Owner decision; `CASH` remains incumbent throughout.
