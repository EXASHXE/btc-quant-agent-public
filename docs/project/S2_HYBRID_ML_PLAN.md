# Research 2.2 · S2 Joint Policy & Full-Lifecycle Optimization V1.5

**2026-12-16 · Adjudicated execution roadmap.** The [V1.2 blueprint](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) remains the scientific charter. [ACTIVE_QUEUE](ACTIVE_QUEUE.md) owns live task status. [PROJECT_STATE](PROJECT_STATE.md) records Round-1 dual-Controller audits and the [V1.5 adjudication](PROJECT_STATE.md#s2-v15-adjudication-and-local-base-assembly-2026-12-16). This plan supersedes V1.4 sequencing following Codex Astra xHigh adjudication (`PKG-R22-V15-ADJUDICATION`, `PROCEED WITH REVISIONS`). `CASH` remains incumbent. Local base: `feat/r22-s2-v15-base` (`68cdbcc`, merging H6 `08a894b` and MECH-SCREENS `788bde7` over `904ca89`; H3-DIAG `90645c4` preserved as evidence-only).

## Core principle: diagnose exit-free, recombine, evaluate end-to-end

Round 1 established conditional failures of tested fixed-exit combinations, not blanket invalidation of entry or management hypotheses. Three Round-1 lessons drive V1.5:

1. **Entry edge != strategy edge:** Rigid 1.5x ATR stops and fixed 4H/12H/24H/48H time exits stopped out 43%–54% of 48H trades while flipping BTC M1/M3 from negative net at 4H to positive gross/net at 24H.
2. **Fix Round-1 model and calibration traps:** `P1-H6-01` (penalized Ridge intercept) injected upward bias, and raw `argmax` collapsed 88.7%–97.9% of non-flat intents onto 48H despite negative realized `24H -> 48H` increments.
3. **Retire tested `ETH_RECOVERY_V1` from active tuning:** Unstopped OOS gross drift on all 311 immediate ETH origins was `+0.009 ± 0.114 R` at 12H and `-0.028 ± 0.148 R` at 24H (48H `+0.292 ± 0.226 R` with `-0.170 R` median and `-0.423 R` 2026 stub). Preserve the observation; spend compute on stronger streams.

## Shared V1.5 execution and evaluation contract

- **Calendar & split discipline:** December 2021 warm-up, 2022 training seed, expanding yearly OOS tests `2023 / 2024 / 2025 / 2026-stub` strictly resolving before `2026-05-01T00:00:00Z`. Always compare policies on matched common calendars (never mix 2022-inclusive and 2023-start accounts). Keep ETHUSDT, BTCUSDT and SOLUSDT independent.
- **Standardized risk & execution:** `10,000 USDT` starting capital, `1%` pre-order NAV risk (`100 USDT` L2 reference budget), `1.5 x completed ATR_4H(14)` frozen hard stop from signal close, `3x` max leverage, MECH effective-dated filters, lot rounding and margin checks. Activate after `1s`; fill discretionary orders at the first subsequent tradable 5m open using a shared per-bar capacity budget of `10%` of **prior completed** bar volume (zero future volume). Cancel unmatched entries after their first eligible bar, respect `3s` cancellation latency, protect late fills, work residuals to flat, and normalize by original budget.
- **Costs & attribution:** `PROTECTIVE_FIRST` / `LOW_THEN_HIGH`, `BASE_PROXY` (`6.5 bp/side`) and paired identical-decision `ADVERSE_PROXY` (`10 bp/side`), plus actual funding settlements and applicable forced costs. Separate L1 calibration, L2 paired R per clock (including zeros for flats/nonfills), and L3 independent single-slot account economics. Resolve material SOL Nov 2023 mark-gap exposure before claims.
- **Controls:** `ACTIVITY_MATCHED` is **retrospective L2 only** — 19 intact full-day circular shifts (`4, 6, ..., 40 UTC days`) within asset/fold, rebuilding destination anchors and management, reporting range, rank and paired lift over the 19-shift mean with 7-day (and 14-day sensitivity) contiguous-block SEs. L3 peers are `CASH`, constant, 24H momentum held 12H, training-selected fixed horizon and applicable simple rules.
- **Shared `X0` cache handoff:** `V15-EXIT` publishes the canonical shared `X0` execution labels and feature joins to a shared private evidence cache directory (`PKG-R22-V15-SHARED-X0-20261216`) keyed by source, contract version, asset, clock and cost profile so `V15-H6R2` and downstream packages consume identical economics without drift.

## Order of work

| Priority | Package | Model & effort | Disjoint write set | Deliverable & kill/advance gate |
|---|---|---|---|---|
| P0 | `PKG-R22-V15-PATH` | AGY-A Gemini 4 Neon xHigh (requested at dispatch) | `s2_v15_path_*` | Exit-free path diagnostic across 1/2/4/8/12/24/48H for M1 (GV/Q40/unfiltered), M2 (fade/cont), M3 (disloc/price), and frozen BTC H5 signs. Separate early decay vs stop damage; run one equal-risk `2 ATR` `X0` sensitivity only if stop damage alone exceeds 1 SE. |
| P0 | `PKG-R22-V15-EXIT` | AGY-A Gemini 4 Neon xHigh | `s2_v15_exec_*`, `s2_v15_exit_*` | Shared V1.5 execution layer, canonical `X0` cache, 19-shift L2 null repricing, L3 runner, and `X0-X3` orthogonal contrasts on ETH/BTC/SOL M1, BTC M3 vs price fade, and frozen BTC H5 directions + 2026 M1 drawdown diagnosis. Default to `X0`. |
| P0 | `PKG-R22-V15-H6R2` | Codex gpt-6.3-astra High | `s2_v15_policy_*` | Reproduce `P1-H6-01` fix (unpenalized intercept), calibrated incremental 12H/24H utility, and shared-backbone two-population fusion (`core + H5-A + M1/M2/M3 + 3 explicit interactions`, Ridge vs single constrained depth-2 GBDT). Start parity on cached H6 labels; evaluate final economics on shared `X0`. |
| P0.5 | `PKG-R22-V15-RISK-REVALIDATION` | AGY-A Gemini 4 Hydrogen High | `s2_v15_risk_reval_*` | Rapidly revalidate P0 `PATH`, `EXIT`, and `H6R2` conclusions under **`2.5% NAV` risk / `5x` max leverage** over `7e4ca6d` against stored `1% / 3x` evidence (isolated cache, no `1%/3x` rerun). Verify sign, ranking, Return/DD, actual leverage, capacity clipping, 2026 stub, and `CONT` gate stability before adopting `2.5% / 5x` for `CONT` and `JOINT`. |
| P1 conditional | `PKG-R22-V15-CONT` | Codex gpt-6.3-astra xHigh | `s2_v15_cont_*` | **Primary all-clock track on `ETHUSDT` & `BTCUSDT`** (both cleared the all-clock > 1 SE positive-and-negative bucket gate under BASE & ADVERSE, plus M1-conditioned diagnostic comparison) **+ Conditional M1-only track on `SOLUSDT`** (`SOLUSDT` failed the all-clock gate `max t=+0.61`, so it is explicitly NOT run all-clock, but its `M1_PEER_UNCOND_BO` `4,691` mature rows cleared `t=+1.68/-3.31` BASE and `+1.82/-3.41` ADVERSE; fit SOL `X4` strictly on M1 breakout setups). Evaluate `X4` against `X0–X3` over `7e4ca6d` (adopting `2.5%/5x` if confirmed by `RISK-REVALIDATION`). |
| Closeout | `PKG-R22-V15-JOINT` | Codex gpt-6.3-astra xHigh | `s2_v15_joint_*` | **Asset-specific recombination (#1), 3-paradigm entry comparison (Rule-based vs Native ML vs Hybrid Meta-Policy), and end-to-end managed-outcome refit (#4):** Allow distinct optimal entry × exit per asset (`ETHUSDT`, `BTCUSDT`, `SOLUSDT`) across (a) Rule-based (`M1 GV/Q40/Uncond`, `M2_CONT_REJ`), (b) Native ML (`H6R2` full-clock backbone refit once on managed outcomes), and (c) Hybrid Meta-Policy (Rule discovers candidate setups, regularized ML meta-filter decides execution/exit on setup-conditioned managed outcomes), crossed with `X0` and winning adaptive exits (`X3`, plus surviving `X4`) on one uniform OOS cutoff; return simplest supported policy per asset or `CASH`. |

P0 packages (`PATH bcb5be1`, `EXIT 9c864ac`, `H6R2 43ad406`) are integrated at local base `feat/r22-v15-p0-integrated` (`7e4ca6d`). Serialize heavy DEV runs under the shared `flock` lock (`OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1`, single account worker).

## Technical specifications (Q1–Q5)

### Q1 · Exit-free path screen (`V15-PATH`)

Measure signed open-to-open drift `D`, favorable/adverse excursions `F`/`A`, time to extremes, first stop crossing and giveback `sum(F - D) / sum(F)` scaled by initial quantity / budget, continuing beyond stops/targets. Let `N(k)` be `D(k)` net of adverse friction plus funding, `S(H)` the stopped baseline at `H in {12, 24}`, and `Delta` the paired difference versus same-side shifted paths.

- **Exit-sensitive lead:** For some `k <= H`, `mean N(k) > 0`, `L[Delta D(k)] > 0` or `L[Delta (F - A)(k)] > 0`, and `L[N(k) - S(H)] > 0` (where `L`/`U` are mean minus/plus 1 weekly block SE). Separate early decay `N(k) - N(H)` from stop damage `N(H) - S(H)`.
- **Defer standalone work** only if `U[Delta D]`, `U[Delta (F - A)]` and `U[N]` are all `<= 0` across every horizon on complete paired support; keep uncertain signals as features/controls. Always run the named M1 and BTC contrasts.

### Q2 · Orthogonal exit prototypes (`X0–X4`) on `lifecycle.py`

Existing `lifecycle.py` supports `stop=None` partial reductions and cancellations while enforcing a single immutable hard stop (no stop amendment). Preserve the attached `1.5 x ATR` hard stop on actual residuals and implement all adaptive management via unique causal reduce-only `Intent(key, -s*qty, stop=None)` orders after completed bar observation (never crossing flat, cancelling pending slices before flattening, reconciling exact Decimal cash/fees/impact/funding and conserved capacity; keep `B-HOLD-01` closed).

- **`X0` (Baseline):** Hard stop + fixed `12H` or `24H` cap.
- **`X1` (ATR Trailing):** At completed 5m closes, trail best signed close since first fill by `1.5 x frozen entry ATR`; flatten on a completed close at/through the trail.
- **`X2` (Resistance Partial-TP + Runner):** Freeze high/low of the last 12 completed 4H bars including the signal bar (high for long, low for short; if at/behind fill VWAP, project one channel width outward once, rounded outward to tick). Skip partial if invalid, unable to cover adverse round-trip costs, or either leg fails lot/min checks. On first completed 5m close at/through the level, reduce `50%` of settled quantity (rounded down to lot); on first actual reduction arm a soft runner floor at entry VWAP and `X1` from that fill, exiting on a completed 5m close through the tighter threshold. Report trigger/skip/fill counts and realized runner VWAP slippage separately.
- **`X3` (Causal State Invalidation):** At `+4/+8/+12/+16/+20H`, exit when both cumulative `s*(C[t] - C[0]) <= 0` and latest 4H `s*(C[t] - C[t-4h]) <= 0`.
- **`X4` (Supervised Continuation):** Learned one-step `HOLD` vs `EXIT` policy (P1 conditional, below).

### Q3 · Calibrated incremental utility (`V15-H6R2`)

Fit shared direction-aware outputs with **unpenalized constants** (verify constant-target reproduction and translation invariance). Primary menu: `{FLAT, LONG_12H, SHORT_12H, LONG_24H, SHORT_24H}` (`4H`/`48H` kept diagnostic). Let `B` count future 4H slots blocked by pending/open exposure and set `rho = max(0, total_net_R / scheduled_clocks)` from the single-slot 12H momentum peer strictly inside each training fold (log per-fold `rho`, explicitly noting folds where `rho = 0`). Fit `Y = R_12 - rho*B_12` and `Z = (R_24 - R_12) - rho*(B_24 - B_12)` directly on paired paths. Calibrate on purged forward inner predictions (slope clipped to `[0, 1]`, intercept matched to calibration mean) and estimate calibration SE via identical 7-day block jackknife deletions:

- `score_12 = m(Y) - SE(Y)`
- `score_24 = m(Y) + m(Z) - SE(Y + Z)` (eligible **only** if `m(Z) - SE(Z) > 0`)
- `score_FLAT = 0`

Choose the highest feasible positive score (shorter on ties; `FLAT` on unresolved ties or unsupported estimates). Drop 24H extension if selected realized increments fail the slot charge or L3 trails fixed.

### Q4 · Supervised one-step continuation (`V15-CONT`, P1 conditional)

On hard-stop-only shadow paths to 24H, fork live exposure with no pending discretionary order at `+4/+8/+12/+16/+20H` into `Exit-now (E)` vs `Hold-1-step (H)` (both resolved to flat with latency, funding, gaps and costs; hold proceeds in cash to a common endpoint): `dV = (NAV_H - NAV_E) / original_budget - rho*(B_H - B_E)`. Early stops create no later rows; stops during the next step remain realized `H` labels. Fit one pooled Ridge per asset across ages using age, signed unrealized R, frozen-level distance, trailing return, volatility and released dislocation; continue only on positive Q3 lower score. Group all origin-linked rows and purge at least `max(50h10m, longest contractual resolution)` strictly before inner/outer splits and Holdout cutoff.

### Q5 · Shared-backbone two-population feature fusion (`V15-H6R2`)

Per asset, fit `core + H5-A` on the full 4H clock, add continuous `M1/M2/M3` blocks (deduplicating H5, preserving missingness, released inputs only), then add three explicit interactions with main effects retained: `prior_compression x signed_breakout_dist`, `signed_breakout_dist x dislocation_z`, and `high_vol_indicator x each signed mechanism score` (`high_vol` = above training-median trailing 24H vol). Score the same forecasts on (a) the full 4H clock and (b) the `GV union M3 (|composite_z| >= 1.5)` event-gated subpopulation replayed flat outside the union (do **not** fit intersection-only models; BTC/ETH/SOL contain only 29/21/28 `GV x M3` intersections). Compare Ridge against one deterministic histogram GBDT (`max_depth=2, max_iter=64, lr=0.05, min_samples_leaf=64`), keeping Ridge within 1 block SE and retaining added complexity only with adverse L2 and L3 gain over its parent.

## Layered Asset-Specific Hybrid-ML Evolution (`V15-JOINT` -> `V1.6` -> `Portfolio`)

**Owner-approved strategic direction (2026-12-17, reconciled across Sol WEB & Neon WEB):** Unify infrastructure, execution contracts (`10k/1%`, `lifecycle.py`, `BASE_PROXY` + `ADVERSE_PROXY`), and evaluation standards while allowing `BTCUSDT`, `ETHUSDT`, and `SOLUSDT` to converge to **distinct asset-specific optimal policies**. V1.5 P0 empirical heterogeneity (`ETH Q40:X3`, `BTC GV:X0@24H` vs `BTC Q40:X3`, `SOL Q40:X3`, `CONT` all-clock passing on ETH/BTC while SOL clears on M1-conditioned breakout setups) is staged across three bounded phases to prevent uncontrolled search sprawl:

1. **Immediate in `PKG-R22-V15-JOINT`:**
   - **Asset-specific policy selection (#1):** Allow each asset to independently select its winning entry paradigm, exit manager (`X0`, `X3`, or surviving `X4`), feature set, or `CASH` on one locked uniform OOS cutoff clock across all comparators.
   - **Three-paradigm entry comparison (Rule-based vs Native ML vs Hybrid Meta-Policy):** Explicitly evaluate three distinct entry architectures on identical managed-exit labels:
     1. *Rule-based:* `M1` (`GV`/`Q40`/unfiltered) and `M2_CONT_REJ` crossed with `X0`/`X3`/surviving `X4`.
     2. *Native ML:* Full-clock `H6R2` backbone refit once on cross-fitted managed-exit lifecycle outcomes.
     3. *Hybrid Meta-Policy:* Rule discovers candidate setups (`M1_PEER_UNCOND_BO` / `M2_CONT_REJ`, ~800–1,400 events/asset) and a regularized ML meta-filter trained strictly on those setup-conditioned managed outcomes decides `TAKE / SKIP` (or exit choice) — directly testing ML value-add on top of economically active rule setups.
   - **End-to-end full-lifecycle optimization (#4):** Optimize and select against complete managed-exit lifecycle net return and risk (`EXIT` L3 accounting) rather than isolated fixed-exit entry forecasts.
2. **Next in `V1.6` (post-`V15-JOINT`, conditional on surviving positive-expectancy candidates; hypothesis-driven, no blind fixed-parameter grid sweeps):**
   - **Three-architecture model comparison (#3):** Compare (i) asset-independent models, (ii) pooled cross-asset shared models, and (iii) shared-backbone + asset-specific heads (e.g., hierarchical shrinkage / multi-task Ridge) to resolve the trade-off between single-asset small-sample variance and cross-asset microstructure heterogeneity.
   - **Full-lifecycle adaptive parameter optimization (#2):** Cover all six decision parameters progressively as evidence justifies: (a) asset/regime-adaptive entry thresholds, (b) conditional/structural initial stop risk distance (distinct from rejected uniform `2.0x ATR` widening), (c) dynamic take-profit and partial scale-out beyond rigid 12-bar channel `X2`, (d) dynamic holding horizon, (e) finer `1H`/`15m` entry timing refinement where execution value warrants (per V1.2 blueprint), and (f) `D3` dynamic risk allocation / position sizing.
3. **Independent `Portfolio Optimization` stage (post-`V1.6`):**
   - **Cross-asset capital & correlation layer (#5):** Once `>= 1–2` single-asset policies clear the economic promotion bar, build a shared-margin portfolio layer covering cross-asset opportunity ranking, dynamic capital allocation, and concurrent correlation drawdown controls (directly addressing synchronized multi-asset drawdowns observed in Jan–Apr 2026).

## Economic promotion bar and lean governance

- **Offline exploration log:** Record each meaningful comparison or failed attempt once in `exploration_log.jsonl` using three pragmatic states: `ACTIVE_EXPLORE`, `FEATURE_OR_INTERACTION_ONLY`, or `DEFERRED_OR_RETIRED`. No grant JSONs, 6-state approval workflows or staged sign-off waterfalls.
- **Advancement bar (for full 16-path stress, formal opposite-family QA and S3 freeze):** Both `BASE_PROXY` and `ADVERSE_PROXY` must beat `CASH` and applicable simple peers in L3, and beat `CASH` and the 19-shift `ACTIVITY_MATCHED` mean in L2, with adverse timing lift `> 1` weekly block SE and positive adverse L3 lead after removing the single best week.
- **Four hard boundaries:** Sealed Holdout (`>= 2026-05-01 UTC`) and Registry promotion, live trading/providers/production runtime changes, private credentials/Layer 2 data, and external `git push`/publication remain strictly Owner-gated per [AGENTS](../../AGENTS.md).
