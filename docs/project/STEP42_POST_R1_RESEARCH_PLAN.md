# QUANT — Active Strategy Research Charter & Execution Plan

**Status:** Canonical Active Research Charter & Plan (reconciled 2026-12-23 UTC+08) · **Platform:** `quant_research.studio` (`13f170f`, `ACCEPT_WITH_ADVISORIES`, `workers=1` default per QA P2-2)
**Boundaries:** `DEV < 2026-05-01 UTC` (`[2021-12-01, 2026-04-01)` UTC active; April 2026 mixed-wall pre-open denied) · Sealed Holdout (`>= 2026-05-01 UTC`) LOCKED · `TRADE_MODE=DISABLED` · `CASH` incumbent · No Registry promotion or `git push` without explicit Owner approval.

---

## 1. Scientific Invariants & Research Posture

Timeless scientific rules preserved from prior research cycles (archived R2.2 charter in `docs/archive/legacy/project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md`):

- **Causal pre-action state:** Every feature, rank, threshold, and sizing input must be strictly measurable prior to decision time (`available_ms <= decision_ms`); forming bars and post-fill outcomes are strictly forbidden.
- **No hindsight training:** Never select parameters, assets, or regimes using future realized paths or unlogged manual filtering; preserve all negative results, closed identities, and immutable trial ledgers (`M_global=34`, `M_2.0=1`, `R2.1 seq 2-313`, `M_v21=16/18`, `ABC=137`).
- **Exact-5m adverse execution fidelity:** All authoritative economic verdicts run on `quant_research.studio` over accepted PACK-1 R2 exact-5m physics (`3e7e528`) with conservative mark-price, funding, liquidation, fee (`10` / `15 bp/side` taker), and lot/min-notional rounding rules.
- **Strict `L1 / L2 / L3` separation:** Separate predictive evidence (`L1`), paired decision lift (`L2`), and continuous compounded account value (`L3`), while surfacing lightweight `L2` small-account executability diagnostics (lot granularity, min-notional, skip rate, step distortion, cost headroom) before expensive `L3` runs.
- **One-shot confirmation discipline:** Consumed DEV (`[2021-12-01, 2026-04-01)` UTC) cannot serve as fresh out-of-sample proof. Any candidate proposed for live promotion requires independent opposite-family QA and fresh post-design forward confirmation or Owner-authorized one-shot Holdout.
- **Core posture:** Broad exploration, deep verification, light governance, economic value first. Even **one reliable single-asset, single-side system** surviving exact after-cost execution and independent QA counts as success.

---

## 2. Standard 3-Tier Capital Evaluation Convention

All `studio` L2/L3 evaluations use the Owner's 3-tier capital standard (`DEFAULT_CAPITALS = (500, 1000, 5000)`):

| Tier | Capital | Role in Decision Funnel |
|---|---:|---|
| **Primary Acceptance** | **`$5,000`** | Objective strategy acceptance and comparator ranking |
| **Intermediate Scaling** | **`$1,000`** | Mid-tier compounding and rounding sensitivity check |
| **Micro Live-Pilot** | **`$500`** | Shadow-replacement / survivability, skip-rate, and dust-handling diagnostic (`$500` micro-skip friction alone is **not** an alpha veto) |

---

## 3. Single-Asset & Short-Horizon Elevation (P0)

### 3.1 Four Modeling Structures
Support all four cross-asset structures without forcing uniform multi-asset pooling:
1. **Shared mechanism / shared parameters** across assets.
2. **Shared mechanism / per-asset parameters** reflecting distinct microstructure or volatility regimes.
3. **Partial sharing / asset conditioning** (shared core signal modulated by asset- or market-level state).
4. **Fully independent single-asset, single-side systems** (e.g., ETH-only, SOL-short, BTC-long) permitted to condition on full-market causal context (breadth, BTC anchor, relative flow/basis).

### 3.2 Short-Horizon Priority (`6h–3d`)
- Prioritize **`1–3d`** holding horizons where signal-to-cost ratio naturally clears exchange fees.
- Reserve dedicated exploration space for **`6–24h`** horizons under `~20 bp` round-trip taker cost (`10 bp/side`): favor large conditional moves, selective event/impulse triggers, and high `CASH` abstention.

---

## 4. Adaptive Budget & Four-Tier Dynamic Hierarchy

- **Adaptive search accounting:** No hard caps on trial count or parameter breadth; pre-register each wave's hypothesis, comparator, and initial budget; log manual filters and coin/side picks in search degrees of freedom; report correlated cluster `M_eff` and Nested Walk-Forward (causality check, not fresh OOS). Use DSR, block bootstrap, and plateau stability as risk diagnostics, never mechanical vetoes.
- **Four-tier dynamic mechanism hierarchy** (cross-tier exploration allowed without sequential gating; every dynamic component must prove after-cost value via ablation; prefer simpler structure on equal net economics):
  - **Tier 1 (Static robust):** Broad parameter plateaus, absolute thresholds, volatility normalization.
  - **Tier 2 (Light causal conditioning):** Rolling quantiles with absolute floors, parameter ensembles, exogenous regime filters.
  - **Tier 3 (Adaptive refitting & allocation):** Rolling refits, dynamic factor weights, regime-driven switching.
  - **Tier 4 (Learned & nonlinear policies):** Online learning, nonlinear decision models.
- **Four decoupled timescales:** Separate (1) feature windows (`1H–30D`), (2) decision cadence (`5m–4H`), (3) holding horizons (`6H–21D`), and (4) parameter update cadence (`1D–1M`).

---

## 5. Research Tracks (`R0–R8`) & Execution Sequence

| Track | Priority | Scope & Rules |
|---|---|---|
| **`R0`** | **P0** | Batch 1 Tier 1 exact-5m reproduction leaderboard on `studio` (`9` ABC-RESEARCH candidates + `6` PACK-2 baselines across `$5,000 / $1,000 / $500`, `workers=1`), followed by Wave 2 legacy cleanup. |
| **`R1`** | **P0** | Single-asset / single-side discovery across BTC, ETH, and SOL (all 4 modeling structures). |
| **`R2`** | **P0** | Short-horizon discovery (`1–3d` primary; dedicated `6–24h` selective high-move slot). |
| **`R3`** | **P1** | Medium-horizon discovery (`3–21d`). |
| **`R4`** | **P1** | New alpha families and disciplined mechanism revival (preserve closed identities; no rename-only retries). |
| **`R5`** | **Cross-Cutting P0** | Complete 7-link system design and Tiers 1–4 dynamic mechanisms with ablation proof. |
| **`R6`** | **Conditional P0** | Multi-tier (`$5,000 / $1,000 / $500`) and unified-account portfolio construction; retain single-system path if only one survives. |
| **`R7`** | **Cross-Cutting P0** | Permanent `studio` experiment registry + immutable cryptographic receipts (`workers=1` default). |
| **`R8`** | **Parallel P0** *(Owner-gated)* | Zero-capital `L4 Shadow` / `$500` micro live-pilot via `studio.export` -> `StrategyPluginV2` upon explicit Owner authorization; judge sufficiency by independent trades, regime coverage, and statistical uncertainty. |

**Execution Sequence:** (1) Complete `R0` Batch 1 leaderboard + independent QA for finalists; (2) execute Wave 2 legacy code/branch/evidence cleanup; (3) run `R1–R7` adaptive discovery (`40%` `R1+R2` · `20%` `R3+R4` · `15%` `R5` · `15%` `R6` · `10%` `R7`, reallocated freely by evidence); (4) export surviving candidates (`0–3`) to `StrategyPluginV2` for `J3` parity and Owner-gated `R8` Shadow / live pilot (`CASH` remains incumbent throughout).
