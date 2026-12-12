# QUANT Strategy Research 2.0 — Master Blueprint V1.3 FULL

**Document ID:** BLUEPRINT-QUANT-R20-V1.3-FULL
**Disposition:** OWNER_LOCKED_BASELINE (Locked 2026-12-12 UTC+08 after independent opposite-family review `QA-NEON-R20-BLUEPRINT-V1-3-FULL-20261212-R1`)
**Consolidation:** GPT-6.2 Sol WEB, 2026-12-12 (UTC+08).
**Design provenance:** Astra A-00 V1.1, approved V1.2 amendments NB-01..06 and ADV-01, cross-family DRIFT-01..48 reconciliation, and Owner-authorized Phase 0 / T1 / T2 patch contracts.
**Source:** docs/engineering at 6b2e40af8adab7f83e3c8204ff49951ced5960ac; V1.1 SHA-256 5938a48495308ecb87d85e31e6d5e3ebe387c325b078f9d8ae33c91784124a13; V1.2 SHA-256 891ffa0d1834a0a4edd5c779cbec62aabf71d90d06c8a4c19fa8e67a00d8fcd9.
**Canonical location:** `docs/project/STRATEGY_RESEARCH_2_0_BLUEPRINT.md` (consolidated from candidate SHA-256 `4df0ccee0d1d8610c6dc7b79a5c682e23a77cc2c821ca4a9be5e025fc53936d2` with promotion-time cleanups `QA-V13-NB-01` and `QA-V13-NB-02`).

## Authority and use

This FULL document is the single controlling Research 2.0 technical blueprint (locked after independent opposite-family review `QA-NEON-R20-BLUEPRINT-V1-3-FULL-20261212-R1` and Owner confirmation). Controllers and Workers no longer merge old blueprint versions when preparing specifications. Superseded V1.0, V1.1, and V1.2 originals are archived under `docs/archive/legacy/project/` as immutable provenance only. In-flight tasks keep their approved contracts and pins; never change an exposed hypothesis by silently updating a document.

Use this document for technical planning, mathematical specifications and task design. CURRENT_CONTEXT / ACTIVE_QUEUE supply mutable state, canonical evidence and RESEARCH_REGISTRY supply qualification, the Charter supplies Owner methodology, and governance documents supply authority and model/resource routing. These are not additional blueprint versions. Resolve actual pins and authorization per task; this document grants no execution, data access, trade, deployment or registry change.

Personal, local, noncommercial decision support; future automated execution and rapid human response are design premises only. HOLDOUT=LOCKED (cutoff 1777593600000), B2=FROZEN, S9=DEFAULT_OFF, F2-B=CLOSED, TRADE_MODE=DISABLED, TRADE_API_KEY=NOT_CONFIGURED.

## Reading map

| Task | Relevant sections |
|---|---|
| Shared foundation | §§1–2, 4, 6, 9 |
| F1–F6 and C3 | §§2–4, 6, 9 |
| Cross-asset transfer | §§2.2–2.8, relevant strategy sections, §§4, 6 |
| Continuous exposure | §§2, 4, 6, 11, 16–17 |
| DATA-05 and X2 | §§2, 4, 6, 12, 16–17 |
| ML and portfolio | §§2, 4, 5, 13 |
| Execution research | §§4, 14–15 |
| Graduation | §§2, 4, 5.6, 7, relevant strategy sections |

Part I is the controlling technical contract. Part II contains the approved strategic direction and complete prospective design inputs, not automatically frozen parameters or evidence of measured Alpha. Preserve all unmodified original formulas, definitions, assumptions and experimental designs. Only clearly identified prospective choices are decided before outcomes in the relevant task.

---

# Part I — Strategy Research 2.0 implementation blueprint

## 1. Executive architectural decisions

Research 2.0 adopts the central conclusion of both reviews. Research 2.0 needs a reliable measurement engine, sufficient freedom to explore economically distinct hypotheses, and a small number of decisive qualification gates.

The most important revision is **matching strategy horizon, economic payoff and statistical requirements to the mechanism being tested**.

The primary research objective remains discovering sustained net-of-cost Alpha. Software acceptance, statistically attractive historical results and production readiness remain separate outcomes.

### 1.1 D1–D6 rulings

| Domain | Controlling V1.3 decision |
|---|---|
| **D1 — Statistics** | Two frequency-sensitive qualification tiers. Track A retains core economic and statistical gates. Regime attribution and parameter perturbations become robustness diagnostics. Six prospective variants per family, with transparent exploration-adjusted DSR. |
| **D2 — Strategies** | Six distinct mechanism families with matched 24–120H holding horizons. F6 explicitly compares relative strength, residual continuation and residual pullback. |
| **D3 — Execution** | Raw entry-open-to-initial-stop 1R, outward tick rounding, all-taker economics, unconditional next eligible +5m open subject only to structural invalidation. Quantity-aware funding and MTM. |
| **D4 — ML** | Defer base overlays to Phase 3. Certified bases for ML-04/05; chronological CV, deterministic comparators, single economic objective and LINK negative-transfer veto. X3 preserves independent native ML and unconditional risk/funding research. |
| **D5 — Engineering** | NumPy replay kernel, Decimal B2/reference oracle, thin five-module v2 adapter, four accounting corrections and twelve synthetic acceptance groups. |
| **D6 — Graduation** | L3 duration calculated from statistical power at portfolio freeze. One-use temporal audit, subsequent Feature Parity, and a practical 30–45 day microstructure shadow. |

### 1.2 Evidence and authority

The design follows the [finalized Charter](STRATEGY_RESEARCH_2_0_CHARTER.md), [Research Registry](../RESEARCH_REGISTRY.md), [current project evidence](PROJECT_STATE.md) and the Owner's V1.1 revision instructions.

| Evidence | Disposition |
|---|---|
| `research/foundation @ ceb4b9d9575dc10c148e7f30df9b2b743119cfc8` | Directly inspected static implementation baseline |
| Research 1.0 archive `2c370ae869d6c70fddaf3267ed897aa7514273ef` | Targeted read-only inspection of historical mechanism specifications |
| Original production baseline `f0e8e9e` | Directly inspected for the original blueprint |
| Current local `main` and `origin/main @ 5488078` | Reference advancement observed. Frozen B2 files and strategy contract unchanged from the original baseline |
| Current docs `2e1b29a` | A-00 kickoff recorded. Charter and research qualification policy unchanged |
| P-01 and P-02 | Previously verified artifact checksums. Empirical findings inherited from their respective authors |
| Sol and Neon reviews | Reconciled from the Owner-supplied revision findings |
| Live market, Holdout, installed runtime | No access or new verification during this revision |

The observed `main` advancement does not change the research implementation pin or establish a runtime deployment.

The preceding table is historical A-00 design provenance, not the current execution state. At consolidation, the accepted research/foundation reference is edd5f1ca6eea9e7bff9feecbfafa8ba9ad63a384 (QA-NEON-R20-PHASE0-V2-ADAPTER-20261212-R1). Active DRIFT-07/09 patch delivery, independent QA disposition, and any subsequent foundation integration are tracked in ACTIVE_QUEUE and PROJECT_STATE rather than hardcoded here; do not treat an unreviewed Worker commit as accepted foundation. The 5488078 Core reference, protected five B2 files, immutable 2c370ae Research 1.0 tag and v0.3.12 registry fixture are provenance; verify actual accepted state and machine registry when required. Review provenance: QA-NEON-R20-A00-BLUEPRINT-20261212-R2, REVIEW-SOL-R20-A00-20261212, QA-SOL-R20-BLUEPRINT-SPEC-DRIFT-20261212. First Astra planning run executed model was reported; second-run independent telemetry UNKNOWN.

All new numerical defaults below are prospective decisions. Their usefulness has not been established through Research 2.0 outcomes.

### 1.3 Invariants

- Research 1.0 remains permanently archived and read-only at `M_global=34`.
- Research 2.0 begins at `M_2.0=0`.
- L1 prior exposure must be disclosed.
- L2 remains LINK-only, zero-tuning, with separate first exposure and recheck identities.
- L3 remains sealed from `2026-05-01T00:00:00Z`.
- HYPE remains excluded.
- Frozen B2, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, disabled trading and production isolation remain unchanged.
- No Tier C dependency in qualifying F1–F6 strategies.
- No new research execution, repository changes, promotion or dispatch follows from this design.

---

# 2. D1 — Statistical qualification and exploration

## 2.1 Common measurement framework

| Item | Specification |
|---|---|
| L1 | BTCUSDT, ETHUSDT, SOLUSDT |
| L2 | LINKUSDT |
| Historical panel | `[2021-12-01, 2026-05-01)` UTC |
| Calendar | 1,612 reporting dates |
| Common initialization | First 32 complete daily bars |
| Earliest common scoring date | 2022-01-02 |
| Maximum common scored calendar | 1,580 dates before source-specific exclusions |
| Execution resolution | 5m |
| Primary scenario | S1 |
| Primary clustering | 48H |
| Sensitivity clustering | 72H and 120H |
| Bootstrap seed | `20261212` |

Report effective per-feature and joint coverage. Preserve the complete historical index even when individual strategies require additional initialization.

The four macro regimes remain:

- R1 — 2022 bear market.
- R2 — 2023 low-volatility environment.
- R3 — 2024 directional expansion.
- R4 — 2025 through April 2026 rotation.

These labels are for attribution. Signal generation and ML may only use causally observed market state.

### Core metrics

For executed trades \(i\), let \(r_i\) be net realized R.

\[
\mu=\frac{\sum_i r_i}{N}
\]

For daily marked net R \(x_d\):

\[
E_d=\sum_{j\le d}x_j
\]

\[
P_d=\max(0,E_1,\ldots,E_d)
\]

\[
MDD_R=\max_d(P_d-E_d)
\]

\[
Calmar_R=\frac{365\overline{x}}{MDD_R}
\]

Research uses additive normalized R equity.

NB-01: standalone A/B gates evaluate UNIT, 1R initial risk per trade (20R/15R MDD ceilings). Occupied portfolios, Track B pairings and C3 evaluate PORTFOLIO, 1R total initial-risk budget, split 1/S across eligible symbols (0.5R per strategy for a pair, then symbol split). RunResult and GateResult record risk basis. No implicit conversion. Continuous changed-notional exposure and daily-volatility risk units are not discrete stop-based R; absolute return, cost and MDD require common economic risk conversion. Scale-invariant comparisons still need consistent estimands/calendars and exposure disclosure.

An undefined statistic cannot qualify a candidate. A valid flat day contributes zero. Unavailable market history remains explicitly unavailable.

## 2.2 Frequency-sensitive qualification

Classify strategy frequency prospectively by its registered decision timeframe.

| Tier | Decision timeframe | Typical holding horizon | Track A minimum 48H clusters | Track B minimum 48H clusters |
|---|---|---:|---:|---:|
| Standard | 1h | 24–96H | 80 | 60 |
| Swing | 4h or 1d | 72H or longer | 50 | 45 |

The initial F1–F6 designs use the standard tier except F5, which uses the swing tier.

A strategy cannot change tier after inspecting results.

These sample floors are screening requirements. Actual uncertainty remains controlled by calendar bootstrap inference. A 50-cluster strategy with a weak or concentrated result does not qualify merely by reaching the floor.

### Final qualification matrix

| Criterion | Track A — Standalone | Track B — Complement |
|---|---:|---:|
| Frequency-specific 48H cluster floor | Mandatory | Mandatory |
| S1 net expectancy | ≥+0.05R/trade | >0 |
| S2 net expectancy | >0 | >0 |
| S5 adverse-only funding | >0 | Diagnostic |
| Cluster-L2WO | >0 | Diagnostic |
| Trade-level L2WO | Diagnostic | Diagnostic |
| LOSO | ≥2/3 positive | Diagnostic |
| F6 LOSO | ETH and SOL individually positive | Diagnostic |
| Marked maximum drawdown | ≤20R | ≤15R |
| Primary 80% bootstrap lower bound | Expectancy >0 | Drawdown contribution >0 |
| Individual regime positivity | Diagnostic | Diagnostic |
| Parameter perturbation stability | Diagnostic | Diagnostic |
| Daily correlation against qualified primary | Diagnostic | <0.30 |
| Contribution during primary drawdown | Diagnostic | >0 |
| Equal-risk occupied portfolio Calmar | Diagnostic | Strict improvement |
| L2 generalization | Mandatory | Mandatory |

The regime-consistency objective is retained through mandatory disclosure and interpretation of regime attribution. V1.1 removes the automatic rejection caused by a single negative regime.

Likewise, a failed neighboring parameter configuration becomes evidence about fragility. It does not automatically disqualify the registered candidate.

### Reporting diagnostics

Every candidate receives:

- S1/S2/S5 results.
- Annual and regime net-R attribution.
- 48H, 72H and 120H effective sample counts.
- Actual simultaneous holding exposure and concentration.
- Trade-level and cluster-level L2WO.
- Long/short and per-symbol decomposition.
- 80% and 95% confidence intervals.
- Parameter neighborhood report.
- PSR and discovery-adjusted DSR.
- Gross movement, fees, slippage and funding decomposition.

Avoid another composite score that obscures the economic evidence.

## 2.3 Cluster construction and L2WO

Sort executed trades by `(entry_open_ms, symbol, event_id)`.

For width \(W\):

1. Anchor a cluster at the earliest unassigned entry \(a_k\).
2. Include all trades across all symbols with entry times in \([a_k,a_k+W)\).
3. Start the next cluster at the earliest remaining entry.

Use anchored, non-transitive windows to prevent a continuous stream of trades from collapsing an entire season into one cluster.

\[
N_{\mathrm{eff},W}=K_W
\]

For each cluster:

\[
R_k=\sum_{i\in k}r_i
\]

Remove the two highest-contributing clusters, resolving ties by earliest anchor.

\[
\mu_{\mathrm{CL2WO}}=
\frac{\sum_i r_i-R_{(1)}-R_{(2)}}
{N-n_{(1)}-n_{(2)}}
\]

Track A requires \(\mu_{\mathrm{CL2WO}}>0\).

The trade-level companion removes the two highest individual trade returns.

Report actual holding-interval overlap separately. A 120H swing strategy can remain materially dependent across multiple 48H clusters. The 120H sensitivity and blocked confidence intervals make that visible.

## 2.4 Calendar bootstrap

Use synchronized circular moving-block resampling.

| Parameter | Value |
|---|---:|
| Primary block length | 14 days |
| Sensitivities | 7 and 28 days |
| Replicates | 10,000 |
| Seed | `20261212 + block_days` |
| 80% CI | 10th and 90th percentiles |
| 95% CI | 2.5th and 97.5th percentiles |

For trade expectancy, assign each 48H cluster's net sum and trade count to its anchor day. Resample the calendar and calculate the ratio of resampled sums to resampled counts.

**DRIFT-07 (authorized surgical patch):** Each non-transitive 48H cluster's entire net R and count belongs to its first executed entry's UTC anchor date. Align both to the registered common valid calendar; missing cluster details or an anchor outside it fail closed. For each synchronized calendar block sample I, estimate mu* = sum(R_day[I])/sum(n_day[I]), not mean daily MTM. A zero-count sample is undefined, ordered at negative infinity for conservative lower-tail inference; disclose its fraction. The primary 14d gate fails when undefined fraction exceeds 0.01 (new Owner-authorized patch rule), even if the lower bound is positive. Seven and 28 days are sensitivity diagnostics.

Track A requires q0.10(mu*) > 0; Track B requires q0.10 of executed complement contribution on the jointly resampled primary-drawdown mask > 0. Use linear quantile interpolation, preserving infinite endpoints conservatively without inf-inf arithmetic; report q0.10/q0.90 central 80% and q0.025/q0.975 central 95% intervals. No pre-gate rounding. Report Track B drawdown days and episode counts. DailyPanel / PANEL and continuous X1/X2 portfolio research retain synchronized daily-mean resampling with the same central interval definition. Historical q0.20 one-sided or inverted-CDF outputs remain explicitly labeled reproduction diagnostics only.

For paired portfolio comparisons, resample synchronized daily series using identical indices.

For Track B, resample the primary-drawdown mask and candidate contribution together.

Never cross a known invalid-data gap when constructing source blocks. Resample within contiguous valid segments, preserving segment-length proportions.

Use the 14-day result for decisions. Report other block lengths and their sensitivity.

Do not round before comparing against economic gates.

## 2.5 Track B and the common comparison calendar

Select the primary comparator from qualified Track A candidates using the highest primary bootstrap lower bound, then greater 48H support, then family ID.

Freeze this comparator before testing portfolio complements.

Exactly one primary confers formal Track B eligibility; after family ID use stable variant ID for remaining ties. Other pairings are exploratory diagnostics only. No qualifying A means B remains unassessed.

For every strategy and comparator, construct:

- `calendar_date`
- `valid_date`
- `daily_net_r`
- `active_exposure`
- `coverage_reason`

A valid date requires initialized inputs, a complete economically measurable execution day and all marks required by held positions. A causally known signal abstention is permissible. An unknown outcome or missing valuation is unavailable.

For a comparison group \(G\), define:

\[
\mathcal D_G=\bigcap_{i\in G}\mathcal D_i
\]

Publish:

1. Each candidate's full native-calendar statistics.
2. Statistics on the exact common valid calendar.
3. Dates excluded from each comparison and why.

Use the same common calendar for correlation, drawdown contribution, primary Calmar and combined portfolio Calmar.

Do not interpolate missing P&L or splice drawdown episodes across unobserved periods. Where a valuation gap intersects an open position and cannot be reconstructed causally, the affected comparison is inconclusive.

**DRIFT-09 (authorized surgical patch):** Use exact dates and the same contiguous segments as block_indices; within each segment start cumulative equity and peak at zero (peak=max(0,cumulative peaks)); take the maximum segment drawdown. Apply the boundaries to paired resampled paths. Before intersection, an invalid active-exposure valuation within the comparison window causes open_position_gap_free=False / INCONCLUSIVE for A/B/L2. No zero-filling unknown P&L. A documented recoverable full path or proven flat gap may support a separately identified full-path diagnostic. Segmented MDD is not an estimate of unobserved whole-period MDD.

Report native valid-date, exact pairwise common-date and global common-date views. Global intersection governs registered discovery-wide comparison and cross-variant Sharpe dispersion; each registered pair uses its exact common dates, e.g. candidate vs passive and buffer vs no-buffer. Disclose excluded dates/reasons, excluded P&L if known, exposure and counts; unrelated strategy C cannot silently truncate A vs B. Distinguish native full-path and conditional/segmented common-calendar MDD. Never select the favorable calendar retrospectively.

### Actual occupied portfolio

Run a chronological portfolio replay from the original candidate streams.

For the primary \(P\) and complement \(B\):

- Allocate total initial risk of 1R.
- Assign 0.5R budget to each strategy.
- Divide each strategy's budget equally among its structurally tradable symbols.
- Permit one active position per symbol across the entire portfolio.
- Process existing exits before new entries.
- Resolve same-time conflicts in favor of the primary, then family ID and event ID.
- Do not recycle rejected risk during the same decision cycle.
- Preserve the native holding period and exit geometry of every accepted trade.

The primary-only comparator receives its full 1R budget under identical symbol-allocation rules.

Introduce \(x_{PB,d}\) as the resulting occupied portfolio's daily net R. It must be generated by replay. A simple arithmetic average of independently executed strategy panels is insufficient because it ignores competition for symbol exposure.

Define the primary drawdown set:

\[
D_P=\{d:E_{P,d}<P_{P,d}\}
\]

Require:

\[
\operatorname{corr}(x_P,x_B)<0.30
\]

\[
\operatorname{mean}(x_{B,\mathrm{executed},d}\mid d\in D_P)>0
\]

\[
Calmar_R(PB)>Calmar_R(P)
\]

The primary 80% bootstrap lower bound of the executed B contribution on those drawdown dates must exceed zero.

Also disclose:

\[
\Delta DDContribution=
\operatorname{mean}(x_{PB,d}-x_{P,d}\mid d\in D_P)
\]

This captures risk displacement and avoided losses in addition to the complement's direct contribution.

If no Track A candidate survives, Track B remains unassessed. Frozen B2 cannot automatically substitute for an economically qualified primary.

## 2.6 L2 LINK generalization

Freeze the complete selected cohort together before opening any LINK outcomes.

| Criterion | Standard | Swing |
|---|---:|---:|
| Minimum independent 48H clusters | 30 | 15 |
| S1 expectancy | ≥max(0.01R, 30% of L1 expectancy) | Same |
| Direction mapping | Unchanged | Unchanged |
| Per-symbol normalization | Same frozen algorithm | Same |
| Parameter or horizon changes | Prohibited | Prohibited |

Define:

\[
Retention=\frac{\mu_{LINK}}{\mu_{L1}}
\]

The maximum acceptable expectancy decay is 70%, subject to the positive absolute floor.

S2, S5, regime decomposition, sign consistency across available regimes, 120H cluster sensitivity and bootstrap uncertainty remain mandatory disclosures.

Report per-regime LINK cluster support. If the frozen primary fails first LINK transfer, suspend dependent B promotion; no replacement selected from exposed LINK outcomes. Continuous/cross-sectional hypotheses need their own prospective return/risk estimand, support, zero-tuning transfer and validation cohort; do not automatically inherit discrete per-trade sample gates.

Adequate support with failed economics closes the tested hypothesis. Insufficient support produces `L2_INCONCLUSIVE`. Neither result authorizes retuning on LINK.

Additional L2 symbols remain an optional prospective Owner amendment. They cannot be introduced after reviewing LINK results to rescue a failed candidate.

## 2.7 Exploration budget and selection accounting

Authorize a planning budget of **six outcome-bearing variants per family**, inside the requested five-to-eight range.

Each family receives:

- Three prespecified structural configurations.
- Two economically matched holding horizons.
- Six total combinations.
- At most one selected configuration entering L2.

The total prospective Phase 1 discovery budget is:

\[
K_{\mathrm{explore,max}}=6\times6=36
\]

C3 is a separate fixed reference.

S1, S2 and S5 are compulsory cost measurements of the same configuration. They do not create additional selectable variants.

Record every evaluated configuration, including failures. Count a newly selectable entry rule, exit shape, horizon, feature transformation or parameter configuration as a new variant.

### Selection rule

Within each family:

1. Evaluate all preregistered variants together.
2. Identify Track A-eligible configurations.
3. Select the eligible configuration with the highest 14-day bootstrap lower bound.
4. Break ties by higher S2 expectancy, greater 48H support and stable variant ID.
5. Where no configuration qualifies for Track A, evaluate economically eligible configurations for Track B against the frozen primary.

Publish the entire family response surface. The selected configuration carries its exploration history into subsequent reporting.

### Discovery-adjusted DSR

Maintain separately:

\[
K_{\mathrm{explore}}=
\#\{\text{distinct outcome-bearing discovery configurations}\}
\]

\[
M_{2.0}=
\#\{\text{consumed frozen verifications}\}
\]

For Phase 1, calculate daily marked Sharpe across the evaluated discovery cohort on the common valid calendar.

Use the existing PSR/DSR helper with:

- `m_primary = max(2, K_explore)` for the discovery-adjusted diagnostic.
- Empirical cross-variant daily Sharpe dispersion where estimable.
- The existing conservative variance fallback when the cohort is insufficient, disclosed explicitly.

Report raw Sharpe, PSR, discovery-adjusted DSR, actual \(K_{\mathrm{explore}}\) and formal \(M_{2.0}\) separately.

DSR is diagnostic. Correlated variants make an exact independent-trial interpretation unreliable. The decisive protection remains zero-tuning cross-asset transfer and the single-use temporal examination.

## 2.8 Slim Ledger 2.0

Use one append-only JSONL file with a small header.

```json
{
  "schema": "QUANT_RESEARCH_LEDGER_V2",
  "m_initial": 0,
  "legacy_research_1_0_ref": {
    "m_global": 34,
    "status": "ARCHIVED_READ_ONLY"
  },
  "l1_prior_exposure": true
}
```

Every ordinary record uses the following thirteen fields.

```json
{
  "seq": 1,
  "recorded_at_utc": "<UTC timestamp>",
  "record_type": "EXPLORATION",
  "data_pool": "L1",
  "strategy_id": "R20_F1_TREND_PULLBACK_V1",
  "variant_id": "A_48H",
  "spec_hash": "<canonical SHA-256>",
  "code_commit": "<Git commit>",
  "m_delta": 0,
  "m_after": 0,
  "result_status": "COMPLETED",
  "evidence_path": "<relative run report path>",
  "note": ""
}
```

Permitted record types:

```text
EXPLORATION
PARAM_COMPARE
FROZEN_VERIFY
```

Permitted empirical pool identities:

```text
L1
L2_FIRST_EXPOSURE
L2_RECHECK
L3
```

The ledger is deliberately small.

- Discovery records append the outcome disposition with zero increment.
- A frozen verification appends its exposure record immediately before the first authorized outcome access with `m_delta=1`.
- Its referenced report stores the final disposition, including partial failure.
- An optional correction or completion line references the same identity with `m_delta=0`.
- Never delete or rewrite an exposure.
- Validate sequence numbers, duplicate counted identities and cumulative arithmetic.

The run report contains detailed coverage, authorization references, input pins, execution configuration, statistics, model artifacts, diagnostics and final results.

No hash chain, multi-stage crash protocol, signature infrastructure or duplicated coverage payload is required.

---

# 3. D2 — Six mechanism-matched strategies

## 3.1 Shared definitions

Each family receives exactly three signal configurations and two horizon configurations.

Let:

- \(C_t,H_t,L_t\) denote completed decision-frame OHLC prices.
- \(d\in\{-1,+1\}\) represent short and long.
- \(e_t\) be `trend_efficiency_20`.
- \(b_t\) be `taker_buy_imbalance`.
- \(p_t\) be `donchian_pos_20`.
- \(s_t\) be `ema_slope_20_atr`.
- \(v_t\) be `vol_compression_ratio_6_60`.
- \(w_t\) be `bb_width_pct_rank_60`.

For drifting features, define strictly causal per-symbol percentile rank:

\[
Q_N(x_t)=
\frac{\#(x_j<x_t)+0.5\#(x_j=x_t)}{N},
\quad j=t-N,\ldots,t-1
\]

Define direction-adjusted rank:

\[
Q_N^d(x_t)=
\begin{cases}
Q_N(x_t),&d=+1\\
1-Q_N(x_t),&d=-1
\end{cases}
\]

Use prior finite observations from a complete registered window. Settlement features use distinct settlement events.

Required unavailable features produce abstention. Raw USD liquidity, fixed raw volatility thresholds, unnormalized basis and unnormalized funding carry are excluded.

DRIFT-13: require all N prior finite observations and a finite current value. Constant tied history ranks 0.50, not 1.00. Zero-sign direction inputs abstain. Weak empirical CDF is not equivalent.

### Horizon matrix

| Family | Frame | Signal configurations | Holding caps | Exit profile |
|---|---|---|---|---|
| F1 | 1h | EMA slope thresholds | 48H / 96H | Staged trend |
| F2 | 1h | Range-edge depth | 24H / 48H | Fixed mean-reversion |
| F3 | 1h | Crowding percentile | 24H / 48H | Fixed unwind |
| F4 | 1h | Compression percentile | 48H / 96H | Staged trend |
| F5 | 4h | Basis-dislocation percentile | 96H / 120H | Fixed basis reversal |
| F6 | 1h | Relative strength / continuation / pullback | 48H / 72H | Fixed residual continuation |

The horizon is part of the registered strategy identity. Every horizon consumes a discovery slot.

## 3.2 F1 — Trend pullback and continuation

**ID** `R20_F1_TREND_PULLBACK_V1`  
**Targets** R1, R3, R4 · **Tier** A

Hypothesis: an efficient directional market temporarily loses momentum, then reclaims the previous close with renewed participation.

Set \(d=\operatorname{sign}(s_{t-1})\).

Require:

\[
e_{t-1}\ge0.30,\quad |s_{t-1}|\ge\theta
\]

\[
d(C_{t-1}-C_{t-2})<0
\]

\[
d(C_t-C_{t-2})>0
\]

Require `rel_trade_count_20[t] > rel_trade_count_20[t-1]`.

Enter in direction \(d\).

The pre-entry structural invalidation is the pullback bar's low for longs and high for shorts.

Configurations:

- A — \(\theta=0.25\)
- B — \(\theta=0.35\)
- C — \(\theta=0.45\)

Use 48H and 96H staged trend exits.

This design uses one P58-C1 feature. Renewed participation supplies a separate information channel from the historical S02 price-only pullback structure.

## 3.3 F2 — Range-edge mean reversion

**ID** `R20_F2_RANGE_REENTRY_V1`  
**Targets** R2, R4 · **Tier** A

Hypothesis: failure to remain near a range extreme predicts partial reversion when directional efficiency is low.

Require \(e_{t-1}\le0.20\).

Long:

\[
p_{t-1}\le\theta,\quad p_t\ge0.25,\quad C_t>C_{t-1}
\]

Short:

\[
p_{t-1}\ge1-\theta,\quad p_t\le0.75,\quad C_t<C_{t-1}
\]

The structural invalidation is the adverse boundary of the frozen 20-bar box ending at \(t-1\).

Configurations:

- A — \(\theta=0.10\)
- B — \(\theta=0.15\)
- C — \(\theta=0.20\)

Use a fixed +1.25R target with 24H and 48H caps.

Avoid additional RSI or EMA-stretch gates. Their information overlaps substantially with Donchian position.

## 3.4 F3 — Crowding exhaustion reversal

**ID** `R20_F3_LEVERAGE_UNWIND_V1`  
**Targets** R1, R4 · **Tier** B1

Hypothesis: directional funding pressure becomes vulnerable when OI expansion is followed by aggressive-flow reversal.

Let:

\[
g_t=\text{funding_oi_crowding_6}_t
\]

\[
o_t=\text{oi_log_change_6}_t
\]

Set \(c=\operatorname{sign}(g_{t-1})\).

Require:

\[
o_{t-1}>0,\quad e_{t-1}>0.20
\]

\[
Q_{168}^c(g_{t-1})\ge\theta
\]

\[
c b_{t-1}\ge0,\quad c b_t\le-0.04
\]

Enter \(d=-c\).

The structural invalidation is the adverse extreme of the two-bar reversal formation.

Configurations:

- A — \(\theta=0.80\)
- B — \(\theta=0.85\)
- C — \(\theta=0.90\)

Use a fixed +1.5R target with 24H and 48H caps.

The OI expansion requirement resolves the directional ambiguity of the funding-times-OI product. Causally delayed OI publication and funding availability must both be respected.

ADV-01: before F3 outcomes, verify funding_oi_crowding_6 = funding_evt_carry_bps_day × oi_log_change_6, sign convention and causal coverage of oi_log_change_6 throughout Dec 2021–Apr 2026. Blind X-only evidence is not Alpha evidence.

## 3.5 F4 — Realized-volatility compression release

**ID** `R20_F4_REALIZED_VOL_RELEASE_V1`  
**Targets** R2, R3 · **Tier** A

Hypothesis: an acceleration in short-term realized volatility following compression creates an opportunity before a mature trend emerges.

Require:

\[
e_{t-1}<0.30,\quad w_{t-1}\le\theta
\]

\[
v_{t-1}\le0.75,\quad v_t>0.75
\]

Enter long when \(C_t>H_{t-1}\), or short when \(C_t<L_{t-1}\).

Use the opposite boundary of the pre-breakout bar as the structural invalidation.

Configurations:

- A — \(\theta=0.15\)
- B — \(\theta=0.25\)
- C — \(\theta=0.35\)

Use 48H and 96H staged trend exits.

The mechanism relies on realized short/long volatility transitions. It has no implied-volatility dependency and requires no volume or flow-confirmation threshold.

## 3.6 F5 — Derivatives-basis dislocation and normalization

**ID** `R20_F5_BASIS_DISLOCATION_V1`  
**Targets** R1, R4 · **Tier** B1-Series

Hypothesis: an extreme mark/index basis dislocation backed by expensive same-direction funding exhibits a tradable normalization phase.

Calculate the directional 180-bar causal percentile of `mark_index_basis_bps` on 4h bars.

Calculate the directional rank of current `funding_event_carry_bps_day` relative to the preceding 30 distinct valid settlements.

DRIFT-03: F_t = funding_event_carry_bps_day = funding_rate × 10,000 × 24 / interval_hours, in signed bps/day. Use actual causal declared settlement cadence; rank on the distinct settlement clock then carry the latest causally available rank to decision bars. Missing/non-positive interval or nonfinite rate invalidates the event and any required rank window; never skip invalid events or impute a constant cadence silently. Verify catalog-derived carry against causal feature-store values before outcomes. Preserve dynamic cadence transitions including SOL 2h→8h.

For crowded direction \(c\), require:

\[
Q_{180}^c(B_{t-1})\ge\theta
\]

\[
Q_{180}^c(B_t)<0.80
\]

\[
Q_{30}^c(F_t)\ge0.70
\]

Enter \(d=-c\).

The structural invalidation is the adverse extreme of the trigger bar.

Configurations:

- A — \(\theta=0.85\)
- B — \(\theta=0.90\)
- C — \(\theta=0.95\)

Use a fixed +1.5R target with 96H and 120H caps.

This gives the 4h mechanism 24–30 bars to realize its hypothesis. Report price P&L and funding P&L separately.

`mark_index_basis_bps` is the sole basis input. Premium and spot basis are redundant for the initial experiment.

## 3.7 F6 — Relative strength and lagged-beta residual

**ID** `R20_F6_BETA_RESIDUAL_V1`  
**Targets** R3, R4 · **Tier** A  
**Tradable L1 assets** ETH and SOL  
**Context** BTC

The inspected feature implementation computes:

\[
u_t=r_{\mathrm{asset},t}-\beta_{t-1,24}r_{\mathrm{BTC},t}
\]

`btc_residual_return_24` is therefore a **single-bar residual with a 24-bar beta lookback**.

Use:

\[
m_t=\text{rel_return_vs_btc_24}_t
\]

\[
q^{BTC}_t=Q_{168}(|\text{btc_context_ret_6}_t|)
\]

Require \(q^{BTC}_t\le0.50\) for every configuration.

DRIFT-04/05: use rank of absolute BTC six-bar context return on the 1h decision clock, not trend_efficiency_20 or signed-return rank. BTC is context, not a tradable F6 leg. ETH/SOL in L1; LINK in L2 with BTC context. The residual above is a single bar with lagged beta, not 24h accumulated residual.

Set \(d=\operatorname{sign}(m_t)\).

### Configuration A — Multi-bar relative strength

Require:

\[
Q_{168}^d(m_{t-1})<0.80,\quad Q_{168}^d(m_t)\ge0.80
\]

No single-bar residual confirmation.

### Configuration B — Residual continuation

Require:

\[
Q_{168}^d(m_t)\ge0.80
\]

\[
Q_{168}^d(u_{t-1})\ge0.85,\quad d u_t>0
\]

This requires continuation after the original residual shock.

### Configuration C — Residual pullback and recovery

Require:

\[
Q_{168}^d(m_t)\ge0.80
\]

\[
Q_{168}^d(u_{t-2})\ge0.85
\]

\[
d u_{t-1}<0,\quad |u_{t-1}|<|u_{t-2}|,\quad d u_t>0
\]

This tests whether allowing short-term micro-reversion improves the entry.

For all three configurations, structural invalidation is the adverse extreme of the preceding three completed decision bars.

Use a fixed +1.75R target with 48H and 72H caps.

F6 remains single-leg. Its scientific claim concerns conditional asset-specific strength, with BTC providing causal context. It does not assume a genuinely BTC-neutral portfolio.

## 3.8 Research 1.0 differentiation

Historical dispositions are taken from the [research qualification record](../RESEARCH_REGISTRY.md), [project evidence](PROJECT_STATE.md) and targeted archived specifications.

| Family | Closest Research 1.0 evidence | Failure or limitation addressed by V1.1 |
|---|---|---|
| **F1** | #32 S02-V2 ATR floor, 48H. Positive +0.0894R/trade, failed three-of-six positive quarters | Independent efficiency and participation-driven reclaim, two mechanism-matched horizons, full-calendar stability assessment without the retired quarter veto |
| **F2** | #33 ML-02B fixed 24H pilot and #34 native 4h/24H pilot. Weak incremental and robustness evidence | Explicit range-only prior, failed-excursion trigger, smaller mean-reversion target and 24H/48H comparison before any ML |
| **F3** | #31 Crowding, 4h/120H. Limited pass against price-only control, uncertainty interval crossing zero | Introduces OI expansion and shorter flow-unwind timing. Requires direct B2 comparison and LINK transfer |
| **F4** | #30 FLOW, 4h/504H. Negative paired increment against no-flow control | Tests realized-volatility release before mature trend, removes the failed TBI-confirmation dependency and shortens capital occupation |
| **F5** | #25 N2 funding carry, 120H. −0.0935R/trade, zero positive symbols | Uses normalized mark/index price dislocation and re-entry as the trigger. Requires profitability after removing favorable funding |
| **F6** | #29 N3 XS momentum, 120H. +0.0265R/trade with negative leave-one-out robustness | Separates multi-bar relative strength from one-bar residual shocks, tests continuation versus pullback, and avoids mandatory second-leg friction |

The two ML pilots also inform D4. Trial #33 produced positive aggregate R but missed expectancy and drawdown requirements and failed to establish significant superiority over C1. Trial #34 failed incremental value and robustness.

None of the six proposals reopens a closed 1.0 trial. Their differentiated hypotheses must remain explicit in their registered specifications.

## 3.9 Orthogonality and Frozen B2

F1 and F4 use mutually exclusive prior efficiency regions at 0.30. F2 and F3 use mutually exclusive prior efficiency regions at 0.20.

These structural distinctions reduce simultaneous triggering. Actual economic independence must be measured.

Phase 1C produces daily Pearson and Spearman matrices, joint drawdown frequency, conditional loss, actual shared-symbol occupancy, and ±24H same-direction co-firing after 48H deduplication.

Flag co-firing ≥60% or daily correlation ≥0.50 as potential redundancy. Portfolio admission requires pairwise signed correlation <0.30.

### C3 reference

Reuse the existing Frozen B2 historical adapter (`research/foundation:packages/quant_research/src/quant_research/baseline_b2.py`) and Decimal simulator (`research/foundation:packages/quant_research/src/quant_research/simulator.py`).

Preserve B2's native:

- 5m evaluation cadence.
- 32-bar-per-frame initialization.
- Episode and trigger logic.
- Entry bands and expiration.
- Stop and target geometry.
- Six-hour holding cap.

The new pure-taker entry simplification applies to F1–F6. Frozen B2 retains its own admission behavior.

Use symbol-specific instrument geometry, common +5m execution delay, normalized S1/S2/S5 economics and externally rebased raw-open-to-native-stop R.

Compare these independently replayed books on the common valid calendar:

1. C3 alone, total budget 1R.
2. Qualified primary alone, total budget 1R.
3. Each qualified primary/complement pair, total budget 1R.
4. Selected equal-risk multi-strategy portfolio, total budget 1R.

Every book enforces actual one-position-per-symbol occupancy. Portfolio strategies compete for available symbols inside their own book. C3 remains an independent counterfactual.

Report relative daily net R, drawdown, Calmar, occupied risk, turnover and rejected opportunity counts. Do not interpret historical B2 reconstruction as observed live performance.

Also report common dates/exclusions and risk-budget equivalence. Reuse C3 execution traces and DailyPanel if code/data/contract pins match; recompute derived Bootstrap, MDD, Calmar under accepted corrected metrics, not old summaries. No redundant simulator rerun solely to change statistics. Preserve declared dynamic settlement intervals in C3 tape; no changes to frozen B2.

---

# 4. D3 — Unified execution and economic accounting

## 4.1 Canonical risk

Let:

- \(E\) be the raw next eligible 5m opening price.
- \(a_t\) be the completed decision-frame `atr_pct_14`.
- \(d\) be trade direction.
- \(\delta\) be the instrument tick.

Calculate:

\[
D_{\mathrm{raw}}=E\max(2a_t,0.012)
\]

\[
S_{\mathrm{raw}}=E-dD_{\mathrm{raw}}
\]

Round outward.

\[
S_0=
\begin{cases}
\delta\lfloor S_{\mathrm{raw}}/\delta\rfloor,&d=+1\\
\delta\lceil S_{\mathrm{raw}}/\delta\rceil,&d=-1
\end{cases}
\]

The universal denominator is:

\[
\boxed{1R=|E-S_0|}
\]

For assigned risk weight \(w\):

\[
Q=\frac{w}{|E-S_0|}
\]

Use raw economic distance consistently across all friction scenarios.

All fees, slippage and funding remain in the numerator. A stop can realize a loss exceeding 1R after costs and gaps.

| Instrument | Tick | Quantity step | Minimum notional |
|---|---:|---:|---:|
| BTCUSDT | 0.10 | 0.001 | 50 USDT |
| ETHUSDT | 0.01 | 0.001 | 20 USDT |
| SOLUSDT | 0.01 | 0.01 | 5 USDT |
| LINKUSDT | 0.001 | 0.01 | 20 USDT |

Construct price levels using Decimal-based integer-grid arithmetic. Round targets away from entry.

The initial research model uses exact fractional normalized quantities. Account-sized quantity and notional feasibility belong to graduation.

## 4.2 Taker entry

For a completed decision bar at \(t\):

1. Compute a signal using observations available at or before \(t\).
2. Freeze direction and the family-specific structural invalidation \(I_t\).
3. Read the exact 5m opening price at \(t+5\mathrm{m}\).
4. Cancel only when the opening price has crossed the structural invalidation:

\[
d(E-I_t)\le0
\]

5. Otherwise execute using the registered friction scenario.

There is no discretionary fill band, 10-minute expiration, impulse-size filter or retrospective cancellation based on the intervening bar's extremes.

Missing entry data, invalid geometry, occupancy and an ineligible maximum holding horizon remain mechanical exclusions.

The structural invalidation \(I_t\) is fixed at decision time. The initial execution stop \(S_0\) is constructed at the actual eligible opening price. They serve different purposes.

The legacy EntrySignal contract (`research/foundation:packages/quant_research/src/quant_research/interfaces.py`) requires non-null entry bounds and expiry. Use a small immutable `v2.contracts.EntrySignal` for next-open research signals containing:

```text
signal_id
strategy_id
symbol
decision_ms
direction
structural_invalidation_price
```

Map it into the shared replay event representation. Keep the original legacy `EntrySignal` unchanged for B2 and existing callers.

NB-04: retain +5m as the historical reference. Phase 4/L4 adds t+0 latency sensitivity: earliest genuinely actionable next open after decision/input availability and modeled latency, never a pre-availability fill. Do not replace conservative baseline based on outcomes.

## 4.3 Exit profiles

Reuse the existing target-stage, trailing-rule, Wilder ATR and ratchet semantics.

| Profile | Targets | Residual management |
|---|---|---|
| `FIXED_REVERSION` | 100% at +1.25R | Time cap |
| `FIXED_UNWIND` | 100% at +1.5R | Time cap |
| `FIXED_BASIS` | 100% at +1.5R | Time cap |
| `FIXED_RESIDUAL` | 100% at +1.75R | Time cap |
| `STAGED_TREND` | 50% at +1.5R, 30% at +2.8R | Remaining 20%, breakeven after TP1, 1h ATR14 ×2 trail |
| `EXIT_A_FIXED_TB_24H` | 100% at +2R | Reference compatibility fixture |

Holding cap is an explicit family-variant field.

For staged trend exits, use the trailing watermark since entry, 32 completed source-frame bars for ATR calculation, tighten-only ratcheting and next-execution-bar visibility.

The five archived ExitContract definitions (`research/foundation:packages/quant_research/src/quant_research/exit_contract.py`) remain immutable compatibility references.

The generic execution specification requires:

```text
exit_id
max_hold_ms
targets
residual_fraction
breakeven_after
trail
checkpoints_ms
```

Checkpoint offsets remain empty during Phase 1. Their execution policy is implemented in Phase 3.

## 4.4 Chronological execution precedence

For each execution bar:

1. Existing-position adverse opening gap.
2. Previously scheduled discretionary exit, when supported.
3. Newly eligible entry.
4. Strictly interior funding events.
5. Intrabar effective stop.
6. Ordered targets when no stop was touched.
7. Breakeven and completed-frame trail updates.
8. Exact bar-close funding on remaining quantity.
9. Mandatory time-cap exit.
10. Future checkpoint evaluation, when supported.

Apply:

- `ADVERSE_OPEN_OR_STOP`
- `STOP_BEFORE_ORDERED_TARGETS`
- `HARD_STOP_BEFORE_TIME_EXIT`

Record ambiguous same-bar touches.

Do not apply an updated trail retroactively to the bar that created it. A TP1-triggered breakeven stop references the actual adverse entry fill.

Entry candidates require:

\[
entry\_open\_ms+max\_hold\_ms<pool\_end
\]

Do not silently truncate trade paths at the historical boundary.

## 4.5 Friction and funding

| Scenario | Fee/side | Slippage/side | Nominal RT | Funding |
|---|---:|---:|---:|---|
| S1 | 5 bps | 1.5 bps | 13 bps | Signed |
| S2 | 7.5 bps | 2.25 bps | 19.5 bps | Signed |
| S5 | 5 bps | 1.5 bps | 13 bps | Adverse only |

All fills, including target fills, use taker economics.

For entry reference \(E\), exit reference \(X\) and slippage fraction \(s\):

\[
E_f=E(1+ds)
\]

\[
X_f=X(1-ds)
\]

Calculate fees on each actual fill notional.

For each funding settlement:

\[
F_k=-d\cdot rate_k\cdot mark_k\cdot Q_{\mathrm{remaining},k}
\]

S5 applies:

\[
F_k^{S5}=\min(0,F_k)
\]

The settlement clock uses the outstanding quantity at the settlement event. A fully closed position receives no subsequent funding. A partial target reduces funding exposure immediately.

At exact bar-close equality, intrabar stop and target fills precede funding. Time-cap exits follow funding. Newly opened positions do not pay the settlement at their own opening.

Accumulate signed fees, price movements and funding independently. Do not subtract an additional nominal round-trip charge.

Funding marks: DATA03_R2_MARK_KLINES 5m mark history is primary across NumPy replay, C3 account_fills and X1. Null mark_price on settlement rows does not prove mark klines absent. Explicitly track LAST_CLOSED_5M_PROXY fallback with source, timestamp, count and affected cashflow; a proxy is not an observed mark. Missing/stale required marks or an unreconstructable held-position valuation cannot silently qualify. Disclose funding and price P&L separately.

---

# 5. D4 — Hybrid ML 2.0

**Implementation deferred to Phase 3.**

Phase 0 retains only the interfaces required to consume immutable candidate observations and execution traces later.

## 5.1 Eligibility and chronological folds

Only L1+L2 certified base strategies qualify for ML-04/05 overlays. Separately registered X3 unconditional risk/volatility/funding or native cross-sectional ML is not subject to this base-overlay admission; it requires chronological validation, deterministic comparators and economic qualification. ML-01..03 remain historical Research 1.0 identities, not silently reopened trials.

| Fold | Expanding training ends | Validation |
|---|---|---|
| WF1 | 2023-05-01 | May–October 2023 |
| WF2 | 2023-11-01 | November 2023–April 2024 |
| WF3 | 2024-05-01 | May–October 2024 |
| WF4 | 2024-11-01 | November 2024–April 2025 |
| WF5 | 2025-05-01 | May–October 2025 |
| WF6 | 2025-11-01 | November 2025–April 2026 |

Training begins with the available December 2021 causal history.

For maximum registered holding horizon \(H\):

\[
G=H+5\mathrm{m}
\]

For validation interval \([V_0,V_1)\):

- Training labels require \(t+G<V_0\).
- Validation candidates require \(t\ge V_0\) and \(t+G<V_1\).
- Exclude entire crossing candidate clusters from training.
- Fit preprocessing and model parameters on the training fold alone.
- Start validation flat and apply identical boundary exclusions to all arms.

Initial ML support requirements are 40 training clusters and 10 validation clusters per usable fold, with at least five usable folds and 80 total out-of-fold clusters.

Insufficient evidence preserves the deterministic strategy.

## 5.2 Locked objective

For each evaluated arm:

\[
\boxed{J(A)=\operatorname{mean}_d(x_{A,d}^{S1})}
\]

The scalar objective is net marked R per common calendar day.

This incorporates rejected trades, changed position sizing, holding periods, occupancy and opportunity cost.

Require positive paired improvement against C0 and C1:

\[
\Delta J(ML,C0)>0
\]

\[
\Delta J(ML,C1)>0
\]

Use the D1 paired 14-day bootstrap. Require a positive 80% lower bound against both comparators, positive improvement in at least four folds and nonnegative aggregate S2 improvement.

Apply Holm correction at familywise 10% across the registered promotable comparisons.

A qualifying deterministic C1 remains the preferred fallback whenever ML fails to establish incremental benefit.

If C1 itself fails to establish benefit over C0, retain C0. Before Phase 3 outcomes, declare proportionate S5 floor/non-degradation and maximum acceptable MDD deterioration relative to C0 (1.10× is a historical example, not a newly locked threshold). Disclose actual average risk and matched-risk diagnostics when sizing differs, so simple de-risking is not misclassified as prediction skill. Never set thresholds after outcomes.

## 5.3 ML-04 — Conditional sizing

Start with one fixed, regularized Ridge model per certified mechanism.

Use three causal standardized inputs:

\[
X=
[d\cdot TBI,\ \log(relQuoteVolume_{20}),\
d\cdot CVDNorm_{20}]
\]

Train on the candidate's registered native-exit net S1 return. Preserve its selected 24–120H horizon.

| Arm | Policy |
|---|---|
| C0 | Full registered risk |
| C1 | Full risk if the sum of standardized inputs ≥0, otherwise half risk |
| ML-04 | Full risk if predicted net R ≥0.05, otherwise half risk |

Use inverse-concurrency training weights, fold-local normalization, an unpenalized intercept and Ridge \(\alpha=100\).

At Phase 3 implementation, correct the existing fold transformer's asset-indicator behavior (`research/foundation:packages/quant_research/src/quant_research/ml_research/empirical/models.py`). Disable automatic ETH/SOL intercepts, asset interactions, missingness flags and target-driven feature selection for the initial three-feature model.

Defer Elastic-Net and additional feature sets until evidence demonstrates a need.

## 5.4 ML-05 — Adaptive exits

Stage 1 constructs the deterministic Exit-C1 policy.

Preserve the certified maximum holding horizon. Introduce one checkpoint:

| Maximum hold | Checkpoint |
|---|---:|
| 24H | 12H |
| 48H | 12H |
| 72H, 96H, 120H | 24H |

At the checkpoint, use:

\[
z_1=d(M_t-E)/D
\]

\[
z_2=d\cdot TBI_t
\]

\[
z_3=MFE_{\mathrm{visible},t}/D-z_1
\]

Exit-C1 schedules flattening when:

\[
z_1\le0\quad\text{or}\quad(z_2<0\land z_3\ge1)
\]

Otherwise continue under the native exit.

Stage 2 trains a Ridge model on the incremental net value:

\[
Y=R_{\mathrm{continue}}-R_{\mathrm{flatten}}
\]

Continue when predicted \(Y>0\). Otherwise flatten at the next eligible +5m opening.

Both actions incorporate remaining quantity, future incremental costs and actual chronological funding. The protective stop remains active during the delay.

Qualify through full policy replay, including the downstream opportunities affected by earlier exits.

## 5.5 CPCV and LINK recheck

In Phase 3, add eight contiguous calendar groups with boundaries:

```text
2021-12-01
2022-11-01
2023-05-01
2023-11-01
2024-05-01
2024-11-01
2025-05-01
2025-11-01
2026-05-01
```

Use eight groups, two test groups per combination, 28 fits and seven reconstructed paths.

Apply maximum-horizon purging, future-side embargo and exclusion of training feature histories overlapping a test block.

CPCV provides path-stability diagnostics. Chronological validation controls selection.

After choosing one policy on L1, freeze and refit it once on eligible L1 observations.

Require LINK recheck:

\[
J_{LINK,new}>0
\]

\[
J_{LINK,new}\ge0.90J_{LINK,C0}
\]

\[
MDD_{LINK,new}\le1.20MDD_{LINK,C0}
\]

Apply inherited frequency-specific support requirements.

A failed recheck vetoes the overlay. Keep the certified base strategy without further LINK-directed optimization.

## 5.6 ML-06 — Portfolio intelligence

Stage 1 requires two or more certified strategies with pairwise correlation <0.30.

Use deterministic risk allocation:

- Previous 90 completed days of marked returns.
- Daily inverse-volatility weights with a 60% individual cap.
- Equal weights until 60 valid observations exist.
- A 50% risk haircut when rolling pair correlation reaches 0.60.
- Gross initial risk ≤1R.
- Long and short risk budgets each ≤0.60R.
- One occupied portfolio position per symbol.

Use previous-day marked drawdown to scale new risk.

| Drawdown | Multiplier |
|---|---:|
| <5R | 1.00 |
| 5–10R | 0.75 |
| 10–15R | 0.50 |
| ≥15R | 0.25 |

Apply adjustments prospectively to new positions.

Compare against static equal-risk allocation using identical opportunities and occupancy.

Stage 2 macro routing remains deferred until three certified mechanisms exist, deterministic allocation has established incremental value and a prospective analysis identifies persistent conditional portfolio risk. Any routing model must beat static allocation and the deterministic risk allocator on the same primary objective.

Preregister minimum drawdown-episode support before Stage 2 outcomes. Historical V1.0 20-episode gate is not automatically restored. If no sufficient evidence, retain deterministic allocation.

---

# 6. D5 — Lean Phase 0 engineering contract

## 6.1 Minimum implementation scope

**Package** `PKG-R20-PHASE0-V2-ADAPTER`

```text
quant_research/v2/
├── __init__.py
├── contracts.py
├── feed.py
├── runner.py
├── metrics.py
├── ledger.py
└── exits/
    └── __init__.py
```

Phase 1 introduces `alphas/`.

Phase 3 introduces `ml_lab.py`, fitted-model integration, CPCV, checkpoint policies and associated fixtures.

Phase 0 contains no real strategy implementations.

| Module | Responsibility |
|---|---|
| `contracts.py` | Pool, signal, exit, protocol, coverage, fill-trace and result contracts |
| `feed.py` | Causal feature and execution-source alignment, pool guards, coverage |
| `runner.py` | Existing NumPy kernel orchestration, occupancy, friction batching, B2 adapter |
| `metrics.py` | Daily MTM, calendar alignment, clustering, bootstrap, Track A/B and transfer gates |
| `ledger.py` | Flat JSONL append and accounting verification |
| `exits/` | Projection of fixed and staged specifications onto existing exit semantics |

Minimum interfaces:

```text
load_feed(pool, requirements) -> ResearchFeed

evaluate(causal_view, alpha_spec) -> tuple[EntrySignal, ...]

compile_exit(signal, entry_reference, exit_spec) -> ExecutionPlan

run_strategy(feed, strategy, protocol) -> RunResult

run_comparator(feed, protocol) -> RunResult

build_daily_panel(execution_traces, calendar) -> DailyPanel

evaluate_gates(run_result, comparator=None) -> GateResult
```

The only ML provision is an immutable event/trace representation that can later be consumed without modifying the execution kernel again.

NB-05: DailyPanel is the primary shared interface for daily statistics, common-calendar alignment, gap-respecting blocks, paired comparisons and Sharpe/PSR/DSR. Discrete TradeTrace and clusters are optional composable inputs for discrete gates. X1/X2 may require lean incremental rebalancing/MTM adapters over the same causal data, cost, funding and daily metrics; no duplicate discrete engine, feature store or trainer. Reuse is an interface design, not a claim that all future behavior is already implemented.

## 6.2 Four mandatory execution-accounting corrections

The relevant implementation is the pinned NumPy replay source (`research/foundation:packages/quant_research/src/quant_research/ml_research/empirical/replay.py`).

| Finding | Current issue | Required correction |
|---|---|---|
| P0-B01 | Staged path passes original quantity into funding after partial TP | Compute funding using the outstanding quantity at each settlement |
| P0-B02 | Interim daily MTM marks original quantity until terminal exit | Retain partial realization, exit fees and funding. Mark remaining quantity only |
| P0-B03 | Funding interval selection mechanically includes terminal timestamps | Apply the event precedence defined in D3 |
| P0-B04 | Calendar rejects an exclusive endpoint equal to the cutoff | Permit `end_ms == cutoff` as metadata while maintaining strict observable-time exclusions |

Fix these at the shared numerical implementation boundary. Do not duplicate execution behavior inside `v2/runner.py`.

Preserve public compatibility for existing numerical helpers and archived exit identities except where an explicitly documented accounting regression is corrected.

### Necessary execution trace

The numerical kernel must retain:

```text
entry reference and fill
initial hard stop
canonical risk distance
ordered fill timestamps, quantities, references and fees
ordered funding cash flows and outstanding quantities
terminal reason and time
ambiguity and occupancy disposition
```

Derive legacy summaries from the trace where needed.

## 6.3 Causal feed

Reuse FeatureStoreReader (`research/foundation:packages/quant_research/src/quant_research/ml_data/feature_store/reader.py`), DataCatalog (`research/foundation:packages/quant_research/src/quant_research/ml_data/readers.py`) and existing normalization and frame derivation.

The feature store supplies the registered causal inputs. The market catalog supplies 5m execution bars, marks, settlements and supporting historical observations.

Preserve the accepted DATA-03 and DATA-04 identities:

| Artifact | Expected SHA-256 |
|---|---|
| Market inventory | `904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe` |
| Feature-store manifest | `bc2a3cc48ed30a8350dce35889cf995f87978bc1ad509b5bc3d90577692dad44` |
| Feature-registry manifest | `bebe0e6f5cf4d0c656f8ddef15d94068db5b3967c57170d236f639dda7a144de` |

Phase 0 validates these contracts through synthetic manifests only. Actual historical input verification occurs under subsequent authorized data access.

Data foundation at pinned DATA-03/04: 65 causal features, 1,119 partitions, 2,815,152 rows, 58 universal and 7 non-BTC cross-asset features. BTC self-benchmark fields are structurally not applicable. HYPE excluded L1–L3. Verify all three manifests before authorized real-row reads, project only registered features, report effective joint coverage.

For ordinary research:

```text
open_ms < close_ms
close_ms <= available_ms
close_ms < HOLDOUT_CUTOFF_MS
available_ms < HOLDOUT_CUTOFF_MS
available_ms <= decision_ms for every signal input
```

Also enforce strict cutoff checks on funding events, marks, entry timestamps, exit timestamps and maximum possible holding horizons.

An exclusive endpoint equal to `1777593600000` is legal. An observation at that timestamp is forbidden.

The last eligible finalized 5m bar closes at `1777593300000`.

Validate exact execution continuity and required advanced-frame availability. Never interpret a missing final execution bar as an ordinary time exit.

NB-02: normalized close_ms = open_ms + width_ms is an exclusive endpoint (not the exchange raw inclusive close timestamp), available_ms >= close_ms. The normalized 2026-04-30 23:55Z–2026-05-01 00:00Z bar is excluded. Last eligible normalized close 23:55Z; 287 eligible 5m bars on final UTC day. Do not mask interior gaps as this expected terminal exclusion.

### LINK correction

The inspected records validator (`research/foundation:packages/quant_research/src/quant_research/records.py`) currently inherits a three-symbol universe.

Introduce a four-symbol supported-research universe for record validation while retaining the existing three-symbol default universe and explicit L1/L2 pool checks.

An authorized LINK simulation must pass validation. An ordinary L1 request for LINK remains rejected.

No production symbols or default CLI selection are changed.

## 6.4 Linear-time daily MTM

For each symbol, track signed outstanding normalized quantity \(Q_s\) and aggregate cash \(C\).

At a fill with signed quantity change \(\Delta q\):

\[
Q_s\leftarrow Q_s+\Delta q
\]

\[
C\leftarrow C-\Delta qP_f-Fee
\]

At funding:

\[
C\leftarrow C+Funding
\]

At each UTC day boundary:

\[
E_d=C_d+\sum_sQ_{s,d}M_{s,d}
\]

\[
x_d=E_d-E_{d-1}
\]

Use the latest eligible closed mark and validate its availability.

Process prior-bar intrabar fills, boundary funding and time exits before the ending-day snapshot. Process new opening events afterward.

For the final DEV date, require all trades to close before the cutoff and use only eligible pre-cutoff observations.

Aggregate the ordered execution trace into daily quantity and cash deltas, calculate cumulative state once, and apply pre-indexed marks.

With bounded fills, funding events, holding periods and symbols, complexity is:

\[
\boxed{O(N_{\mathrm{trades}}+N_{\mathrm{days}})}
\]

Use compensated accumulation where necessary.

Mandatory conservation:

\[
\boxed{\left|\sum_dx_d-\sum_i r_i\right|<10^{-12}R}
\]

This invariant applies per strategy, symbol, scenario and occupied portfolio.

## 6.5 Phase 0 synthetic acceptance matrix

Twelve test groups replace V1's 27-item implementation matrix. Each group may contain parameterized fixtures.

| ID | Test group | Required outcome |
|---|---|---|
| T01 | Foundation compatibility | Existing research regressions pass, protected B2 identities and archived exit hashes remain unchanged |
| T02 | Synthetic dual-source feed | Causal alignment, missingness, stale observations, gap handling and BTC context behave deterministically |
| T03 | Holdout boundary | Exclusive endpoint accepted, cutoff observations and crossing horizons rejected |
| T04 | LINK and geometry | Four instruments, both sides, correct grid rounding, ATR floor and L1 exclusion |
| T05 | Taker timing | Exact +5m entry, structural invalidation, no obsolete band or expiry filtering |
| T06 | Decimal parity | Fixed and staged common-semantics fixtures agree on prices, reasons, timestamps and per-trade net R |
| T07 | Stops and staged exits | Gap-stop precedence, collisions, multiple targets, residual quantity, breakeven and ATR trail visibility |
| T08 | Funding and friction | S1/S2/S5 arithmetic, interior and boundary settlements, reduced quantity after partial exit |
| T09 | Daily MTM | Interim partial realization, midnight handling, full 1,612-date reporting calendar and conservation |
| T10 | Portfolio occupancy | Shared-symbol competition, deterministic conflict resolution, common-calendar masks and equal-risk comparisons |
| T11 | Statistical qualification | Known cluster fixtures, L2WO, bootstrap, frequency tiers, LOSO and Track A/B/transfer decisions |
| T12 | Ledger and synthetic scale | Correct M and K accounting, reproducible P-02-sized synthetic workload and bounded memory |

Acceptance tolerances:

- Tick prices, directions, timestamps and event precedence must agree exactly.
- Per-trade Decimal reference difference must be below `1e-12 R`.
- MTM conservation must be strictly below `1e-12 R`.
- Golden fixtures for behavior unsupported by Decimal must use independently derived expected amounts.

Retain the P-02-equivalent 1,392,765 synthetic 5m-bar benchmark as a performance reference. Avoid machine-specific absolute timing requirements.

Run targeted tests, then the complete research suite through the existing offline verification harness (`research/foundation:scripts/qa/run_offline.sh`), followed by scoped Ruff validation.

### Resource policy

For admitted compute batches:

- `MemAvailable >= 640 MiB`
- `OPENBLAS_NUM_THREADS=1`
- Sequential large-symbol processing
- Bounded bootstrap batches and projected feature columns
- Record elapsed time and peak memory

**Phase 0 acceptance requires all twelve groups passing and zero real strategy trials.**

The accepted original Phase 0 needs independently accepted DRIFT-07/09 patch before T1 study. Targeted synthetic coverage: unequal cluster counts, q0.10 vs q0.20, zero-trade resamples, Track B drawdown support, PANEL reuse, gap segmentation and held-position valuation gap. Write only metrics.py and test_v2_metrics.py for this patch. Preserve original evidence; no engine rewrite.

No ML trainer, CPCV implementation, production adapter, registry integration or live infrastructure work belongs in Phase 0.

---

# 7. D6 — Power-driven Holdout and graduation

## 7.1 L3 portfolio freeze

The Owner freezes one selected portfolio including:

- Selected strategy configurations and horizons.
- Final deterministic or trained overlay artifacts.
- Portfolio weights, exposure caps and conflict policies.
- Entry, exit, funding and friction assumptions.
- Code and input identities.
- Exact temporal interval and evaluation protocol.
- Primary economic criterion.
- Single-use authorization and independent reviewer.

No portfolio selection occurs after the first Holdout exposure.

## 7.2 Statistical power determines the end date

Remove the fixed twelve-month wait.

At portfolio freeze, estimate the long-run volatility of daily net portfolio R using eligible pre-Holdout evidence.

Use the frozen deterministic portfolio history and chronological out-of-fold ML history. Disclose prior base-strategy selection exposure.

Let \(B_{14}\) be overlapping 14-day sums of daily portfolio net R.

\[
\widehat{\sigma}_{LR}
=
\sqrt{\frac{\operatorname{Var}(B_{14})}{14}}
\]

Prospective power defaults:

| Setting | Value |
|---|---:|
| One-sided significance | 10% |
| Target power | 80% |
| Minimum economically meaningful daily effect \(\delta\) | 0.01 portfolio R/day illustrative default; freeze per NB-03 |
| Primary dependence block | 14 days |

Calculate the approximate required sample:

\[
D_{\mathrm{req}}=
\left\lceil
\left(
\frac{(1.28155+0.84162)\widehat{\sigma}_{LR}}
{\delta}
\right)^2
\right\rceil
\]

For transparency, estimate the corresponding minimum detectable effect at the available duration:

\[
MDE_D=\frac{2.12317\,\widehat{\sigma}_{LR}}{\sqrt D}
\]

The following are mathematical illustrations, not measured portfolio volatility.

| Assumed long-run daily volatility | Required days for the proposed effect |
|---:|---:|
| 0.05R | 113 |
| 0.07R | 221 |
| 0.10R | 451 |

The interval from May 1 through November 30, 2026 contains 214 complete UTC dates. Under this approximation, those seven months provide the target power when pre-Holdout long-run volatility is at most approximately 0.0689R/day.

The actual decision cannot be made until the frozen portfolio exists.

### Endpoint rule

Let \(C\) be May 1, 2026 UTC and \(A\) be the first UTC day of the month containing the freeze date.

For the power-driven (uncapped) policy, apply the following endpoint rules:

- If the available complete interval \([C,A)\) satisfies the prospective sample requirement, freeze \(E=A\).
- Otherwise freeze \(E\) as the first complete calendar-month boundary at or after \(C+D_{\mathrm{req}}\).
- If the calculated endpoint lies in the future, wait until the frozen endpoint.
- Do not revise the endpoint based on partial Holdout results.

For the NB-03 duration-budget policy, freeze a whole-UTC-month maximum duration and exact endpoint E no later than that ceiling, using pre-Holdout evidence and the predeclared economic target. If the cap does not supply 80% power, preserve the same primary criterion and explicitly report the lower achieved power and MDE; no implicit extension or post-exposure adjustment. Both policies require a single endpoint and separate authorization.

Before opening L3, validate approximate power through centered 14-day block resampling of pre-Holdout portfolio returns with the registered effect added. Under the power-driven design, if simulated power is below 80%, increase the required sample prospectively to the first whole-month endpoint achieving it. Under the approved NB-03 duration-budget alternative, disclose achieved simulated power and MDE at the capped whole-month duration instead of claiming 80% power.

This approach accommodates sparse swing portfolios and higher-frequency portfolios without imposing the same calendar wait.

NB-03: 0.01R/day is the original illustrative economic assumption, not an immutable target. At portfolio freeze Owner selects a minimum economic effect (including justified annualized Sharpe converted to the same daily-R basis) or practical 7–12 month maximum duration with MDE and simulated power disclosure. Examples above assume delta=0.01. Freeze target, duration policy, exact endpoint and primary criterion from pre-Holdout evidence; never adapt to L3 outcomes.

## 7.3 Single-use materialization and verdict

Reuse the existing feature-store writer (`research/foundation:packages/quant_research/src/quant_research/ml_data/feature_store/writer.py`) under a separately authorized isolated L3 context.

Preserve:

- Exact source periods and causal warmup.
- Registered feature definitions and monthly initialization conventions.
- Existing transformations and frozen coefficients.
- Original portfolio and execution rules.
- An exclusive upper bound \(E\).

The ordinary research adapter continues to reject L3. Phase 0 introduces no general cutoff override.

Perform a synthetic end-to-end rehearsal before opening actual L3 data. Begin real portfolio exposure flat at \(C\).

The primary decision is:

\[
\boxed{
q_{0.10}\left(
\operatorname{mean}_d x_{L3,d}^{S1,*}
\right)>0
}
\]

Use the registered 14-day bootstrap with 10,000 replicates.

Report S2, S5, uncertainty, drawdown, total R, exposure and symbol contributions as secondary evidence.

The first authorized outcome-bearing read consumes the grant, including a partial technical failure. No rerun, re-windowing, zeroing of failed segments or subset promotion is permitted.

A valid nonpositive result closes that portfolio hypothesis. An incomplete consumed examination is inconclusive and permanently exposed.

Use L3_PORTFOLIO_FAIL for valid economic failure; L3_CONSUMED_INCONCLUSIVE for incomplete technical/data examination after exposure. No rerun or hidden access.

## 7.4 Production Feature Parity — Phase 4 only

Defer implementation and machine-registry verification until prospective graduation.

The target remains the production StrategyProtocol (`main:packages/quant_core/src/quant_core/strategy_contracts.py`).

Implement a thin pure-stdlib adapter exposing:

```text
spec() -> StrategySpec

evaluate_cycle(
    eval_input: StrategyEvaluationInput
) -> StrategyEvaluationOutput
```

Declare `DataRequirements`, the exact feature dependencies, cadence, sufficient warmup and certified OI references.

| Family | Graduation requirement |
|---|---|
| F1 | EMA, ATR and normalized trade-count parity |
| F2 | Exact completed Donchian and efficiency calculations |
| F3 | Bounded OI and funding history, certified availability |
| F4 | Long realized-volatility and width-rank windows |
| F5 | Historical mark/index series and distinct settlement carry |
| F6 | Causal BTC alignment and lagged beta |
| ML | Immutable coefficients, preprocessing and causal exit state |

Use at least 80 bars where 60-plus-bar dependencies apply, preserving larger existing production windows. Extend cached history sufficiently for 168/180-bar ranks and recursive indicator initialization.

The inspected production manifest currently specifies 168/96/64-bar frame-dependent warmups. Reproducing the feature writer's initialization and monthly boundaries is necessary for exact numerical parity.

Require:

- Exact clock, readiness, abstention, direction and entry-decision parity.
- Exact instrument grid parity.
- Continuous feature tolerance of `1e-10 + 1e-8 × |reference|`.
- ML output tolerance of `1e-9 R`.
- Exact final sizing and checkpoint decisions.

Verify the authoritative machine registry when graduation is proposed. The research fixture does not confer Runtime eligibility.

No production change is authorized during ordinary research.

### Feature readiness and instrument feasibility

The Charter's historical 65-feature pre-audit is a design input, not a guarantee of present production capability.

| Tier | Count | Readiness and policy |
|---|---:|---|
| A | 47 | Price, volatility, volume/liquidity, regime, non-BTC cross-asset and short-window funding; preserve frame-specific applicability. |
| A-snapshot / B1-series | 2 | mark_index_basis_bps and premium_index_bps: snapshot vs rolling mark/index/premium kline capability. |
| B1 | 10 | Long funding, OI changes/interactions, crowding; bounded causal history/cache extensions may be required. F3/F5 verify publication/history. |
| B2 | 2 | perp_spot_basis_bps, perp_spot_basis_change_6_bps require Spot host; excluded initial F5, later separately registered evidence. |
| C | 4 | top_trader_ls_log_ratio, top_trader_acct_ls_log_ratio, global_ls_log_ratio, taker_ls_vol_log_ratio: no qualifying base dependency; any auxiliary study needs explicit availability and promotion evidence. |

Use full feature-specific history, 168/180 ranks, distinct settlements and recursive/monthly initialization, not universal 80 bars. NB-06: reverify exchange filters at graduation, including qty_step/minQty/minNotional, rounding and protective-order feasibility. Historical reference BTC tick 0.10 / step 0.001 / minNotional 50 USDT; ETH 0.01/0.001/20; SOL 0.0100/0.01/5; LINK 0.001/0.01/20. A 20% tail at hypothetical 50 USDT minimum requires at least 250 USDT nominal total before rounding/price changes; actual tranche must satisfy filters. Verify reduceOnly stop changes, partial fills, outstanding quantity and receipt reconciliation in an authorized sandbox. No live order authority.

## 7.5 L4 pragmatic Forward Shadow

Use a **30-day initial observation period**, extending to 45 days only when required sample support is missing.

Target at least 20 independent actionable shadow signals and require at least 15 completed virtual entry/exit pairs across the frozen portfolio.

Every proposed graduating strategy must contribute matched observations. An unobserved strategy remains individually unverified.

Evaluate three primary questions.

| Dimension | Acceptance |
|---|---|
| Signal and timing parity | Exact causal signal, direction and scheduled execution-slot agreement. All material missing or delayed decisions explained |
| Slippage realism | Average modeled round-trip execution shortfall ≤4 bps, excluding the 10 bps taker fees. Report tail events and size dependence |
| Funding parity | Correct settlement identities, signs and outstanding quantities. Reconstruction discrepancy ≤0.10 bps of outstanding notional per settlement |

Use contemporaneous public-book snapshots and the frozen advisory size assumption.

If sample support remains inadequate after 45 days, deliver `L4_INCONCLUSIVE` with a focused explanation. Avoid automatic indefinite extension.

L4 verifies execution and live-input behavior. Its short-window P&L cannot establish sustained Alpha.

Graduation requires separate Owner approval for eligibility and production integration. Autonomous trading remains disabled.

---

# 8. Risks, assumptions and deferred options

| Risk | V1.1 treatment |
|---|---|
| L1 research exposure | Disclose all variants and K-adjusted DSR. Preserve untouched L3 |
| Thirty-six discovery variants increase selection bias | Complete reporting, one candidate per family, zero-tuning LINK and one portfolio Holdout |
| Low-frequency swing uncertainty | Frequency-sensitive support, blocked confidence intervals and longer-cluster sensitivity |
| F1–F6 may remain economically correlated | Actual occupied portfolio replay and joint drawdown analysis |
| OHLC cannot resolve all intrabar paths | Stop-first accounting and Forward Shadow evidence |
| R normalization can make small absolute costs economically large | Preserve fill-level friction and explicit cost-to-R attribution |
| Partial-exit funding and MTM defects | Correct before any real strategy runs |
| B1 availability may constrain production graduation | Defer bounded transport and cache changes until economic qualification |
| L3 power approximation depends on the hypothetical effect | Freeze the effect prospectively and verify power through pre-cutoff block simulation |
| ML training density may be inadequate | Preserve deterministic C0 or C1 |
| Additional universe, maker execution and new portfolio paradigms | Part II proposals requiring separate Owner decisions |

---

# 9. Execution sequence and integrated long-horizon task design

| Stage | Deliverable | Exit condition |
|---|---|---|
| A-00 | Master design consolidated in V1.3 FULL | Locked single authoritative blueprint (`QA-NEON-R20-BLUEPRINT-V1-3-FULL-20261212-R1`) |
| Phase 0A | Contracts, feed and lightweight ledger | Synthetic input and accounting behavior established |
| Phase 0B | Four execution corrections, exit mapping and MTM | Decimal reference and economic conservation pass |
| Phase 0C | Metrics, clustering, transfer and portfolio occupancy | Twelve synthetic acceptance groups pass |
| Phase 0D | Complete offline regression and scale evidence | Independent QA acceptance |
| Phase 1A | Six mechanism specifications and prospective variants | Coverage and causal readiness established before outcome access |
| Phase 1B | Up to 36 logged discovery configurations plus C3 | Full statistical results and K-adjusted reporting |
| Phase 1C | Shared-calendar portfolio replay and complement assessment | Selected frozen cohort and all rejection dispositions |
| Phase 2 | Zero-tuning LINK | Certified base strategies or documented negative results |
| Phase 3 | Conditional ML-04 and ML-05 | Incremental value against C0/C1 and LINK recheck |
| Phase 4 | Portfolio allocator, power-sized L3, parity and L4 | Separate qualification decision |

A minimum of zero and a planning target of three to five surviving complementary strategies are both legitimate outcomes.

Retain the lean Phase 0 architecture independently of whether the six signals work. The measurement infrastructure is reusable across the research directions below.

---

## 9.1 Integrated T0–T8 packages

These are planning packages, not trial IDs or automatic dispatch authority. Combine design, implementation, tests, authorized empirical analysis and sealed evidence in a long-horizon task; maintain independent acceptance and exposure boundaries. A negative result or absence of candidates may close or shrink downstream tasks.

| Package | Scope and dependency | Suggested execution model (not a mandatory route) |
|---|---|---|
| T0 | Thin Phase 0, four accounting fixes, DRIFT-07/09, synthetic acceptance before outcomes | Astra/Sol Codex high/xhigh |
| T1 | F1–F6, blind audit, C3, 36 L1 variants, gates, overlap and nomination; Stage 1 only audit+C3 until corrected T0 accepted | Astra/Sol Codex high/xhigh |
| T2 | X1 continuous, preserved X1-T2-12V, non-destructive multi-calendar addendum; exact original X1 only if separately registered | Astra/Sol/Neon as suitable |
| T3 | Freeze eligible cohort, zero-tuning LINK transfer and certification; separately register continuous transfer | Sol WEB High/Extra High with authorized remote execution; Codex for major code |
| T4 | DATA-05 PIT universe, X2 residual/carry/crowding; data QA and separate frozen validation cohorts before outcome access | Sol Codex / Neon AGY high |
| T5 | Eligible ML-04/05, CV, CPCV, LINK recheck; X3-A independently if authorized; X3-B after DATA-05 | Neon AGY high or Sol/Astra |
| T6 | ML-06 deterministic portfolio, continuous/discrete risk integration, targeted X4/X5; conditional on evidence | Astra xhigh for complex allocation |
| T7 | Final freeze, power/endpoint, single-use L3; no L3 if no eligible cohort | Sol/Neon cross-family workflow |
| T8 | Feature Parity, L4 shadow, instrument feasibility and graduation; requires L3 and authorization | Sol Codex or suitable model; independent cross-family QA |

T1/T2 can run on disjoint worktrees. T3 follows relevant freeze; T4 PIT preparation may proceed with separate authorization without protected outcomes. T5 need not wait for unrelated lanes. X5 public-book observation may start separately under explicit grant, while economic calibration requires a comparator. X1 → X2 → X5 → X3 → X4 is research-resource preference, not rigid serial dependency. Continue same task in its original thread/worktree if objective/write set unchanged; new hypothesis gets its own identity. Follow existing routing/account balance and resource governance, not a new fixed allocation.

## 9.2 Task contract and independent acceptance

Each downstream task cites relevant sections of this single blueprint and pins its exact revision/hash. Specify objective, variant identity, formulas/units/windows, direction/timing/horizon, risk/cost, comparator arms, statistical estimand/selection, data pool and exposure, accepted base/HEAD, disjoint write set, allowed execution, tests, evidence directory, ledger, failure/inconclusive conditions and reviewer. Record requested vs executed model/effort separately (UNKNOWN if not observable). Pin existing data/code and report actual coverage, commands, tests, resource telemetry, commit and seals. Missing feature semantics are not permission to invent substitutes. Intentional changes require prospective registration before outcomes.

Independent QA verifies blueprint → prompt → code → evidence, including feature identity/unit/formula, direction/timing/horizon, risk/cost, statistical estimand/selection and data availability/exposure. Worker self-tests do not confer independent acceptance. Distinguish ACCEPTED_OFFLINE, L1 eligibility, L2 transfer, L3 economic pass, L4 execution consistency and runtime authority. No additional defensive framework.

## 9.3 Active-work reconciliation dependency

T1 reconciles DRIFT-03/04/06/13 and DRIFT-11/12, preserves SOL funding cadence fix, refreshes blind audit and completes C3. Do not run study/ledger on stale metrics. After independent DRIFT-07/09 QA and authorized foundation integration, rebase and run full 36-variant study; reuse C3 raw paths and recompute derived metrics. Keep T0 patch and T2 addendum acceptance separate from original accepted baselines. Preserve T2 original experimental identity (§11.4). Current task status belongs in project state/evidence, not inferred from this blueprint.

---

# Part II — Strategic expansion design (approved direction; prospective hypotheses)

## Beyond the Charter — Increasing the probability of genuine net-of-cost Alpha

**Status** STRATEGIC_DIRECTION_APPROVED / INDIVIDUAL_TASK_AND_EXPOSURE_GRANTS_REQUIRED

Preserve the original detailed proposals. Approved future automated-execution premise and X1 → X2 → X5 → X3 → X4 priority govern planning, not measured Alpha or automatic parameter lock. Individual tasks require registered hypotheses and authorized data/exposure. No new trial or real order permission.

The proposals are research hypotheses based on the documented 1.0 experience and market-mechanism reasoning. Their expected relative value has not been empirically established in QUANT. No new external market observations were used.

---

# 10. Structural diagnosis

## 10.1 My central conclusion

The largest remaining opportunity is to change the **research problem itself**.

Research 1.0 concentrated substantial effort on answering a difficult question:

> Given a small set of highly related perpetual markets, can historical bar-based information identify a sufficiently profitable directional entry that survives two aggressive executions and a predefined exit?

That question remains worth investigating. I would allocate a materially greater share of future research to three alternative questions.

1. Which assets deserve incremental exposure relative to the rest of the market?
2. Which existing exposures are worth retaining after accounting for the cost of changing them?
3. When does the risk of maintaining a position exceed its expected incremental return?

The first is cross-sectional. The second is portfolio-native. The third is a conditional risk-forecasting problem.

All three can exploit information that a binary entry classifier discards.

## 10.2 The 13 bps economic hurdle

A fixed 13 bps round trip is a substantial hurdle when measured in units of initial risk.

Ignoring funding and small fill-notional differences:

\[
Cost_R\approx\frac{13}{StopDistance_{\mathrm{bps}}}
\]

| Initial stop | S1 friction | S2 friction | Gross movement needed for +0.05R net under S1 |
|---:|---:|---:|---:|
| 60 bps | 0.217R | 0.325R | 16 bps |
| 120 bps | 0.108R | 0.163R | 19 bps |
| 200 bps | 0.065R | 0.098R | 23 bps |
| 400 bps | 0.033R | 0.049R | 33 bps |
| 600 bps | 0.022R | 0.033R | 43 bps |

A 120 bps risk distance requires approximately +0.158R gross expectancy to clear a +0.05R S1 net hurdle.

For an idealized +2R/−1R binary payoff, with no funding or time exits:

\[
E[R_{\mathrm{net}}]\approx3p-1-0.1083
\]

The required win probability for +0.05R net is approximately 38.6%, against 33.3% gross breakeven without friction.

Actual time exits, unfavorable gaps, adverse funding and partial profit-taking change this relationship.

The important implication is that a small apparent predictive advantage can be entirely consumed by turnover.

Widening stops mechanically cannot solve this problem. It reduces friction expressed in R while also changing the economic target, position size, holding distribution and probability of reaching that target.

**The research opportunity is to obtain more predicted movement per unit of turnover.**

## 10.3 Why conventional 1h directional discovery struggles

### A. The effective universe contains substantial shared exposure

BTC, ETH and SOL generate three price histories, but they frequently share broad market drivers.

Many apparent discoveries can represent an indirect forecast of the same market-wide directional impulse.

This weakens:

- Independent evidence from LOSO.
- Apparent cross-symbol sample size.
- Portfolio diversification.
- The value of training more sophisticated models on the same event set.

The P-01 effective-dimensionality result reinforces this concern. Sixty-five nominal features produced only approximately twelve to thirteen major statistical dimensions in the audited feature sets.

Adding another collection of price transformations is unlikely to multiply the available independent information.

### B. Trigger-based sampling often selects the expensive portion of the move

A breakout rule observes a displacement and then enters after the displacement becomes visible.

An order-flow confirmation rule may add evidence by requiring continued aggressive participation. It can also delay entry precisely when execution becomes expensive and the immediate impulse approaches exhaustion.

The relevant estimand is:

\[
E[\text{remaining movement after actionable entry}]
\]

The size of the preceding move only matters insofar as it predicts that remaining movement.

### C. Barrier geometry can destroy the original hypothesis

A slow-moving 4h basis imbalance may require several days to normalize. A 24H barrier model forces the experiment to measure a different effect.

A trend strategy with positively skewed returns can lose much of its expected value when a fixed target truncates large winners.

A mean-reversion strategy can lose its structural advantage when held beyond the expected normalization window.

The optimal research representation differs across these mechanisms.

### D. Sparse event labels waste useful information

A filtered strategy may generate 150 trades during several years. Those trades provide a small supervised training dataset.

The same market history offers tens of thousands of regularly sampled observations for:

- Future volatility.
- Downside excursion.
- Relative strength.
- Conditional funding persistence.
- Expected transaction cost.
- Cross-asset dispersion.

These observations remain dependent, but they permit more efficient estimation of conditional market behavior.

### E. Research 1.0 shows that good-looking P&L is insufficient

The historical records illustrate several different problems.

- #25 had negative directional carry economics.
- #29 produced positive but insufficient expectancy and poor outlier robustness.
- #30 failed to establish incremental value from the flow confirmation.
- #31 identified a potentially useful mechanism with material uncertainty.
- #32 showed positive economic performance but failed an inflexible temporal gate.
- #33 improved the base comparator yet did not convincingly beat its deterministic alternative.
- #34 failed incremental and robustness requirements.

This evidence supports changing the research architecture. It does not establish that the markets contain no accessible Alpha.

---

# 11. Proposal X1 — Continuous exposure and turnover-aware trend portfolios

**Highest-priority low-cost architectural experiment.**

## 11.1 Replace repeated trade episodes with target exposure

A continuous strategy maintains a desired signed exposure rather than deciding independently whether to open another complete position.

For each instrument \(i\), calculate normalized momentum forecasts at three horizons:

\[
f_{i,h,t}=
\operatorname{clip}
\left(
\frac{\log(P_{i,t}/P_{i,t-h})}
{\widehat{\sigma}_{i,t}\sqrt h},
-2,2
\right)
\]

Use initial horizons of 2, 7 and 28 calendar days.

Combine them:

\[
f_{i,t}=\frac{f_{i,2,t}+f_{i,7,t}+f_{i,28,t}}{3}
\]

Convert the forecast to a desired volatility-scaled position:

\[
w^*_{i,t}\propto
\frac{\tanh(f_{i,t})}{\max(\widehat{\sigma}_{i,t},\sigma_{\min})}
\]

Normalize to the portfolio risk budget.

Evaluate on 4h or daily completed bars, while retaining 5m execution and funding accounting.

### Trade only the change

\[
\Delta w_{i,t}=w^*_{i,t}-w_{i,t-1}
\]

Cost is charged on actual changed notional:

\[
Cost_t=0.00065\sum_i|\Delta w_{i,t}|
\]

under the S1 one-way model.

Repeated forecasts favoring the same position incur no new round-trip cost when exposure remains unchanged.

Introduce one fixed turnover buffer. Execute a change only when its magnitude exceeds 20% of the strategy's nominal maximum per-asset allocation.

A full sign reversal naturally incurs two one-way execution costs.

## 11.2 Why this could improve discovery

This architecture:

- Preserves exposure through sustained trends.
- Reduces unnecessary exit/re-entry cycles.
- Allows a weakening forecast to reduce risk gradually.
- Captures occasional large directional moves.
- Makes turnover an explicit economic variable.
- Removes much of the arbitrary TP/SL timing problem.

Retain a separately modeled catastrophic risk limit. Avoid using that protection as the primary source of strategy timing.

Longer horizons dilute turnover costs when gross expected moves grow faster than cumulative execution and funding costs. Funding remains a potentially material countervailing expense.

## 11.3 Minimum experiment

Compare three fixed policies on the same permitted history:

1. Equal-risk buy-and-hold directional exposure as a descriptive market-beta reference.
2. Continuous time-series momentum with daily rebalancing.
3. The same signal with a 20% turnover buffer.

Use a common ex-ante risk budget and actual turnover.

The primary comparison should be risk-matched net portfolio performance after financing, accompanied by market-beta attribution and drawdown.

Reject the claim of incremental Alpha if performance comes entirely from sustained net-long exposure during favorable market periods.

**Authorization:** continuous target-position research is an approved strategic direction; each experiment and new exposure still requires its task-level grant.

---

## 11.4 X1-T2-12V preserved identity and non-destructive comparison contract

Original L1 study at 1e69284ee5b863ed9d5714d0b617e5712e241d84 (QA-NEON-R20-W2-T2-X1-CONTINUOUS-20261212-R1) is X1-T2-12V, not exact §11.1. It contains 3 mechanisms × 2 cadences (4h, daily) × 2 buffers (0, 20%) = 12 variants, plus B_EW_LONG and B_BTC_LONG, S1/S2/S5. It uses relative leg buffer 0.20 × max(abs(current), abs(target), 0.05), transform tanh(z/1.5) rather than per-horizon clip[-2,2] then tanh(f), and adds Beta-neutral and 75/25 trend/carry arms. The buffered-B hedge override remains a disclosed deviation. Its 1R = 1% target daily volatility is not discrete initial-stop risk. Preserve original source, ledger, result files and all deviations. Reproduce using immutable source/task/evidence; a test of exact §11.1 requires separate prospective registration.

For historical reproducibility, accepted 1e69284 uses a common 4h signal grid for both execution cadences: 28 days (168 four-hour returns) rolling sample volatility scaled by sqrt(6), floored at 0.01 daily; 28-day rolling BTC beta with BTC beta fixed to 1; z = mean(log-return over 2/7/28 days divided by sqrt(h)) / sigma; trend = tanh(z/1.5); scale = 0.01 / sigma / 3. A target = trend × scale. B projects trend off the vector beta × scale, divides by max(1, mean(abs(projected trend))) and multiplies by scale. C uses 0.75 × trend + 0.25 × (1 − 2 × Q180(mark_index_basis_bps)), multiplied by scale. EW = scale on each symbol; BTC = 3 × scale_BTC, other legs zero. These are inspected historical signals.py definitions, not new original-X1 defaults; exact engine timing/occupancy/hedge overrides remain part of the immutable experiment identity.

Approved non-destructive addendum: original engine and pinned L1, no parameter tuning, new variant, ledger mutation or M increment. Evaluate all 14 books in S1/S2/S5 on native calendars, exact variant/passive and buffer/no-buffer intersections, and global intersection. Verify original global outputs within 1e-12 using original metric/quantile conventions before comparing new segmented and q0.10 results. Report native dates, excluded economics, net/mean R, daily and annualized realized vol, Sharpe, PSR, DSR with actual exploration count and stated dispersion calendar, MDD/Calmar, 80% and 95% intervals, regime and LOSO, intercept/beta/R², 14-lag Bartlett HAC t-stat and beta-stripped bounds, paired mean/MDD/Calmar differences, turnover/fees/funding. q0.20 is legacy traceability. Ex-post rescaling to 1% realized daily vol is conditional diagnostic, not a tradable causal sizing policy. Absolute R/cost/MDD across paradigms require common economic risk conversion.

QA-T2-NB-01: global 1,518-day intersection excluded 62 from 1,580 A/passive days. Original native S1 total R X1_A_4h_20 / B_EW_LONG / B_BTC_LONG = 37.19 / 30.03 / 43.07, global = 35.69 / 16.43 / 30.10. Non-destructive multi-calendar addendum delivery and independent QA disposition are tracked in ACTIVE_QUEUE and PROJECT_STATE; do not force all C paths to 1,518 days when native cadence validity differs (e.g., daily vs 4h). Positive economics/lower observed risk warrant investigation, not sustained Alpha certification.

---

# 12. Proposal X2 — A liquid 15–30 instrument perpetual cross-section

**Highest-priority expansion of the information opportunity set.**

## 12.1 Why the universe matters

A larger investable universe makes it possible to ask which instruments are relatively strong, expensive, crowded, fragile or underreacting at the same instant.

A three-symbol universe offers limited dispersion and weak ranking breadth.

A liquid 15–30 instrument universe supports:

- Cross-sectional momentum.
- Cross-sectional reversal.
- Relative funding carry.
- Residual momentum after broad market adjustment.
- Dispersion-conditioned positioning.
- Market-neutral long/short portfolios.

The number of symbols does not directly equal the number of independent observations. Inference must continue to cluster and resample by calendar date.

## 12.2 Point-in-time universe construction

Reconstitute monthly using only prior observations.

A practical initial specification would:

1. Include USD-M perpetuals with at least 180 days of observable history.
2. Require sufficient historical mark, funding and price coverage.
3. Rank eligible instruments by trailing 30-day median daily quote volume.
4. Select the highest-ranked 20.
5. Retain historical listings and delistings in the research inventory.
6. Update membership using information available before the reconstitution date.

DATA-05 must preserve point-in-time trading eligibility, quote-volume ranking, coverage, mark/index, and historical funding cadence transitions (8h/4h/2h/1h as actually declared or causally established). Distinguish missing events from changed cadence. Freeze memberships/exclusions and independent validation cohorts before relevant outcomes. No survivor list, assumed constant cadence, or implicit LINK/L3 exposure.

Avoid constructing the historical universe from today's surviving symbols. Doing so would introduce survivorship and selection bias.

Reserve additional instruments or cohorts for prospective cross-asset validation before inspecting their outcomes.

The current LINK examination and L3 Holdout must remain isolated.

## 12.3 Three initial economic signals

### X2-A — Residual momentum

Estimate lagged asset beta against a broad, point-in-time crypto market factor.

\[
\epsilon_{i,t}=r_{i,t}-\widehat\beta_{i,t-1}r_{M,t}
\]

Construct seven-day and 28-day cumulative residual movement, scaled by trailing residual volatility.

Skip the most recent 24 hours in one preregistered medium-horizon version to test whether the portfolio benefits from avoiding very recent micro-reversal.

Rank the cross-section daily.

Long the strongest quartile and short the weakest quartile under matched risk budgets.

### X2-B — Relative funding premium

Forecast the next 24–72H effective financing cost from previously available settlement rates, settlement intervals and basis information.

Rank instruments by expected relative carry after accounting for:

- Funding persistence.
- Volatility.
- Basis normalization risk.
- Market-beta exposure.
- Turnover.

A positive funding rate by itself is insufficient evidence that short exposure will be profitable. The economic experiment must account for simultaneous adverse price movement.

### X2-C — Crowding-adjusted momentum

Combine residual momentum with a penalty for extreme leverage and funding pressure.

A simple initial score is:

\[
Score_i=
Rank(MomentumResidual_i)
-0.5\,Rank(Crowding_i)
\]

Use the crowding penalty in a direction-aware form so that heavily crowded longs and heavily crowded shorts receive the corresponding adverse penalty.

Preregister equal-weight and crowding-adjusted variants. Retain a plain residual-momentum comparator.

## 12.4 Portfolio structure

Start with:

- Daily rebalance.
- Long top quartile and short bottom quartile.
- Inverse-volatility weights inside each side.
- Equal gross long and short budgets.
- Per-asset exposure cap of 15% of gross portfolio exposure.
- Turnover buffer.
- Explicit realized funding and commission.
- Estimated broad-market beta reported daily.

For a beta-neutral extension, solve for feasible weights satisfying target beta and net-directional constraints under the same risk budget.

Report both sides separately.

A portfolio can lose money despite correctly ranking assets if the realized dispersion is smaller than its execution and financing costs.

**Authorization:** the PIT cross-sectional direction is approved for planning; DATA-05 acquisition, universe/validation freeze and economic experiments need their separate grants.

---

# 13. Proposal X3 — ML for risk, volatility, funding and conditional exposure

**My preferred first substantial ML investment.**

A local system can benefit from forecasting economically important quantities without requiring a reliable prediction of the sign of the next return.

## 13.1 Volatility and downside-risk forecasting

Predict future realized variance:

\[
RV_{t,t+h}=\sum_{j=1}^{h}r_{t+j}^2
\]

Start with 24H and 72H horizons.

Use:

- Recent realized variance at several horizons.
- Downside semivariance.
- Volatility-of-volatility.
- High-low ranges.
- Cross-asset dispersion.
- OI expansion.
- Funding and basis pressure.
- Session and settlement position.

Compare:

1. Historical rolling volatility.
2. EWMA.
3. A heterogeneous autoregressive volatility model.
4. Regularized Ridge on log realized variance.
5. Shallow gradient-boosted trees only after simpler models establish a useful baseline.

Use QLIKE or equivalent variance-forecast loss for model diagnostics.

Then evaluate the economic result of replacing deterministic volatility scaling with the model forecast at the same target portfolio risk.

A better variance forecast is useful only if it improves realized portfolio behavior after transaction costs.

### Tail-risk extension

Predict a conditional downside quantity such as:

\[
P(MAE_{24h}>1.5\widehat{\sigma}_t\mid X_t)
\]

or a lower conditional return quantile.

Use the forecast to reduce exposure, restrict additional entries or distinguish ordinary pullbacks from dislocation risk.

This preserves a signal's native direction while allowing the risk model to contribute independently.

## 13.2 Funding persistence and adverse carry

Predict:

- Cumulative funding paid over the intended holding horizon.
- Probability of an unusually adverse settlement.
- Probability that a basis dislocation normalizes before the expected financing cost becomes excessive.

The natural forecasting unit is a distinct funding event or a prospective holding interval.

For a candidate position:

\[
ExpectedNetValue=
ExpectedPriceMove-
ExpectedExecutionCost-
ExpectedFundingCost
\]

This enables a financing-aware admission or sizing decision.

Train on regularly sampled settlement histories rather than waiting for a small number of strategy triggers.

## 13.3 Cross-sectional ranking ML

With an expanded universe, define the target as forward risk-normalized residual return:

\[
Y_{i,t}=
\frac{r_{i,t:t+h}-\widehat\beta_{i,t}r_{M,t:t+h}}
{\widehat\sigma_{i,t}}
\]

Use 3–10 day horizons.

Features can include:

- Multi-horizon residual momentum.
- Relative carry and basis.
- OI velocity.
- Realized volatility acceleration.
- Liquidity changes.
- Cross-sectional crowding and dispersion.
- Relative taker imbalance.

Start with 8–15 well-separated inputs, regularized Ridge and a shallow tree comparator.

Evaluate date-by-date rank information coefficient, top-minus-bottom portfolio spread, net turnover-adjusted return and drawdown.

Split data by calendar time. An entire timestamp's cross-section belongs to one fold.

Never distribute different instruments from the same future return window randomly across training and validation.

## 13.4 Direct portfolio sizing

A later extension could use a regularized expected-return and covariance model to choose exposure changes directly:

\[
\max_w
\left[
\widehat\mu_t^\top w
-\frac{\lambda}{2}w^\top\widehat\Sigma_t w
-\sum_i c_i|w_i-w_{i,t-1}|
-\gamma\|w\|_2^2
\right]
\]

Subject to:

- Gross exposure limit.
- Net exposure limit.
- Per-asset cap.
- Liquidity constraints.
- Broad-market beta constraint.

The turnover penalty creates an explicit economic reason to leave small forecast changes untraded.

A small convex optimizer for 15–30 instruments is a plausible local research workload. Begin with fixed shrinkage and deterministic costs before introducing adaptive hyperparameters.

**Authorization:** independent native ML and auxiliary unconditional risk/funding research are preserved under X3; each empirical task requires its own grant and economic promotion evidence.

---

# 14. Proposal X4 — Event-time and derivatives microstructure information

The existing feature store has substantial coverage of price transformations. I would prioritize genuinely different information sources before adding further oscillators.

## 14.1 Ranked candidate information sources

| Information source | Potential incremental value | Engineering effort | Primary risk |
|---|---|---|---|
| Funding settlement clock and prior carry persistence | High | Low | Accidentally using the eventual settlement rate |
| Cross-sectional dispersion and breadth | High | Medium | Requires point-in-time expanded instruments |
| OI velocity conditional on price and aggressive flow | High | Low–Medium | Publication lag and incomplete historical availability |
| Mark/index basis dynamics and premium persistence | Medium–High | Medium | Historical/live route differences |
| Session and day-of-week conditional volatility | Medium | Low | Calendar mining |
| Liquidation-pressure proxies | Medium | Medium | Proxy ambiguity and event selection |
| Actual order-book imbalance and depth | Potentially high | High | Acquisition, latency and historical replay limitations |
| Dated-futures/perpetual term structure | Potentially useful | High | Additional products, instrument mapping and roll treatment |

These rankings express research priorities. They are not verified claims of predictive profitability.

## 14.2 Funding-clock research

Create event-time features relative to the next causally known scheduled settlement:

- Minutes to settlement.
- Minutes since settlement.
- Cumulative basis change during the preceding 30, 60 and 180 minutes.
- OI acceleration into the event.
- Aggressive-flow imbalance before settlement.
- Reversal speed after settlement.
- Expected funding based exclusively on information already visible.

A concrete hypothesis is that crowded positioning may change around settlement boundaries in ways that ordinary 1h bars obscure.

Use matched controls at equivalent times on other days and comparable volatility states.

For event-time research, require credible historical schedule reconstruction. Do not assume that every historical instrument always settled on a fixed eight-hour cycle.

## 14.3 OI and liquidation-pressure proxies

Build a causal classification of price/OI behavior.

| Price | OI | Candidate interpretation |
|---|---|---|
| Rising | Rising | Leveraged position expansion |
| Rising | Falling | Possible short covering |
| Falling | Rising | Possible short accumulation |
| Falling | Falling | Possible long liquidation or deleveraging |

These are hypotheses about positioning. OHLC and OI alone cannot uniquely identify trade motivation.

Combine the state with:

- OI change relative to its recent distribution.
- Aggressive-flow imbalance.
- Price displacement per unit of OI change.
- Post-shock OI stabilization.
- Mark/index divergence.

The more interesting experiment may be the distinction between a leverage expansion and a leverage contraction producing otherwise similar price movement.

## 14.4 Session effects

Represent time using a small predetermined set of UTC session indicators and cyclic time-of-day features.

Use session information initially for:

- Volatility forecasting.
- Execution-cost prediction.
- Expected liquidity.
- Return-dispersion forecasting.
- Risk-budget adaptation.

Avoid searching every possible hour for a standalone directional effect. Calendar mining can consume the entire exploration budget without establishing a convincing mechanism.

**Authorization:** X4 is a strategic reserve; new features or public-data extensions require a bounded task and explicit causal availability contract.

---

# 15. Proposal X5 — Execution Alpha and realistic maker-entry research

Maker execution could be particularly relevant to F2 and some F3-style ideas. It also carries the greatest risk of producing fictitious historical profitability.

## 15.1 Maximum mechanical opportunity

Using the proposed fee assumptions:

| Execution model | Entry | Exit | Nominal cost before additional selection effects |
|---|---:|---:|---:|
| Taker / taker | 5 + 1.5 bps | 5 + 1.5 bps | 13.0 bps |
| Maker / taker | 2 bps | 5 + 1.5 bps | 8.5 bps |
| Maker / maker | 2 bps | 2 bps | 4.0 bps |

At a 120 bps risk distance, the nominal saving from a maker entry and taker exit is:

\[
\frac{4.5}{120}=0.0375R
\]

A strategy producing +0.02R under aggressive execution might therefore warrant further study.

That 0.0375R is a mechanical upper estimate under the stated simplified assumptions. Passive fill probability, queue priority, adverse selection, latency and opportunity loss can consume or exceed it.

## 15.2 Appropriate mechanisms

Prioritize passive-entry research for:

- Range-edge reversion.
- Post-liquidation stabilization.
- Gradual portfolio rebalancing.
- Patient relative-value accumulation.

Treat impulse breakouts and fast directional releases cautiously. Missing the favorable continuation can cost more than the saved fee.

## 15.3 Honest fill modeling

The first implementation should compare three models.

### Model A — Taker reference

Immediate known-actionable execution with the existing S1 model.

### Model B — Conservative passive approximation

Place a virtual limit at the observable same-side quote after the decision and modeled latency.

Require price penetration beyond the limit and sufficient subsequent traded activity. A candle merely touching the limit does not establish a fill.

Cancel after a fixed registered waiting interval.

### Model C — Observed queue-aware replay

Use time-ordered public depth and aggressive-trade observations, with:

- A conservative initial queue-ahead estimate.
- Explicit latency.
- Partial fills.
- Queue depletion.
- Missed opportunities.
- Expiration and cancellation.
- Separate realized execution costs.
- Adverse price movement following passive fills.

Calibrate the approximation against prospective public-book observation where the data permits it.

Separately authorized public L1/L2 order-book and aggregate-trade shadow acquisition is not authorization to read the research L2 or L3 pools. Preserve time ordering, latency, gaps, queue-ahead uncertainty, missed and partial opportunities. Public data cannot prove exact hypothetical queue priority; use conservative estimates with uncertainty. Keep S1 taker reference and separately labeled passive sensitivity; no real orders.

Any historical bar-only implementation remains a sensitivity model until independently supported by richer evidence.

## 15.4 Measure opportunity cost directly

For an opportunity, let \(p_f\) denote the probability of passive execution.

\[
EV_{\mathrm{passive}}=
p_f E[R_{\mathrm{filled}}]
+(1-p_f)E[R_{\mathrm{unfilled}}]
\]

For a pure cancel-on-miss policy, the unfilled trade contributes zero portfolio P&L. Measure the missed taker opportunity separately.

Evaluate:

- Fill rate.
- Conditional return after filling.
- Conditional return of missed orders.
- Spread and fee savings.
- Adverse selection over 1m, 5m and 30m.
- Incremental net portfolio R per day.
- Tail losses and unfilled protective-exit risk.

A high conditional return per filled trade is insufficient. The time-synchronized portfolio must improve over its taker comparator.

Keep protective exits aggressive in the initial experiment.

**Authorization:** separate passive-execution research and bounded public microstructure collection require a task-level grant. No order-submission authority follows.

---

# 16. Ranked high-ROI research proposals

Qualitative judgments of research promise and cost under the approved X1 → X2 → X5 → X3 → X4 priority. Not measured hit-rate, mandatory budget or serial execution queue.

| Rank | Proposal | Expected lift in Alpha discovery probability | Local engineering cost | Required Owner amendment | Recommended placement |
|---:|---|---|---|---|---|
| **1** | **X1 — Continuous multi-horizon positioning and turnover control** | Very high relative priority | Low–Medium | Permit target-position research and turnover-based accounting | Parallel Track X probe. Potential replacement for part of Phase 1 trend discovery |
| **2** | **X2 — Point-in-time 20-perp cross-sectional residual momentum and carry** | Very high structural potential | Medium–High | Expand research universe, authorize data foundation and portfolio-native validation | Parallel Track X foundation. Potential main research direction after evidence |
| **3** | **X5 — Passive execution with adverse-selection measurement** | Potentially high for selected mechanisms | High | Permit microstructure observation and realistic passive-fill simulation | Separate execution study after identifying a near-profitable taker strategy |
| **4** | **X3 — Volatility, tail-risk and funding ML** | High for risk-adjusted performance. Moderate for standalone directional Alpha | Low–Medium | Allow unconditional auxiliary forecasting before discrete base certification | Parallel ML probe. Potential replacement for the first portion of ML-04 |
| **5** | **X4 — Funding-clock, OI-velocity and event-time information** | Medium–High | Low–Medium | Permit additional causal derived inputs and any necessary public-source qualification | Parallel low-cost feature investigation, especially for F3/F5 |

## 16.1 Why X1 ranks ahead of X2

X2 probably offers the largest eventual expansion of the independent opportunity set.

X1 is the better immediate investment because it can test a fundamentally different economic representation using the existing causal price, mark and funding foundation once authorized.

It directly addresses:

- Excessive turnover.
- Arbitrary time exits.
- Premature truncation of convex winners.
- Repeated exposure to the same trend.
- The mismatch between forecast persistence and discrete trade duration.

Its failure would also be informative. If simple medium-horizon continuous positioning cannot produce useful incremental performance after costs, that strengthens the case for investing in broader instruments and genuinely new information.

## 16.2 Recommended alternative research allocation

The original Astra allocation below is historical design context only, not an approved dispatch or resource quota. Use evidence-driven allocation and the priority above.

| Research direction | Share of substantive research effort |
|---|---:|
| Charter F1–F6 mechanism discovery | 30% |
| X1 continuous exposure and turnover-aware portfolios | 25% |
| X2 expanded-universe cross-sectional foundation | 25% |
| X3 risk and funding forecasting | 15% |
| X4/X5 preliminary feasibility | 5% |

These are research-effort priorities, not a dispatch schedule or capital allocation.

I would retain the lean Phase 0 measurement engine in every scenario. Its accounting corrections, causal feed, daily marked returns and statistical measurements remain useful across all five proposals.

---

# 17. Final architectural recommendation

Preserve the finalized Charter and separately authorized Track X direction:

**Continue separately registered Track X investigation of continuous exposure, multi-day trend persistence and turnover-aware portfolio management using the authorized pre-cutoff foundation.** X1-T2-12V is distinct from the original §11.1 hypothesis; no automatic new run.

The first proposed comparison would be deliberately small:

- Existing discrete trend representation.
- Continuous time-series momentum.
- Continuous momentum with turnover control.
- Continuous momentum with deterministic volatility targeting.

Use common risk, common funding, actual changed-notional costs, the existing calendar and no LINK or Holdout exposure during discovery.

If that representation establishes useful economics, extend it prospectively into a point-in-time liquid cross-section. If it fails, prioritize the expanded universe and additional information sources before spending more research budget on increasingly elaborate classifiers.

My strongest judgment is that **QUANT's probability of finding durable net-of-cost Alpha will improve more through better opportunity selection, longer-lived exposure, broader relative-value information and lower unnecessary turnover than through increasing model complexity on the existing sparse trade labels.**

That is a research hypothesis worth testing independently. It does not establish that any proposed strategy will be profitable.

---

## 18. Consolidation provenance and traceability

| Amendment / finding | Controlling sections |
|---|---|
| NB-01 risk basis | §§2.1, 2.5, 4, 11.4 |
| NB-02 terminal normalized bar | §6.3 |
| NB-03 power and duration | §7.2 |
| NB-04 actionable latency | §§4.2, 7 |
| NB-05 DailyPanel reuse | §§2.4, 6.1 |
| NB-06 order feasibility | §7.4 |
| ADV-01 F3 blind audit | §3.4 |
| DRIFT-01/02/03/04/05/13 | §§3.1–3.7 |
| DRIFT-06/07/08/09/10/11/12 | §§2.2–2.8 |
| DRIFT-14/15/16/17 | §§3.9, 4 |
| DRIFT-18..29 | §5 |
| DRIFT-30..32 | §6 |
| DRIFT-33..39 | §7 |
| DRIFT-40..43 | §§11.1–11.4 |
| DRIFT-44..45 | §12 |
| DRIFT-46 | §13 |
| DRIFT-47 | §14 |
| DRIFT-48 | §15 |
| Integrated task planning | §9 |
| Open prospective choices | §§2.6, 5.2, 5.6, 7.2 |

Historical versions remain immutable provenance. No intentionally retired V1.0 requirement is reintroduced. T0–T8 packaging and explanatory clarifications are planning recommendations, not new experimental authorization. The permanent specification is complete, but actual implementation conformance requires independent evidence. Locked after independent opposite-family review (`QA-NEON-R20-BLUEPRINT-V1-3-FULL-20261212-R1`) and Owner confirmation; no change to in-flight tasks.

M_2.0=0 at source snapshot; M_global=34 ARCHIVED_READ_ONLY; HOLDOUT=LOCKED; B2=FROZEN; TRADE_MODE=DISABLED.
