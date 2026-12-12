> ARCHIVED HISTORICAL DOCUMENT — Lossless verbatim archive of Astra V1.0 (`BLUEPRINT-QUANT-R20-A00-ASTRA63-V1`). Superseded by [V1.1 Full](STRATEGY_RESEARCH_2_0_BLUEPRINT_V1_1_FULL.md) and consolidated into the single controlling [V1.3 FULL Blueprint](https://github.com/EXASHXE/btc-quant-agent-public/blob/f5f79dfd984e88fb3035360c9da31e4480639e02/docs/project/STRATEGY_RESEARCH_2_0_BLUEPRINT.md). Retained for provenance and diff traceability only; not current policy, status, or execution authorization.

<!--
ARCHIVE PROVENANCE: Lossless verbatim text of Astra V1.0 (BLUEPRINT-QUANT-R20-A00-ASTRA63-V1).
Raw T3 export SHA-256: f5dfeb0e84bb21290538903a2e92747af271b6172808ee62f72d6948b29e3534
Normalization applied for public docs policy (AUTHORITY_AND_BOUNDARIES.md §7): ONLY host-specific
absolute path prefixes in Markdown links were converted to repo-relative / branch-qualified references.
Zero edits to any mathematical formula, feature name, parameter, statistical rule, or proposal.
Controlling status: HISTORICAL_ARCHIVED_ONLY — superseded by V1.1 + Explicitly Approved V1.2 Amendments.
-->

# A-00 — QUANT Strategy Research 2.0 Master Blueprint

**Document ID** `BLUEPRINT-QUANT-R20-A00-ASTRA63-V1`  
**Task** `A-00` · Strategy Research 2.0 Master Architecture  
**Accountable Controller** Sol WEB — Strategy Research  
**Independent reviewer** Gemini 4 Neon WEB — pending separate review  
**Executor** GPT-6.3 Astra · `xhigh` · Codex harness  
**Disposition** `WORKER_DELIVERED / PROPOSED_FOR_INDEPENDENT_QA`  
**Resource class** R5 Light · read-only planning and static inspection

`NO_TASK_DISPATCH` · `NO_NEW_TRIAL_APPLIED` · `HOLDOUT=LOCKED` · `B2=FROZEN` · `S9=DEFAULT_OFF` · `F2-B=CLOSED` · `TRADE_MODE=DISABLED`

---

# 1. Executive architectural decisions

Research 2.0 should concentrate its complexity in three places. These are causal data alignment, consistent execution accounting, and honest statistical validation. The existing research foundation already supplies most of the computational machinery.

Phase 0 should establish one trustworthy measurement system. Phase 1 should determine whether any of the six proposed economic mechanisms deserve further investigation. ML remains conditional on demonstrable base-strategy quality.

The objective of three to five complementary strategies remains a planning aspiration. **Zero surviving strategies is an acceptable scientific outcome.**

## 1.1 D1–D6 decision table

| Domain | Architectural ruling proposed for lock |
|---|---|
| **D1 — Statistical qualification** | Track A requires 100 independent 48H clusters, maximum marked drawdown of 20R, positive 80% bootstrap lower bound and complete robustness gates. Track B requires 80 clusters, maximum marked drawdown of 15R and measurable portfolio improvement. LINK transfer requires at least 30 clusters and retention of 30% of L1 expectancy, subject to a positive absolute floor. |
| **D2 — Base mechanisms** | Six independently specified MVPs, one central configuration and two non-selectable parameter perturbations per family. Common fixed 24H exit during discovery. Frozen B2 remains the separately identified C3 reference. |
| **D3 — Economic measurement** | Canonical 1R equals the distance between the unadjusted entry open and the initial tick-rounded hard stop. All modeled fills are taker fills. One chronological execution and cash-flow contract covers fixed, staged, trailing and checkpoint exits. |
| **D4 — Hybrid ML** | Six chronological six-month validation folds, horizon-aware purging, auxiliary eight-group CPCV, three fixed features per initial model, weighted Ridge, and one primary objective of mean daily net marked R. ML must demonstrate incremental value over both deterministic comparators. |
| **D5 — Engine convergence** | Extend the existing NumPy replay kernel through a thin `quant_research.v2` adapter. Decimal remains the B2 engine and numerical oracle. Correct partial-exit accounting, boundary enforcement and LINK routing before real research. |
| **D6 — Final qualification** | One Owner-frozen portfolio, one temporal Holdout examination with at least twelve complete calendar months, one primary economic criterion, followed by numerical Feature Parity and a 90-day minimum Forward Shadow. |

All newly selected numerical constants in this document are **prospective design decisions awaiting independent QA and Owner approval**. None has been fitted to Research 2.0 strategy outcomes.

## 1.2 Authority and evidence reconciliation

The following sources govern this blueprint.

| Evidence | Inspection disposition |
|---|---|
| [Final Research 2.0 Charter](https://github.com/EXASHXE/btc-quant-agent-public/blob/f5f79dfd984e88fb3035360c9da31e4480639e02/docs/project/STRATEGY_RESEARCH_2_0_CHARTER.md) | `DIRECTLY_INSPECTED` — controlling methodology and locked invariants |
| [Current context](../../../project/CURRENT_CONTEXT.md) and [active queue](../../../project/ACTIVE_QUEUE.md) | `DIRECTLY_INSPECTED` — current work admission and accepted baseline |
| [Research Registry](../../../RESEARCH_REGISTRY.md) | `DIRECTLY_INSPECTED` — qualification policy and historical disposition |
| [Authority](../../../governance/AUTHORITY_AND_BOUNDARIES.md), [deliverables](../../../governance/ROLE_AND_DELIVERABLE_CONTRACT.md), [resource routing](../../../governance/MODEL_AND_RESOURCE_ROUTING.md) | `DIRECTLY_INSPECTED` — governance and execution boundaries |
| Research source `ceb4b9d9575dc10c148e7f30df9b2b743119cfc8` | `DIRECTLY_INSPECTED` — targeted Git-object inspection and existing worktree identity |
| Production source `f0e8e9e7138473aa1561b81641f090ffe613e560` | `DIRECTLY_INSPECTED` — production contracts, warmup configuration and transport limitations |
| P-01 report (`evidence:PKG-R20-PRE0-BLIND-AUDIT/P01_BLIND_FEATURE_AUDIT_REPORT.md`) | Report inspected, 2/2 artifact checksums verified. Empirical audit results inherited from Neon |
| P-02 report (`evidence:PKG-R20-PRE0-ENGINE-BENCH/P02_ENGINE_BENCHMARK_REPORT.md`) | Report inspected, 2/2 artifact checksums verified. Synthetic benchmark results inherited from Neon |
| P-03 briefing (`evidence:PKG-R20-PRE0-ASTRA-BRIEFING/ASTRA_63_RESEARCH_2_0_BRIEFING.md`) | Briefing inspected, 1/1 checksum verified |
| Slimming acceptance, DATA-03 and DATA-04 acceptance | `INHERITED_EVIDENCE` from accepted project records |
| Actual market history, installed runtime, live venue, original statistical computations | `NOT_VERIFIED` during A-00. No access attempted |

The current documentation repository is at `d18abc2048bb03ebfe618de13b9de5886e9a1a8a`, two commits beyond the briefing's `aeef120` pin. The subsequent records confirm the preparation work. The charter, registry policy and governance contracts show no intervening changes in the inspected comparison.

The archived Research 1.0 tag resolves to `2c370ae869d6c70fddaf3267ed897aa7514273ef`. The research source comparison against production showed no changes in the four protected production packages.

The machine-readable registry described by the documentation was absent at the documented configuration locations in the inspected checkouts. The research tree contains a v0.3.12 test fixture. That fixture cannot establish current Runtime eligibility. The documented `OPPORTUNITY_ONLY`, zero-qualified-Direction and sealed-Holdout state remains controlling, with actual machine-registry verification outstanding before any eligibility decision.

## 1.3 Material findings beyond the briefing

Static inspection identified six implementation issues that Phase 0 must explicitly address.

1. **Partial-exit funding is currently overstated.** The staged replay path passes the original full quantity to funding calculation after TP1.
2. **Interim staged MTM is incomplete.** The current daily builder values full original quantity until the final exit and omits intermediate realized fills.
3. **Funding boundary semantics differ.** Decimal processes intrabar fills before boundary funding. Existing NumPy replay mechanically includes terminal-time funding.
4. **The calendar boundary requires special handling.** The 53-month interval contains 1,612 UTC calendar dates. The current daily-panel helper rejects an exclusive `end_ms` equal to the cutoff.
5. **Legacy ML defaults introduce unintended asset effects.** The fold transformer adds ETH and SOL indicator columns. An unseen LINK row otherwise inherits the reference-asset intercept.
6. **Production history is frame-specific.** Current production warmups are 168 bars for 1h, 96 for 4h and 64 for 5m, 15m and 1d. The feature-store writer additionally uses monthly warmup and recursive indicator initialization.

These findings materially affect execution parity, scientific validity and graduation readiness.

---

# 2. D1 — Statistical gates, transfer and research accounting

## 2.1 Common calendar and measurement units

Define the following immutable research calendar.

| Constant | Value |
|---|---|
| `DEV_START_MS` | `2021-12-01T00:00:00Z` |
| `HOLDOUT_CUTOFF_MS` | `1777593600000` |
| `DEV_END_EXCLUSIVE` | `2026-05-01T00:00:00Z` |
| `EXEC_FRAME_MS` | `300000` |
| Primary cluster width | 48 hours |
| Sensitivity cluster widths | 72 and 120 hours |
| Annualization | 365 calendar days |
| Comparison calendar | 1,612 UTC dates |
| Primary scenario | `S1_BASE` |
| Bootstrap seed | `20261212` |

December 2021 supplies initialization history. The common scored start is `2022-01-02T00:00:00Z`, allowing the 32 complete daily bars required by Frozen B2. Preserve the complete 1,612-date reporting index and identify initialization dates explicitly. Exclude initialization dates from statistical denominators.

Every report must state:

- Calendar span, scored span and the number of scored days.
- First and last usable timestamp per required feature and symbol.
- Effective joint availability, warmup exclusions, stale inputs and missing-input abstentions.
- Raw signals, admissible candidates, occupancy exclusions, executed trades and independent clusters.
- Actual holding overlap, funding settlements, ambiguous intrabar touches and terminal exclusions.
- Separate gross movement, modeled slippage, commission, funding and net results.

A genuine no-position day contributes zero R. An unavailable market observation must retain a missing-data reason and cannot silently become a no-position observation.

Macro-regime attribution uses entry time in UTC.

| Regime | Interval |
|---|---|
| R1 | Calendar year 2022 |
| R2 | Calendar year 2023 |
| R3 | Calendar year 2024 |
| R4 | 2025-01-01 through 2026-04-30 |

Macro dates are attribution labels only. They must never enter signal generation, model features or portfolio routing.

## 2.2 Canonical statistics

For executed trades \(i=1,\dots,N\), let \(r_i\) denote realized net return in canonical R.

\[
\mu=\frac{\sum_i r_i}{N}
\]

Let \(x_d\) denote synchronized daily net marked P&L in R, including genuine inactive days.

\[
E_d=\sum_{j\le d}x_j,\qquad
H_d=\max(0,E_1,\dots,E_d)
\]

\[
MDD_R=\max_d(H_d-E_d)
\]

\[
Calmar_R=\frac{365\,\overline{x}}{MDD_R}
\]

Use additive R equity throughout research. Do not introduce hypothetical account compounding, leverage or capital assumptions into these statistics.

An undefined denominator, zero-variance correlation or unsupported sample produces `INCONCLUSIVE_INSUFFICIENT_EVIDENCE`. No infinite Calmar value can qualify a candidate.

## 2.3 Cross-symbol cluster construction

Use deterministic, anchored, non-transitive clusters.

1. Sort executed trades by `(entry_open_ms, symbol, event_id)`.
2. Start a cluster at the earliest unassigned entry \(a_k\).
3. Include every remaining entry satisfying \(a_k\le t_i<a_k+W\), across all symbols.
4. Start the next cluster at the earliest remaining entry.
5. Repeat independently for each sensitivity width.

The cluster statistic is:

\[
N_{\mathrm{eff},W}=K_W
\]

Report cluster size, cluster total R, dispersion, maximum concentration and the number of distinct symbols per cluster.

The primary `N_eff` is the 48H count. It measures temporal deduplication and does not establish full statistical independence.

Also report actual concurrency from half-open holding intervals `[entry, exit)` using the existing inverse-concurrency machinery. Report the mean uniqueness weight and Kish concentration diagnostic separately from cluster count and Bartlett daily effective sample size.

### Cluster-L2WO

For cluster \(k\), define:

\[
P_k=\sum_{i\in k}r_i,\qquad n_k=|k|
\]

Rank clusters by descending \(P_k\), breaking ties by earliest cluster anchor. Remove the two largest contributors.

\[
\mu_{\mathrm{CL2WO}}=
\frac{\sum_i r_i-P_{(1)}-P_{(2)}}
{N-n_{(1)}-n_{(2)}}
\]

Require strictly positive remaining expectancy for Track A.

The trade-level companion removes the two largest individual net-R trades using the same deterministic tie convention. Report its expectancy and retained sample size. Require it to be positive for Track A as well.

The 72H and 120H versions are mandatory sensitivity disclosures. A sign reversal creates a `CLUSTER_SENSITIVITY_WARNING` for independent review and cannot be concealed by the primary result.

## 2.4 Bootstrap specification

Use a circular moving-block bootstrap over the scored UTC calendar.

| Setting | Locked proposal |
|---|---|
| Primary block | 14 days |
| Sensitivity blocks | 7 and 28 days |
| Resamples | 10,000 per length |
| RNG | NumPy `default_rng(20261212 + block_days)` |
| 80% interval | Empirical 10th and 90th percentiles |
| 95% interval | Empirical 2.5th and 97.5th percentiles |
| Quantile convention | Linear interpolation |
| Decision precision | Unrounded float64 results |

Sample uniformly chosen circular blocks until the scored calendar length is reached, then truncate. Use the same resampled date indices for all paired comparisons.

For trade expectancy, assign each intact 48H cluster's total P&L and trade count to its anchor date. In every bootstrap replicate, divide the resampled P&L sum by the resampled trade-count sum.

For daily portfolio statistics, resample synchronized daily arrays directly. For Track B drawdown contribution, resample the candidate's daily contributions together with the observed primary drawdown mask.

An undefined replicate cannot be counted as positive. More than 1% undefined replicates makes the corresponding inference inconclusive.

The primary Track A rule is \(q_{0.10}(\mu^*)>0\). The 95% interval provides uncertainty reporting and does not introduce an additional veto.

Implement resampling in batches of 128 replicates to bound memory. Extend the existing bootstrap machinery to support ratio statistics and unrounded decisions.

## 2.5 Track A and Track B qualification matrix

All thresholds below apply to the central frozen configuration.

| Gate | Track A — Standalone | Track B — Complement |
|---|---:|---:|
| Executed trades | ≥120 | ≥100 |
| 48H `N_eff` | ≥100 | ≥80 |
| S1 net expectancy | ≥0.05 R/trade | >0 |
| S2 net expectancy | >0 | >0 |
| S5 adverse-only funding | >0 | Report |
| Cluster-L2WO | >0 | Report |
| Trade-L2WO | >0 | Report |
| S1 marked maximum drawdown | ≤20R | ≤15R |
| Primary bootstrap lower bound | S1 expectancy >0 | Primary-drawdown contribution >0 |
| LOSO | At least two of three positive | Report |
| Target-regime consistency | All designated regimes positive | Positive pooled target-regime expectancy |
| Target-regime support | ≥10 distinct clusters per target regime | ≥10 distinct clusters per target regime |
| Primary daily correlation | Report | <0.30 |
| Primary drawdown contribution | Report | >0 |
| Equal-risk portfolio Calmar | Report | Strictly higher |
| Parameter perturbations | Both positive under S1 | Both positive under S1 |
| L2 transfer | Mandatory | Mandatory |

The two perturbations are sensitivity checks specified in D2. A failed perturbation closes the current central configuration without authorizing replacement by the better perturbation.

### Leave-one-symbol-out

For BTC, ETH and SOL, separately remove one symbol and recalculate pooled net expectancy without refitting.

At least two of the three resulting expectancies must be positive.

F6 has two tradable L1 symbols. Its BTC omission is structurally uninformative. Require independently positive ETH-only and SOL-only results and disclose the two-symbol limitation.

### Track B comparator

The primary comparator must be a Track A survivor. Among Track A survivors, choose the highest 14-day bootstrap lower bound of S1 expectancy. Break ties by higher `N_eff`, then lexicographic family ID.

Freeze the comparator before inspecting Track B qualification results.

Frozen B2 cannot serve as the qualified Track A primary merely because it is the production baseline.

For primary \(P\) and complement \(B\):

\[
\rho=\operatorname{corr}(x_P,x_B)
\]

\[
D=\{d:E_{P,d}<H_{P,d}\}
\]

\[
\mu_{B|DD}=\frac{\sum_{d\in D}x_{B,d}}{|D|}
\]

Require at least 90 primary-drawdown days and 10 distinct drawdown episodes. Require positive conditional expectancy and a positive primary-bootstrap lower bound.

Construct the equal-initial-risk panel:

\[
x_{PB,d}=0.5x_{P,d}+0.5x_{B,d}
\]

Require \(Calmar_R(PB)>Calmar_R(P)\).

Report the same analysis using the previous day's drawdown state as a sensitivity check. The concurrent drawdown definition remains the charter qualification statistic.

If no Track A candidate survives, Track B candidates remain `UNASSESSED_NO_PRIMARY`. If the selected primary subsequently fails L2, dependent Track B certifications are suspended. Do not search the already exposed L2 outcomes for a replacement comparator.

## 2.6 L2 LINK generalization

Use one frozen, zero-tuning cohort. Complete all L1 decisions before the first LINK outcome-bearing read.

Apply the same decision rules, feature transforms, execution model, tick geometry, exits, risk definition and costs. Per-symbol causal normalization continues on LINK's own historical observations under the frozen algorithm.

Require all of the following:

| Condition | Threshold |
|---|---:|
| Executed LINK trades | ≥35 |
| 48H LINK clusters | ≥30 |
| S1 net expectancy | ≥max(0.01R, 0.30 × L1 S1 expectancy) |
| Pooled designated-regime expectancy | >0 |
| Direction | Identical long/short mapping to L1 |
| Target-regime support | ≥5 clusters in each designated regime |
| Positive designated regimes | Strict majority |

Report S2, S5, cluster sensitivity, side decomposition and 80%/95% uncertainty on LINK. These are transfer diagnostics. The primary L2 decision uses the frozen conditions above.

Define:

\[
Retention=\frac{\mu_{LINK}}{\mu_{L1}}
\]

The maximum allowable expectancy decay is therefore 70%, additionally constrained by the absolute 0.01R floor.

- Adequate evidence and all gates passed → `L2_PASS`.
- Adequate evidence and economic gate failed → `L2_FAIL_NO_STRATEGY_CHANGE`.
- Insufficient support or compromised inputs → `L2_INCONCLUSIVE`.
- Protocol deviation or contamination → `HOLD_INTEGRITY`.

**Do not expand L2 automatically.** The finalized charter specifies LINK. An additional two or three liquid symbols would require a prospective charter amendment, independent data acceptance, causal feature coverage, production parity assessment and registration before opening any of their outcomes.

Additional symbols cannot rescue a failed LINK result retrospectively. HYPE remains excluded.

## 2.7 Exploration budget

Phase 1 has a hard maximum of three outcome-bearing configurations per family.

| Record | Per family | Six-family maximum |
|---|---:|---:|
| `EXPLORATION` | 1 | 6 |
| `PARAM_COMPARE` | 2 | 12 |
| Frozen central candidate eligible for Phase 2 | ≤1 | ≤6 |

C3 is one separately identified reference evaluation.

The maximum Phase 1 exposure is consequently 18 candidate configurations plus C3. S1, S2 and S5 form compulsory evaluations of each configuration and do not constitute alternative selectable hypotheses.

No grid search, additional exit variations, symbol-specific thresholds, post-result feature substitutions or regime-window optimization are permitted within this budget.

Synthetic checks and outcome-free feasibility reports consume no empirical configuration budget. Outcome inspection requires an exact Owner grant regardless of `M_2.0` increment.

The discovery objective is to assess the preregistered mechanism. A sensitivity variant cannot become the selected winner.

## 2.8 Ledger 2.0

Use an append-only UTF-8 JSONL ledger with one writer under Controller process coordination.

The proposed header is:

```json
{
  "schema": "QUANT_RESEARCH_LEDGER_V2",
  "schema_version": 1,
  "record_kind": "HEADER",
  "m_initial": 0,
  "legacy_research_1_0_ref": {
    "m_global": 34,
    "status": "ARCHIVED_READ_ONLY"
  },
  "l1_prior_exposure": true,
  "holdout_cutoff_ms": 1777593600000,
  "blueprint_id": "BLUEPRINT-QUANT-R20-A00-ASTRA63-V1"
}
```

Every exposure record must contain these fields.

| Group | Required fields |
|---|---|
| Identity | `seq`, `record_kind`, `event_id`, `verification_id`, `task_id`, `parent_event_id`, `family_id`, `strategy_id`, `variant_id`, `track` |
| Classification | `record_type`, `data_pool`, `phase`, `state`, `outcome_bearing`, `selectable`, `m_delta`, `m_after` |
| Authorization | `owner_authorization_ref`, `controller`, `executor_family`, `reviewer_family` |
| Timing | `recorded_at_utc`, `exposed_at_utc`, `window_start_ms`, `window_end_exclusive_ms` |
| Frozen identity | `code_commit`, `frozen_spec_hash`, `exit_spec_hash`, `cost_spec_hash`, `statistical_protocol_hash`, `model_artifact_hash` |
| Data lineage | `symbols`, `inventory_sha256`, `feature_store_manifest_sha256`, `registry_hash`, `reproducible_content_hash`, `coverage_summary` |
| Closure | `result_status`, `failure_reason`, `evidence_sha256`, `previous_record_sha256`, `record_sha256` |

Use explicit JSON `null` for fields legitimately unavailable at the current lifecycle stage.

`coverage_summary` contains per-symbol, per-frame, per-feature expected rows, observed rows, finite rows, first and last usable time, missing fraction, warmup exclusion count and staleness count.

Allowed research record types remain exactly:

```text
EXPLORATION
PARAM_COMPARE
FROZEN_VERIFY
```

Allowed pools remain exactly:

```text
L1
L2_FIRST_EXPOSURE
L2_RECHECK
L3
```

Lifecycle records use `REGISTERED`, `EXPOSURE_STARTED`, `COMPLETED`, `FAILED`, `ABORTED`, `INCONCLUSIVE`.

Accounting rules:

1. Append registration before access.
2. Record `EXPOSURE_STARTED` immediately before crossing the authorized outcome-access boundary and persist it durably.
3. Increment `M_2.0` exactly once for that verification ID if and only if its record type is `FROZEN_VERIFY`.
4. Registration, closure and additional diagnostic rows carry zero increment.
5. A partial outcome-bearing failure consumes the verification. No automatic retry or decrement.
6. An uncertain crash after the durable exposure marker is treated conservatively as consumed.
7. Corrections append a referenced amendment. Historical rows remain immutable.
8. Reject duplicate identities, sequence gaps, invalid transitions, inconsistent hashes and count disagreement before further exposure.

Each independently promotable frozen verification receives one verification ID per pool. Fixed comparator calculations and compulsory cost scenarios belong to the registered comparison bundle. An independently selectable new arm is counted separately.

Phase 1 exploration leaves `M_2.0=0`. Phase 2 increments once per frozen candidate exposed to LINK. Subsequent ML frozen verifications and L2 rechecks increment at their own exposure boundaries. The portfolio-level L3 audit increments once.

Use the production-compatible canonical encoding convention for hashes. Store decimal-valued specifications as canonical decimal strings. Reject binary floats in hashed configuration payloads.

Report PSR and DSR as diagnostics using realized `M_2.0` and a separately disclosed conservative sensitivity count including all outcome-bearing discovery variants. Preserve the inherited helper's mathematical minimum-trial convention transparently when \(M<2\). Never present exploratory selection as statistically free.

No legacy SQLite ledger, cryptographic capability infrastructure, hardlink protection or duplicated transaction system is introduced.

---

# 3. D2 — Six minimum viable base strategies

## 3.1 Common signal contract

All six MVPs use:

- One decision timeframe.
- Finalized, causally available observations.
- One structural mechanism.
- One common `EXIT_A_FIXED_TB_24H` execution template under D3.
- Equal initial risk per accepted trade.
- One open position per strategy and symbol.
- Identical thresholds across tradable symbols.
- No Tier C or Tier B2 feature dependency.

A prototype emits a standard `EntrySignal`. Direction \(d=+1\) means long and \(d=-1\) means short.

Define the following notation.

- \(C_t,H_t,L_t\) are completed-bar close, high and low.
- \(e_t\) is `trend_efficiency_20`.
- \(b_t\) is `taker_buy_imbalance`.
- \(a_t\) is `atr_pct_14`.
- \(s_t\) is `ema_slope_20_atr`.
- \(p_t\) is `donchian_pos_20`.
- \(v_t\) is `vol_compression_ratio_6_60`.
- \(w_t\) is `bb_width_pct_rank_60`.

For drifting inputs, define the per-symbol causal rank:

\[
Q_N(x_t)=
\frac{\#\{x_j<x_t\}+0.5\#\{x_j=x_t\}}{N}
\]

Use only the preceding \(N\) observations. Exclude the current observation from the reference distribution.

Continuous bar ranks require a complete finite reference window. Event-rate ranks require the preceding 30 distinct, cadence-valid settlements. Unavailable history produces abstention.

For symmetric directional thresholds define:

\[
Tail(q,d)=
\begin{cases}
q,&d=+1\\
1-q,&d=-1
\end{cases}
\]

Entry triggers operate on the native feature definitions. Do not replace the existing causal feature formulas with independently reconstructed approximations during research.

## 3.2 F1 — Trend pullback and continuation

**ID** `R20_F1_TREND_PULLBACK_V1`  
**Frame** 1h  
**Targets** R1, R3, R4  
**Tier** A

**Hypothesis.** A short countertrend move followed by immediate resumption contains information in an already efficient directional market.

Structural parameters are:

- Trend efficiency floor `0.30`.
- Absolute EMA slope floor `0.35 ATR`.
- One-bar pullback followed by one-bar resumption.

Set \(d=\operatorname{sign}(s_{t-1})\). Enter when all conditions hold:

\[
e_{t-1}\ge0.30
\]

\[
|s_{t-1}|\ge0.35
\]

\[
d(C_{t-1}-C_{t-2})<0
\]

\[
d(C_t-C_{t-1})>0
\]

\[
d(C_t-C_{t-2})>0
\]

The last condition requires recovery through the pre-pullback close.

Invalidation during the entry delay occurs below the pullback low for longs or above the pullback high for shorts.

Perturb the slope floor to `0.25` and `0.45`.

Only EMA slope is used from the P58-C1 cluster.

## 3.3 F2 — Range-edge mean reversion

**ID** `R20_F2_RANGE_REENTRY_V1`  
**Frame** 1h  
**Targets** R2, R4  
**Tier** A

**Hypothesis.** A failed excursion to a range edge can revert when directional efficiency remains low.

Structural parameters are:

- Efficiency ceiling `0.20`.
- Donchian edge `0.15`.
- Re-entry boundary `0.25`.

Require \(e_{t-1}\le0.20\).

Long trigger:

\[
p_{t-1}\le0.15,\quad p_t\ge0.25,\quad C_t>C_{t-1}
\]

Short trigger:

\[
p_{t-1}\ge0.85,\quad p_t\le0.75,\quad C_t<C_{t-1}
\]

Freeze the 20-bar high and low from the completed window ending at \(t-1\). Reject the signal if the trigger close or any completed delay bar breaks the adverse frozen box boundary.

Perturb the edge to `0.10` and `0.20`, keeping re-entry fixed.

No RSI, EMA stretch or additional correlated price oscillator is admitted.

## 3.4 F3 — Crowding exhaustion reversal

**ID** `R20_F3_LEVERAGE_UNWIND_V1`  
**Frame** 1h  
**Targets** R1, R4  
**Tier** B1

**Hypothesis.** An unusually crowded side becomes vulnerable when previously expanding open interest coincides with a reversal in aggressive flow.

Structural parameters are:

- Crowding rank window `168` hourly observations.
- Crowding tail `0.85`.
- Minimum efficiency `0.20`, exclusive.
- Flow reversal threshold `0.04`.

Let \(g_t\) be `funding_oi_crowding_6`, and \(o_t\) be `oi_log_change_6`.

Define the crowded direction \(c=\operatorname{sign}(g_{t-1})\). Require:

\[
o_{t-1}>0,\qquad e_{t-1}>0.20
\]

\[
Tail(Q_{168}(g_{t-1}),c)\ge0.85
\]

\[
c b_{t-1}\ge0,\qquad c b_t\le-0.04
\]

Enter in direction \(d=-c\).

The positive OI requirement prevents declining OI from reversing the interpretation of the crowding product.

Invalidate on a new adverse extreme beyond the two completed bars forming the reversal or on unavailable OI or funding provenance at admission.

Perturb the crowding tail to `0.80` and `0.90`.

This prototype has a distinct OI-expansion and flow-reversal mechanism. Independent QA must confirm its separation from Trial #31 and previously stopped funding-direction hypotheses before empirical admission.

## 3.5 F4 — Realized-volatility compression release

**ID** `R20_F4_REALIZED_VOL_RELEASE_V1`  
**Frame** 1h  
**Targets** R2, R3  
**Tier** A

**Hypothesis.** A transition from compressed short-horizon realized volatility to renewed expansion can generate directional displacement before a mature trend develops.

Structural parameters are:

- Prior efficiency ceiling `0.30`, exclusive.
- Prior width percentile ceiling `0.25`.
- Realized-volatility ratio crossing `0.75`.

Require:

\[
e_{t-1}<0.30,\quad w_{t-1}\le0.25
\]

\[
v_{t-1}\le0.75,\quad v_t>0.75
\]

Enter long on \(C_t>H_{t-1}\), or short on \(C_t<L_{t-1}\).

Invalidate during the entry delay if a completed 5m bar returns inside the pre-breakout range.

Perturb the width ceiling to `0.15` and `0.35`.

There is no implied-volatility dependency, order-flow confirmation or supplementary trend oscillator.

The release mechanism must receive a new-mechanism review against the previously dropped `VOL_COMP_FLOW_RELEASE_V1`. Its differentiating information is the realized-volatility transition with explicit exclusion of mature trends and removal of the historical flow condition.

## 3.6 F5 — Normalized derivatives-basis reversal

**ID** `R20_F5_BASIS_DISLOCATION_V1`  
**Frame** 4h  
**Targets** R1, R4  
**Tier** B1-Series

**Hypothesis.** An extreme mark/index dislocation supported by expensive same-direction carry can partially unwind after basis re-entry.

Structural parameters are:

- Basis rank window `180` completed 4h observations.
- Extreme basis tail `0.90`.
- Basis re-entry boundary `0.80`.
- Directional funding carry rank floor `0.70`.

Let \(q_t=Q_{180}(\text{mark_index_basis_bps}_t)\).

Let \(f_t\) be the causal percentile of the last available distinct `funding_event_carry_bps_day` observation relative to the preceding 30 valid settlements.

For each crowded direction \(c\), require:

\[
Tail(q_{t-1},c)\ge0.90
\]

\[
Tail(q_t,c)<0.80
\]

\[
Tail(f_t,c)\ge0.70
\]

Enter \(d=-c\).

Invalidate if the executable delay bar breaches the adverse extreme of the trigger bar or required mark/index/funding input becomes unavailable.

Perturb the extreme basis tail to `0.85` and `0.95`.

Use mark/index basis exclusively. Premium and spot basis remain excluded from this MVP. Their high correlation and additional transport costs do not justify inclusion.

S5 is particularly important here. Report the fraction of S1 profitability attributable to favorable funding cash flows.

## 3.7 F6 — Single-leg BTC-residual strength

**ID** `R20_F6_BETA_RESIDUAL_V1`  
**Frame** 1h  
**Tradable L1 assets** ETHUSDT, SOLUSDT  
**Context asset** BTCUSDT  
**Targets** R3, R4  
**Tier** A

**Hypothesis.** An idiosyncratic directional impulse, supported by recent relative strength during relatively quiet BTC conditions, can persist without a separately executed hedge.

Structural parameters are:

- Residual rank window `168` hourly observations.
- Residual tail `0.85`.
- BTC activity percentile ceiling `0.50`.
- Relative-strength confirmation horizon `24` bars.

Use the existing `btc_residual_return_24` definition:

\[
u_t=r_{\mathrm{asset},t}-\beta_{t-1,24}r_{\mathrm{BTC},t}
\]

The source computes a one-bar residual with a lagged 24-bar beta. Do not reinterpret this field as a cumulative 24-bar residual.

Let \(d=\operatorname{sign}(u_t)\). Require:

\[
Tail(Q_{168}(u_t),d)\ge0.85
\]

\[
d\cdot\text{rel_return_vs_btc_24}_t>0
\]

\[
Q_{168}(|\text{btc_context_ret_6}_t|)\le0.50
\]

Require a fresh crossing into the residual tail from outside it on the preceding observation.

Invalidate if the entry-delay bar crosses the adverse trigger-bar extreme or BTC context alignment fails.

Perturb the residual tail to `0.80` and `0.90`.

At L2, LINK is the only tradable symbol. BTC remains the frozen context series. No BTC hedge or BTC self-benchmark trade is permitted.

## 3.8 Structural separation and orthogonality audit

| Pair | Mechanism separation |
|---|---|
| F1 / F4 | F1 requires prior efficiency ≥0.30. F4 requires prior efficiency <0.30 and an explicit compression-to-expansion crossing. |
| F2 / F3 | F2 requires prior efficiency ≤0.20. F3 requires prior efficiency >0.20 and independently observed derivatives crowding. |
| F3 / F5 | F3 uses OI expansion with aggressive-flow reversal. F5 uses normalized basis re-entry with settlement-event carry. |
| F1 / F6 | F1 measures the asset's own directional pullback. F6 requires lagged BTC-beta residual strength and quiet BTC context. |

These are prospective structural distinctions. Empirical orthogonality remains unverified.

Phase 1C must produce:

- Pearson and Spearman daily net MTM correlation matrices.
- Joint drawdown frequency and conditional drawdown loss matrices.
- Same-symbol, same-direction signal overlap within ±24H after 48H deduplication.
- Simultaneous actual-position exposure.
- Per-regime correlation matrices.
- Marginal equal-risk Calmar and marked drawdown changes.

Define pairwise co-firing as the number of deduplicated events in the smaller event set matched to at least one same-symbol, same-direction event in the larger set within ±24H, divided by the smaller set size.

Flag pairs with correlation ≥0.50 or co-firing ≥60% as potentially redundant. A portfolio candidate pair requires signed daily correlation <0.30. Report absolute correlation separately to identify strong inverse dependence.

Order Track A candidates by the primary comparator ranking in D1, followed by Track B candidates in descending Calmar improvement. Admit candidates greedily in that order when all pairwise portfolio correlation requirements hold. No covariance optimization or repeated subset search is permitted.

## 3.9 Frozen B2 reference C3

Reuse the inspected BaselineB2 implementation (`research/foundation:packages/quant_research/src/quant_research/baseline_b2.py`) unchanged.

C3 is a modeled historical reconstruction of the frozen production decision logic.

- Preserve the five protected production file hashes.
- Preserve its native 5m decision cadence, 32-bar history requirements, episode lifecycle, trigger deadlines, filters, entry bands, hard stops, staged targets and native holding cap.
- Supply point-in-time `MarketTape` data derived through the same authorized catalog and aligned frame derivation.
- Initialize an explicit per-symbol `InstrumentModel` using the frozen venue geometry.
- Use Decimal `Simulator`, next-open execution and the common +5m delay.
- Apply the common all-taker S1/S2/S5 economics.
- Normalize each executed trade externally using its actual raw entry reference and native initial hard stop.
- Build the identical synchronized marked daily panel.

The existing Decimal simulator's `risk_per_base` may contain conservative sizing components. Rebase its resulting monetary cash flows externally for research comparison. Preserve native trade decisions.

Process one symbol at a time and retain compact fill traces. Never construct the entire three-symbol Decimal object graph concurrently.

C3 results are reference evidence. They establish neither current live execution parity nor Track A qualification, and no empirical superiority claim is admissible when the necessary B2 inputs or full comparison calendar cannot be reconstructed.

---

# 4. D3 — Unified risk and execution contract

## 4.1 Canonical 1R

Let:

- \(E\) be the unslipped execution-bar opening price.
- \(d\in\{-1,+1\}\) be direction.
- \(a_t\) be the decision-frame causal ATR percentage.
- \(\delta\) be the instrument tick.

For F1–F6, calculate:

\[
D_{\mathrm{raw}}=E\max(2a_t,0.012)
\]

\[
S_{\mathrm{raw}}=E-dD_{\mathrm{raw}}
\]

Round the stop outward to preserve the risk-distance floor.

\[
S_0=
\begin{cases}
\delta\lfloor S_{\mathrm{raw}}/\delta\rfloor,&d=+1\\
\delta\lceil S_{\mathrm{raw}}/\delta\rceil,&d=-1
\end{cases}
\]

The single canonical denominator is:

\[
\boxed{1R_{\mathrm{price}}=D=|E-S_0|}
\]

\[
Q_{1R}=\frac{1}{D}
\]

For risk allocation \(w\), modeled quantity is \(w/D\).

Reject nonpositive prices, nonfinite ATR, invalid grids and zero-distance stops.

This definition separates structural distance from modeled trading costs and preserves comparability across friction scenarios. An ordinary stop can realize a loss greater than 1R after fees and slippage. A gap can lose materially more.

The current NumPy stop helper rounds toward entry. Introduce explicit versioned v2 geometry for this change and retain the legacy helper's behavior for existing compatibility tests. Do not change archived `ExitContract` hashes.

For C3, calculate \(D\) from its native opening reference and native frozen initial stop. Never replace B2's stop with the new ATR floor.

## 4.2 Instrument geometry

| Symbol | Tick | Quantity step / minimum | Minimum notional |
|---|---:|---:|---:|
| BTCUSDT | 0.10 | 0.001 | 50 USDT |
| ETHUSDT | 0.01 | 0.001 | 20 USDT |
| SOLUSDT | 0.01 | 0.01 | 5 USDT |
| LINKUSDT | 0.001 | 0.01 | 20 USDT |

These are inherited precision pins. No live refresh was performed.

Use `Decimal(str(value))` and integer grid arithmetic to construct levels. The numerical path may subsequently use float64 representations of the resulting grid prices.

Target prices round away from entry. Long targets round upward, short targets downward.

Research uses exact fractional modeled quantities for normalized R. Add a separate instrument-feasibility diagnostic at graduation using the authorized advisory risk budget, minimum quantity, quantity step and notional requirements. Do not distort strategy comparisons through arbitrary account-size assumptions.

## 4.3 Decision and entry timeline

For a completed decision bar closing at \(t\):

1. Require `close_ms <= t` and `available_ms <= t` for all required inputs.
2. Construct the entry signal with a band of ±50 bps around the completed trigger close, rounded outward.
3. Set `expires_ms = t + 10 minutes`.
4. Evaluate the single intervening 5m bar for structural invalidation.
5. Enter only at the exact opening timestamp \(t+5\mathrm{m}\).
6. Reject missing entry bars, expired signals, adverse structural invalidation or raw opening prices outside the frozen band.
7. Use the same admitted entry geometry for S1, S2 and S5.
8. Require `entry_open_ms + maximum_possible_hold_ms < pool_end_exclusive` for DEV and LINK.

Do not add the legacy S7 delay a second time. The Research 2.0 +5m delay is already embedded in the base actionable timestamp.

Signal generation is occupancy-free. Apply chronological position occupancy independently to each execution arm. At equal timestamps, process existing exits before new entries. Resolve multiple admissible signals by stable `(entry_time, symbol, event_id)` order.

## 4.4 Exit specification

Use a frozen `ExitSpecV2` wrapper over the existing `ExitContract`, `TargetStage`, `TrailContract`, `ExitPlan` and `TrailingRule` vocabulary.

| Field | Contract |
|---|---|
| `exit_id`, `version` | Immutable identity |
| `geometry_id` | `V2_ENTRY_OPEN_GRID_RISK` or `B2_NATIVE` |
| `max_hold_ms` | Positive multiple of 5m |
| `targets` | Increasing R multiples and initial-quantity fractions |
| `residual_fraction` | Remaining fraction after targets |
| `breakeven_after` | Target stage label or null |
| `trail` | Existing trail contract or null |
| `checkpoints_ms` | Ordered fixed offsets strictly inside the maximum hold |
| `checkpoint_policy_id` | Frozen deterministic or fitted policy |
| `cost_role` | Primary all-taker |
| `intrabar_policy` | Conservative stop-first |
| `funding_policy` | Quantity-aware chronological settlement |
| `spec_hash` | Canonical SHA-256 of all execution-relevant fields |

Target fractions plus residual must equal exactly one. Targets must have strictly increasing positive multiples, supported frames and valid activation labels.

### Standard templates

| Template | Targets | Residual and trail | Cap |
|---|---|---|---:|
| `EXIT_A_FIXED_TB_24H` | 100% at +2R | None | 24H |
| `EXIT_STAGED_24H_V2` | 50% at +1.2R, 30% at +2.2R | 20% residual, BE after TP1, 15m ATR14 ×1.8 | 24H |
| `EXIT_STAGED_48H_V2` | 50% at +1.5R, 30% at +2.8R | 20% residual, BE after TP1, 1h ATR14 ×2.0 | 48H |
| `EXIT_STAGED_120H_V2` | 50% at +1.5R, 30% at +3R | 20% residual, BE after TP1, 4h ATR14 ×2.25 | 120H |

Preserve translation compatibility with all five archived staged contracts, including their actual lookbacks and native price conventions. They remain parity fixtures and are excluded from Phase 1 parameter selection.

Only the fixed 24H template participates in Phase 1 exploration.

## 4.5 Intrabar execution state machine

Use the following deterministic event order for each 5m bar.

| Order | Event |
|---:|---|
| 1 | Process any existing position's adverse opening gap through its effective stop |
| 2 | Process a previously scheduled checkpoint flatten at the opening price if exposure remains |
| 3 | Admit eligible new entries at the exact opening timestamp |
| 4 | Apply strictly interior funding settlements to the then-outstanding quantity |
| 5 | Evaluate intrabar effective stop before every target |
| 6 | If no stop was touched, fill crossed targets in increasing target order |
| 7 | Update favorable watermarks, breakeven and eligible closed-frame trails |
| 8 | Apply exact bar-close funding to the remaining quantity |
| 9 | Execute mandatory time-cap exits |
| 10 | Evaluate eligible fixed-checkpoint decisions |
| 11 | Process subsequent signal and pending-entry state |

For a simultaneous stop and target touch, execute the effective stop for the full remaining quantity and record `AMBIGUOUS_STOP_FIRST`.

For a gap through a stop, use the worse of the opening price and stop level. For a favorable target gap, use the target price without awarding extra favorable execution improvement.

Intrabar touches are booked at the execution bar's close timestamp. Opening gaps are booked at the opening timestamp.

Breakeven activates after TP1 using the actual modeled adverse entry fill. Round it using the inherited trail geometry. A revised stop becomes effective on the next execution bar.

ATR trailing uses:

- Contiguous finalized bars of the declared source frame.
- Wilder ATR with the declared period and lookback.
- Favorable high/low watermark since entry.
- Tighten-only ratcheting.
- No use of forming higher-frame bars.
- No retroactive stop on the bar that created a new trail level.

Insufficient required trail history during an open position is an execution-integrity failure.

Report ambiguous-touch rates. A rate above 10% requires explicit model-risk review before qualification.

## 4.6 Fixed checkpoint interface

Support checkpoints at 4H, 12H and 24H where strictly earlier than the template's maximum holding time.

```text
checkpoint(
    checkpoint_ms,
    immutable_entry_state,
    visible_position_state,
    causal_feature_view,
    frozen_policy
) -> CONTINUE | FLATTEN_NEXT_OPEN
```

A checkpoint sees only information available at that checkpoint. A flatten decision is scheduled for the next 5m opening after a full 5m delay. The protective stop remains active until flattening.

No checkpoint may:

- Increase exposure.
- Reopen a completed stage.
- Widen the initial or effective stop.
- Extend the registered maximum holding time.
- Access eventual MFE, terminal outcome or future funding.

A terminal checkpoint coinciding with the time cap is ignored. Mandatory time exit takes priority.

## 4.7 Friction model

Use the existing frozen scenario identifiers.

| Scenario | Fee per side | Slippage per side | Nominal round trip | Funding |
|---|---:|---:|---:|---|
| `S1_BASE` | 5.00 bps | 1.50 bps | 13.0 bps | Signed 1× |
| `S2_FRIC_1_5X` | 7.50 bps | 2.25 bps | 19.5 bps | Signed 1× |
| `S5_ADVERSE_FUNDING_1X` | 5.00 bps | 1.50 bps | 13.0 bps | Adverse only |

All entries, exits, partial targets, checkpoint exits and time exits use taker economics.

A 2 bps maker-on-target assumption is excluded from qualification. It may be studied later only as a separately identified execution diagnostic with evidence supporting passive-fill feasibility.

For any entry reference \(E\), exit reference \(X\), direction \(d\), and slippage fraction \(s\):

\[
E_f=E(1+ds)
\]

\[
X_f=X(1-ds)
\]

Charge commissions on actual fill notional.

For target fractions \(w_j\), \(\sum_jw_j=1\):

\[
r_{\mathrm{net}}=
\frac{d\sum_jw_j(X_{f,j}-E_f)}{D}
-\frac{f(E_f+\sum_jw_jX_{f,j})}{D}
+\sum_k F_{k,R}
\]

Do not deduct a separate nominal round-trip charge after applying these fill-level costs.

## 4.8 Funding accounting

Reuse `Cadence` and the signed funding arithmetic.

At settlement \(k\):

\[
F_{k,R}=-d\,r_k\,M_k\,Q_{k,\mathrm{remaining}}
\]

Here \(r_k\) is the actual settlement rate, \(M_k\) is the last causally available mark and \(Q_{k,\mathrm{remaining}}\) is the remaining normalized quantity.

S5 applies:

\[
F^{S5}_{k,R}=\min(0,F_{k,R})
\]

Apply this event by event before aggregation.

At exact timestamp equality:

- A newly opened position does not pay funding at its opening timestamp.
- A position fully closed by intrabar stop or target before boundary funding does not pay that settlement.
- A partially closed position pays on the remaining quantity only.
- A position closed by the scheduled time cap after boundary funding pays that settlement.
- A position closed by opening-gap logic must not be charged twice for the previous boundary.

Record each funding event's timestamp, rate, mark source, outstanding quantity, signed cash flow and applied cash flow.

Qualification requires the canonical observed mark series. Missing or stale required settlements and missing required marks fail closed. Existing last-closed-price proxy behavior remains available only for explicitly identified synthetic or sensitivity evidence.

---

# 5. D4 — Hybrid ML 2.0 anti-overfitting protocol

`ML-04`, `ML-05` and `ML-06` remain `PROPOSED_PLANNING_ID`.

A model has no research admission until its underlying strategy passes L1 and L2 and receives a separate Owner grant.

## 5.1 Chronological validation schedule

Use expanding chronological training with six non-overlapping validation folds.

All dates are UTC and right-exclusive.

| Fold | Expanding training before purge | Validation interval |
|---|---|---|
| WF1 | 2021-12-01 → 2023-05-01 | 2023-05-01 → 2023-11-01 |
| WF2 | 2021-12-01 → 2023-11-01 | 2023-11-01 → 2024-05-01 |
| WF3 | 2021-12-01 → 2024-05-01 | 2024-05-01 → 2024-11-01 |
| WF4 | 2021-12-01 → 2024-11-01 | 2024-11-01 → 2025-05-01 |
| WF5 | 2021-12-01 → 2025-05-01 | 2025-05-01 → 2025-11-01 |
| WF6 | 2021-12-01 → 2025-11-01 | 2025-11-01 → 2026-05-01 |

Initialization dates remain excluded from training labels.

Let \(H\) be the longest possible registered holding horizon across the compared policies and \(L=5\mathrm{m}\) the execution delay.

Define the conservative information interval of a candidate:

\[
I_i=[t_i,t_i+L+H]
\]

Use \(G=H+L\) for the purge and embargo width.

For validation interval \([V_0,V_1)\):

- Training candidates require \(t_i+G<V_0\).
- Validation candidates require \(t_i\ge V_0\) and \(t_i+G<V_1\).
- Remove the entire 48H candidate cluster if any of its members violates the training boundary.
- Fit every transform and model exclusively on the resulting training cohort.
- Validation feature histories may use causal observations before \(V_0\).
- Begin validation exposure flat and exclude candidates whose maximum horizon reaches the right boundary.

Apply the same exclusions to every compared arm. Excluded entry windows remain visible in coverage reporting.

Concatenate out-of-fold daily panels chronologically, without averaging equally weighted fold-level ratios.

## 5.2 Support and training discipline

Each model family requires:

| Requirement | Minimum |
|---|---:|
| L1 executed base clusters | 120 |
| Training clusters in each usable fold | 40 |
| Validation clusters per usable fold | 10 |
| Usable chronological folds | 5 of 6 |
| Total out-of-fold clusters | 80 |
| Fitted causal features | 3–5 |
| Initial registered feature count | 3 |

A fold cannot be dropped because its economics are unfavorable. Insufficient support is determined before fitting its outcome model. All six fold dispositions must appear in the report.

If a support requirement fails, leave the certified deterministic base unchanged.

For training:

1. Generate causal, occupancy-free candidate samples.
2. Use conservative maximum-horizon information intervals.
3. Compute inverse concurrency weights within the training fold.
4. Normalize weights to mean one.
5. Fit median, mean and standard deviation on training observations only.
6. Clip transformed values to ±6 standard deviations.
7. Use exactly the preregistered features, without target-driven feature selection.
8. Disable asset intercepts, asset interactions and automatic missingness flags in the initial v2 model.
9. Reject an unavailable required feature at inference and preserve the corresponding C0 behavior.

Reuse `fit_weighted_ridge` from the existing empirical model implementation. Extend the transformer with an explicitly versioned fixed-feature mode or select the frozen standardized base columns before fitting.

The legacy default C1 scorer includes a derivatives feature. The initial ML-04 comparator defined below has a different fixed feature vector, so reuse its train-only ranking operations without silently importing that feature.

The first registered model uses Ridge with \(\alpha=100\), an unpenalized intercept and no hyperparameter search.

Elastic-Net remains deferred unless a separately preregistered comparison establishes a genuine need.

## 5.3 Primary objective and statistical dominance

For an out-of-fold arm \(A\), define:

\[
\boxed{J(A)=\frac{1}{T}\sum_{d=1}^{T}x_{A,d}^{S1}}
\]

The unit is net marked R per scored calendar day, including no-trade days.

This objective penalizes indiscriminate trade rejection and preserves the economic consequences of altered holding periods and occupancy.

For comparator \(C\):

\[
\Delta J(A,C)=J(A)-J(C)
\]

A model must pass both comparisons:

\[
\Delta J(ML,C0)>0
\]

\[
\Delta J(ML,C1)>0
\]

Require all of the following:

- Primary 14-day paired bootstrap 80% lower bound above zero for both differences.
- Positive differences in at least four chronological folds for each comparator.
- Nonnegative aggregate S2 differences against both comparators.
- Positive S5 net daily expectancy.
- Marked drawdown no greater than 110% of C0 drawdown and within the inherited track ceiling.
- No regression of the inherited Track B portfolio-complement conditions where applicable.

Use centered one-sided paired block-bootstrap p-values. Apply Holm correction at familywise \(\alpha=0.10\) across all preregistered promotable comparisons in the Phase 3 cohort, including C1 versus C0.

Use the existing paired bootstrap arithmetic with the D1 seed, resample count and block lengths.

Report the 7-day and 28-day sensitivities, PSR, DSR, retention, turnover, largest cluster contribution and model coefficient stability. These cannot replace the primary objective.

### Deterministic fallback

If C1 beats C0 under its registered comparison and ML fails to beat both, select C1.

If neither improves C0, retain C0.

If multiple independently tested overlays pass, choose the one with the largest minimum paired 80% lower bound against its two comparators. Do not stack accepted overlays without a new joint protocol.

## 5.4 ML-04 — Conditional meta-labeling

The initial implementation is a sizing model. Never pool unrelated mechanism families.

Use this frozen three-feature vector at the original strategy decision:

\[
X_{04}=
\left[
d\cdot\text{taker_buy_imbalance},
\log(\text{rel_quote_volume_20}),
d\cdot\text{cvd_quote_norm_20}
\right]
\]

Require positive finite relative volume before taking its logarithm.

All features are Tier A and available across the proposed tradable universe.

Use the candidate's canonical S1 `EXIT_A` net R as the continuous training label.

| Arm | Sizing decision |
|---|---|
| C0 | 1.0R for every admissible base trade |
| C1 | 1.0R when the sum of the three training-standardized components is ≥0, otherwise 0.5R |
| ML-04 | 1.0R when predicted conditional net R is ≥0.05, otherwise 0.5R |

Keep the base entry, stop, targets, funding model and maximum holding time unchanged.

Do not optimize the sizing threshold or selection rate. The two-level size policy preserves exposure to the complete opportunity stream and makes the economic comparison transparent.

Report realized risk-weighted P&L alongside per-trade structural R. The primary objective uses realized allocated R.

## 5.5 ML-05 — Adaptive exits

### Stage 1 — Deterministic Exit-C1

Compare:

- C0, the certified base `EXIT_A_FIXED_TB_24H`.
- C1, `EXIT_STAGED_24H_V2` with a deterministic 12H checkpoint.

At 12H, if exposure remains, calculate:

\[
z_1=d(M_t-E)/D
\]

\[
z_2=d\cdot\text{taker_buy_imbalance}_t
\]

\[
z_3=(MFE_{\mathrm{visible},t}/D)-z_1
\]

Here \(MFE_{\mathrm{visible},t}\) is restricted to the path observed through the checkpoint.

C1 schedules a flatten when:

\[
z_1\le0\quad\text{or}\quad(z_2<0\ \text{and}\ z_3\ge1)
\]

Otherwise continue the registered staged exit.

### Stage 2 — Exit-ML

Use the same three causal checkpoint features, Ridge specification and staged execution template.

For a training checkpoint, simulate two counterfactual actions with the same known prior exposure:

- Flatten at the next eligible open.
- Continue under the registered deterministic residual exit.

Define the label:

\[
Y_{05}=R_{\mathrm{continue}}-R_{\mathrm{flatten}}
\]

Include all incremental fees, remaining-quantity funding and execution timing.

Continue when predicted \(Y_{05}>0\). Otherwise flatten.

Candidate labels are authored only within the appropriate training interval. Qualification requires full chronological replay of each policy, including changes in downstream occupancy.

The 4H/12H/24H interface is supported by Phase 0. The initial statistical experiment uses one 12H checkpoint, preventing checkpoint-time optimization.

No per-bar predictions, reinforcement learning, continuous exit optimization or learned stop widening are admitted.

## 5.6 CPCV diagnostic

Partition the complete DEV calendar into eight contiguous groups with boundaries:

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

Use `N=8`, `K=2`.

- 28 combinations.
- Seven reconstructed test paths.
- All assets assigned to the same calendar groups.
- Identical purging rules to chronological validation.
- Embargo future-side training observations for \(G\) following each held-out block.
- Exclude future-side training samples whose required feature history still reaches into the held-out block.

Assign combinations to seven paths using a deterministic round-robin perfect matching of the eight groups. Each path covers every group once.

Report path-level \(\Delta J\), median, worst path, positive fraction, maximum marked drawdown and coefficient dispersion.

CPCV is diagnostic because future-side training compromises strict deployment chronology. It cannot authorize a model rejected by chronological validation. A negative median path improvement or fewer than four positive paths triggers a documented stability warning.

## 5.7 L2_RECHECK

After choosing one arm using L1 alone, freeze:

- Feature definitions and preprocessing.
- Model coefficients and intercept.
- Thresholds.
- Checkpoint actions.
- Exit and sizing policy.
- All execution and risk parameters.

Refit on the complete eligible L1 training cohort once, using the selected fixed specification.

Evaluate the selected policy against the registered LINK C0 evidence. Reuse previously preserved C0 traces where permitted.

Require:

\[
J_{LINK,new}>0
\]

\[
J_{LINK,new}\ge0.90J_{LINK,C0}
\]

\[
MDD_{LINK,new}\le1.20MDD_{LINK,C0}
\]

Require at least 30 eligible LINK clusters and identical causal feature behavior. Report the change in S2 and adverse-funding performance.

A failed recheck vetoes that overlay. Retain the previously certified base if its original certification remains valid.

No model retraining, LINK calibration, threshold movement or alternative overlay selection follows the recheck.

## 5.8 ML-06 — Deterministic portfolio intelligence

### Stage 1 admission

Require at least two independently certified strategies with synchronized daily net correlation <0.30 and a valid common observation calendar.

Start with a deterministic risk allocator.

| Rule | Frozen proposal |
|---|---|
| Volatility window | Previous 90 completed UTC days |
| Correlation monitor | Previous 90 completed UTC days |
| Update cadence | Once per UTC day |
| Weighting | Inverse daily marked volatility |
| Maximum strategy weight | 60% |
| Minimum usable observations | 60 valid days |
| Correlation reduction | 50% haircut for members of pairs with rolling correlation ≥0.60 |
| Gross open initial risk | ≤1.0 portfolio R |
| Long initial-risk budget | ≤0.60 portfolio R |
| Short initial-risk budget | ≤0.60 portfolio R |
| Position conflict | One active portfolio position per symbol |

Calculate:

\[
u_i=\frac{1}{\max(\sigma_{i,90},0.01)}
\]

Normalize to one, cap at 60%, and iteratively distribute excess proportionally among uncapped strategies.

Use equal weights before sufficient rolling observations exist. Missing required source observations prevent an allocation update.

Apply correlation haircuts once per affected strategy. Do not redistribute the removed risk.

Apply the following portfolio drawdown multipliers using the prior completed day's marked equity.

| Drawdown from peak | New-entry risk multiplier |
|---|---:|
| <5R | 1.00 |
| ≥5R and <10R | 0.75 |
| ≥10R and <15R | 0.50 |
| ≥15R | 0.25 |

Apply the resulting weight to new entries only. Existing positions retain their registered stop and exit contracts.

For simultaneous opportunities, use frozen priority consisting of the primary strategy first, then ascending family ID and event ID. Divide each strategy allocation equally among its structurally tradable symbols. Reject exposure exceeding the remaining gross or same-direction budget.

No risk is automatically reassigned after rejection.

Compare the allocator against the same eligible strategies under static equal-risk allocation with identical execution and conflict rules.

### Stage 2 admission

Consider macro routing only when:

- At least three low-correlation certified mechanisms exist.
- The deterministic allocator has passed the same chronological comparison protocol against static diversification.
- A preregistered analysis identifies at least 20 distinct portfolio drawdown episodes and a persistent, economically material source of conditional risk.
- Candidate routing inputs are causal, production-computable and limited to three dimensions.
- The Owner separately authorizes the research.

Any Stage 2 routing candidate must beat both static diversification and deterministic Stage 1 on the same locked \(J\) objective with the Phase 3 statistical safeguards.

Macro routing is outside Phase 0–1 implementation.

---

# 6. D5 — Engine architecture and Phase 0 acceptance

## 6.1 Convergence decision

The existing NumPy replay kernel (`research/foundation:packages/quant_research/src/quant_research/ml_research/empirical/replay.py`) becomes the primary Research 2.0 execution kernel.

The existing Decimal simulator (`research/foundation:packages/quant_research/src/quant_research/simulator.py`) remains the B2 execution path and synthetic reference oracle.

The existing exit contracts (`research/foundation:packages/quant_research/src/quant_research/exit_contract.py`) remain the structural vocabulary for staged exits and trails.

P-02 supports this decision through reported synthetic throughput and memory advantages. Its 19 matched fixed-exit examples establish a narrow numerical reference. They do not establish staged, checkpoint, settlement-boundary or full historical parity.

### Proposed module structure

```text
quant_research/
├── existing research foundation
├── ml_data/
├── ml_research/empirical/
│   ├── contracts.py
│   ├── replay.py
│   ├── models.py
│   └── evaluation.py
└── v2/
    ├── __init__.py
    ├── contracts.py
    ├── feed.py
    ├── runner.py
    ├── metrics.py
    ├── ml_lab.py
    ├── ledger.py
    ├── exits/
    │   └── __init__.py
    └── alphas/
        └── __init__.py
```

Phase 0 delivers contracts, adapters, necessary shared numerical corrections and synthetic fixtures. Phase 1 introduces the six real strategy implementations.

No additional simulation engine, feature store, trainer, production package or framework dependency is required.

## 6.2 Public research interfaces

The following interfaces define the proposed contract. Type names represent new research-layer records unless an existing type is named explicitly.

| Module | Minimum interface |
|---|---|
| `contracts` | `PoolSpec`, `AlphaSpec`, `ExitSpecV2`, `ProtocolSpec`, `CoverageSummary`, `ExecutionTrace`, `RunResult`, `GateResult` |
| `feed` | `load_feed(pool, requirements) -> ResearchFeed` and `snapshot(symbol, decision_ms) -> CausalView` |
| `alphas` | `evaluate(view, spec) -> tuple[EntrySignal, ...]` |
| `exits` | `compile_exit(spec, entry_reference, causal_state) -> ExecutionPlan` |
| `runner` | `run_strategy(feed, alpha, protocol) -> RunResult` and `run_comparator(feed, protocol) -> RunResult` |
| `metrics` | `build_daily_panel`, `cluster_trades`, `bootstrap`, `evaluate_track_a`, `evaluate_track_b`, `evaluate_transfer` |
| `ml_lab` | `make_walk_forward_splits`, `make_cpcv_splits`, `fit_fold`, `evaluate_arms` |
| `ledger` | `register`, `start_exposure`, `close_exposure`, `verify_ledger` |

`CausalView` exposes a bounded immutable slice of eligible features and historical observations. It must not expose a future-indexable execution series to signal code.

`ExecutionTrace` must retain at least:

```text
event identity
symbol and direction
decision and actionable timestamps
raw entry reference and entry fill
initial hard stop and canonical risk distance
ordered partial and terminal fills
each fill's quantity, fee, reference and reason
ordered funding cash flows and remaining quantities
effective trail revisions
checkpoint decisions and execution timestamps
terminal state
occupancy disposition
ambiguity and coverage diagnostics
```

Legacy `ReplayedTradeOutcome` remains usable by its existing callers. Add trace support at the shared kernel boundary and derive compatible summaries from that trace.

Do not create a separate full-price-path implementation inside `v2/runner.py`.

## 6.3 Dual-source causal feed

Reuse:

- FeatureStoreReader (`research/foundation:packages/quant_research/src/quant_research/ml_data/feature_store/reader.py`)
- DataCatalog and readers (`research/foundation:packages/quant_research/src/quant_research/ml_data/readers.py`)
- Existing frame derivation, normalization, funding continuity and causal joins.
- `IndexedMarketSeries` for numerical execution.

The authorized evidence pins inherited for subsequent verification include:

| Artifact | SHA-256 or content identity |
|---|---|
| DATA-03 inventory | `904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe` |
| Feature-store manifest | `bc2a3cc48ed30a8350dce35889cf995f87978bc1ad509b5bc3d90577692dad44` |
| Feature-registry manifest | `bebe0e6f5cf4d0c656f8ddef15d94068db5b3967c57170d236f639dda7a144de` |
| Registry hash | `645dca17ac1c1cd2618a1a4ab07770a1e92a6d225fec569fc061abeed1a0d80c` |
| Reproducible content hash | `17ee3d63b8760d5759b850668aa723f43f14e52abc7903b3b0dc64d1d7fd7a03` |

These are prospective input-validation pins. A-00 did not open their underlying market stores.

### Pool behavior

| Pool | Feature access | Outcome access |
|---|---|---|
| L1 | BTC, ETH, SOL and required BTC context | Only under authorized research execution |
| L2 first exposure | Frozen LINK features and BTC context | Once for the registered frozen cohort |
| L2 recheck | Frozen model inputs and registered comparison evidence | Explicit separate verification |
| L3 | Unavailable in the ordinary adapter | Rejected |
| Synthetic | Locally generated fixtures only | Synthetic outcomes only |

Verify the pool and symbol allowlist before selecting partitions. Normal L1 execution must never scan LINK outcome data.

### Alignment requirements

For every ordinary research bar:

```text
open_ms < close_ms
close_ms == open_ms + declared_frame_width
close_ms <= available_ms
close_ms < HOLDOUT_CUTOFF_MS
available_ms < HOLDOUT_CUTOFF_MS
```

For a feature used at decision time:

```text
close_ms <= decision_ms
available_ms <= decision_ms
required auxiliary availability flags are valid
required age and settlement continuity checks pass
```

Validate funding event time and availability separately.

Require exact 5m execution continuity through every admitted candidate horizon. A missing bar invalidates the affected measurement. A shorter array must never be interpreted as a successful early time exit.

For F6, require exact aligned BTC frame closes. For F3 and F5, validate the relevant auxiliary source ages and historical availability semantics. Do not forward-fill through unsupported windows.

Project only necessary columns and frames. The feature store supplies causal feature values and clock metadata. The catalog supplies OHLCV, marks, funding and required auxiliary records.

### QA-A01 cutoff resolution

The logical research interval is half-open. An exclusive request endpoint equal to the cutoff is valid metadata.

The final eligible 5m closed bar is:

```text
2026-04-30T23:55:00Z
1777593300000
```

A bar opening at that timestamp closes at the cutoff and must be excluded from the admitted execution arrays.

Use manifest-bounded partitions and pre-projection timestamp selection where the raw partition could contain boundary observations. Do not load a mixed Holdout partition and subsequently rely on pandas filtering to establish authorization.

After normalization, independently validate `open_ms`, `close_ms`, `available_ms`, settlement timestamps and every maximum candidate horizon.

No caller-supplied override may raise the ordinary research cutoff.

## 6.4 LINK symbol support

The shared research `EntrySignal` invokes `records.validate_symbol`, which currently validates against the three-symbol legacy universe.

Make the minimum shared change:

- Add a research-supported-symbol constant containing BTC, ETH, SOL and LINK.
- Use it for research record and interface validation.
- Keep the existing three-symbol default universe for CLI defaults, legacy ingestion and normal L1 selection.
- Resolve actual pool membership separately in `v2/feed.py`.
- Preserve HYPE rejection in Research 2.0.
- Confirm no change to production symbol policy.

This avoids a second incompatible signal record while preventing LINK from entering default L1 workflows.

## 6.5 Linear-time daily MTM

Replace the current nested day-by-trade valuation scan with a chronological event sweep.

Maintain per symbol:

- Signed outstanding normalized quantity.
- Cumulative cash from entries, exits and funding.
- Cumulative fees.
- Last eligible mark.
- Active-position and exposure-day indicators.

For each fill \(j\), define \(\Delta q_j>0\) for a buy and \(\Delta q_j<0\) for a sell.

Update:

\[
Q_s\leftarrow Q_s+\Delta q_j
\]

\[
Cash\leftarrow Cash-\Delta q_jP_{f,j}-Fee_j
\]

At funding events:

\[
Cash\leftarrow Cash+Funding_j
\]

At the UTC day boundary:

\[
E_d=Cash_d+\sum_sQ_{s,d}M_{s,d}
\]

\[
x_d=E_d-E_{d-1}
\]

All quantities and economic flows are already expressed in canonical R-normalized units.

Use the latest eligible closed mark at each day boundary. Record and reject unsupported or stale marks while exposure remains open.

Process midnight events consistently:

- Prior-bar intrabar fills, prior-bar boundary funding and time exits belong to the ending day.
- New opening-gap events and new entries at midnight belong to the next day.

For the final DEV date, use the last eligible pre-cutoff snapshot. The maximum-horizon admission rule requires all positions to be flat before the cutoff.

Sort event traces once or merge their already ordered streams. Aggregate events into daily cash and signed-quantity deltas, then use cumulative sums and the pre-indexed daily marks.

Complexity after ordered execution traces are available is \(O(F+K+SD)\), with fills \(F\), funding events \(K\), symbols \(S\), and calendar days \(D\). With bounded exit stages, holding limits and universe size, this is \(O(N_{\mathrm{trades}}+N_{\mathrm{days}})\).

Use compensated accumulation where required.

The mandatory invariant is:

\[
\boxed{
\left|\sum_dx_d-\sum_i r_i\right|<10^{-12}R
}
\]

Test conservation separately for each symbol, scenario, strategy, comparison arm and combined portfolio.

## 6.6 Resource envelope

For the future Phase 0 worker contract, classify synthetic test and scale-benchmark batches under R5 Ordinary when they enter the shared heavy-workload class.

- Verify the pre-existing shared lock identity under the existing governance policy.
- Require `MemAvailable >= 640 MiB` after lock and before each batch.
- Below 1,200 MiB, require `SwapFree >= 512 MiB` and no sustained severe pressure.
- Sample process-group RSS. Treat 1,400 MiB as an advisory warning.
- Use `OPENBLAS_NUM_THREADS=1` and deterministic single-thread numerical execution for reference benchmarks.
- Process large datasets sequentially by symbol and feature frame.
- Never materialize all 65 features on all frames for every symbol unnecessarily.
- Stop on genuine resource failure, identity drift, unauthorized scope or integrity failure.

Record elapsed time and peak RSS for the P-02-equivalent synthetic scale. The historical P-02 timings are reference measurements. They do not become brittle machine-specific acceptance thresholds.

## 6.7 Phase 0 synthetic acceptance matrix

All tests below are mandatory. Phase 0 uses zero real market rows, zero empirical strategy trials, zero LINK outcome reads and zero Holdout reads.

| ID | Synthetic scenario | Acceptance |
|---|---|---|
| P0-01 | Existing offline research regression suite | All existing tests pass, including archive-contract and Base ABI compatibility |
| P0-02 | Frozen production files and exit contracts | All five protected B2 file identities and five archived exit hashes unchanged |
| P0-03 | Pool and symbol validation | L1 rejects LINK, authorized synthetic LINK works, HYPE rejected, L3 unavailable |
| P0-04 | Cutoff equality and override attempts | Every forbidden open, close, availability, event and horizon timestamp rejected |
| P0-05 | Full 53-month synthetic calendar | 1,612 reporting dates with correct final eligible close and explicit initialization |
| P0-06 | Gaps, duplicates, stale and delayed observations | Fail-closed execution or explicit known abstention, no invented observations |
| P0-07 | Canonical R and price grids | Exact tick geometry for four symbols, both directions, raw ATR and binding floor cases |
| P0-08 | Entry-delay and signal expiry | Exact +5m timestamp, no double delay, invalidated and expired entries excluded |
| P0-09 | Fixed exit parity | Reproduce matched reference scenarios plus long/short stop, TP and time-cap fixtures |
| P0-10 | Intrabar collisions and opening gaps | Exact agreed reason, price, timestamp and ambiguity flag |
| P0-11 | Multi-target partial fills | Exact fractions, residual quantity and conservation under one-bar multiple targets |
| P0-12 | Breakeven and ATR trails | Activation order, higher-frame closure, ratchet direction and next-bar visibility |
| P0-13 | Funding timing | Entry equality, terminal equality, interior events, cadence transitions and partial quantities |
| P0-14 | S1/S2/S5 costs | Independent expected fee, slippage and funding calculations agree |
| P0-15 | Fixed checkpoints | 4H/12H/24H hooks, delayed flatten, protection until execution and terminal precedence |
| P0-16 | Occupancy and simultaneous signals | Deterministic ordering, no overlapping position per strategy/symbol, causal suppression |
| P0-17 | Daily marked accounting | Partial realization, midnight events, remaining fees and funding correctly marked |
| P0-18 | Daily conservation | Absolute discrepancy strictly below `1e-12 R` for every tested aggregation |
| P0-19 | Cluster counts | Hand-derived 48H/72H/120H boundary fixtures, cross-symbol deduplication and non-transitive behavior |
| P0-20 | Statistical gates | Exact pass/fail equality tests, LOSO, L2WO, F6 exception, uncertainty and insufficient evidence |
| P0-21 | Track B | Known drawdown masks, signed correlation, zero variance, Calmar improvement and missing comparator |
| P0-22 | Transfer | Exact retention, absolute expectancy floor, support and negative-transfer veto cases |
| P0-23 | ML split integrity | Six WF folds, 28 CPCV combinations, seven paths, embargo and cluster leakage tests |
| P0-24 | ML transform integrity | Perturbing validation outcomes or future inputs cannot change previous fitted coefficients or decisions |
| P0-25 | Ledger | Zero initial count, selective increments, duplicate rejection, partial failure, crash and amendment behavior |
| P0-26 | Synthetic scale and reproducibility | Full P-02-equivalent scale, deterministic repeated results, bounded resource evidence |
| P0-27 | Production isolation | No protected-path changes, no legacy archive mutation, no new production dependency or external call |

### Numerical tolerances

For semantics shared with Decimal:

| Quantity | Acceptance |
|---|---|
| Symbol, direction, timestamps, reason and stage ordering | Exact |
| Rounded instrument prices | Exact integer tick units |
| Quantity fractions | Absolute error ≤`1e-14` |
| Per-trade net, gross and component R | Absolute error <`1e-12 R` |
| Synchronized daily panel against independent fixture | Maximum error <`1e-12 R` |
| Final conservation | Absolute error <`1e-12 R` |

Where Decimal lacks a feature, including adverse-only funding or checkpoint selection, use independently derived Decimal cash-flow fixtures with explicit expected results. Do not obtain expected values by calling the same implementation under test.

Include deterministic random-path differential coverage of at least 1,000 eligible synthetic trades across the four instruments, both directions and supported exit families.

Run targeted tests through the repository offline harness (`research/foundation:scripts/qa/run_offline.sh`), followed by the complete research test suite and scoped Ruff validation. Preserve the original regression suite and prohibit network access.

**Phase 0 exit gate:** every mandatory matrix row passed, independent opposite-family QA accepted, zero real strategy trials, and no unresolved accounting or boundary discrepancy.

---

# 7. D6 — L3 Holdout, Feature Parity and graduation

## 7.1 Portfolio freeze

L3 remains sealed throughout Phases 0–3.

Before any L3 access, freeze a single portfolio artifact containing:

- Strategy IDs, versions, entry rules, causal transforms and feature dependencies.
- Accepted ML policies, training cutoff, coefficients, preprocessing and checkpoint behavior.
- Exit contracts, canonical R, instrument geometry and execution precedence.
- Frozen symbol set and BTC-context dependencies.
- Portfolio weighting, correlation controls, directional caps, conflict priority and drawdown rules.
- Initial state and exact historical warmup requirements.
- Code commit, environment and deterministic seeds.
- Source inventory, feature registry and reproducibility identities.
- Exact L3 start, exclusive end, data-acquisition policy and missing-data handling.
- Primary performance metric, scenario and statistical decision rule.
- Single-use exposure identity, accountable Controller, named executor and independent reviewer.
- Evidence output locations and the approved failure disposition.

Any substantive artifact change before opening requires a new consistent freeze identity. No change is permitted after exposure.

### End timestamp

Set:

\[
C=\text{2026-05-01T00:00:00Z}
\]

Let \(F\) be the Owner's freeze timestamp. Define:

\[
E=\max(
\text{2027-05-01T00:00:00Z},
\operatorname{monthStartUTC}(F-7\text{ days})
)
\]

The Owner freezes this exact calculated endpoint in the grant.

If \(E\) is still in the future, wait for the interval to complete. The earliest proposed audit therefore covers twelve complete calendar months.

The seven-day allowance avoids choosing a final calendar month that is still subject to routine publication delays. No outcome-dependent extension or shortening is allowed.

This is a proposed design choice extending the briefing's existing accumulated Holdout. It preserves the complete sealed interval from May 2026 onward.

## 7.2 Closed-book materialization

Reuse the existing feature-store writer (`research/foundation:packages/quant_research/src/quant_research/ml_data/feature_store/writer.py`) and its normalization, derivation, join, readiness and checksum machinery.

A separate Phase 4 Holdout worker contract must provide an isolated bounded data context. The ordinary DEV adapter remains permanently incapable of reading L3.

The existing writer contains a research-boundary switch and the replay kernel includes hardcoded pre-cutoff clamps. Consequently, simply changing a command-line flag is insufficient and unsafe.

The Phase 4 design must:

1. Exercise the complete acquisition-to-verdict pipeline on synthetic post-cutoff timestamps before any real opening.
2. Verify the frozen source, model, protocol and portfolio identities.
3. Confirm that all required sources are available through approved acquisition routes and time bounds.
4. Record the single-use access transition before the first outcome-bearing opening.
5. Acquire only the authorized interval and required causal warmup, using a segregated Holdout root.
6. Preserve raw lineage, source hashes, availability clocks and conflicts.
7. Materialize required causal features through the existing writer in an isolated namespace with an explicit upper bound \(E\).
8. Preserve the original feature registry and monthly warmup convention. No fitting on L3.
9. Initialize the portfolio flat at \(C\), with pre-\(C\) causal history available for feature and risk initialization only.
10. Score the frozen portfolio once, requiring maximum candidate horizons strictly below \(E\).
11. Produce the predeclared verdict and sealed evidence without intermediate performance inspection.
12. Close the grant and isolate all Holdout material from ordinary research.

The current `min(requested_cutoff, HOLDOUT_CUTOFF_MS)` behavior must remain unchanged for ordinary research callers.

Any narrowly scoped period-aware replay extraction required for Phase 4 belongs to a separately reviewed implementation. Phase 0 must not expose a general research-boundary override.

## 7.3 Single primary L3 criterion

Use the complete frozen portfolio's S1 daily net marked R.

Let:

\[
J_{L3}=\frac{1}{T}\sum_{d=1}^{T}x_d^{S1}
\]

Apply the registered 14-day circular block bootstrap with 10,000 resamples.

The sole primary economic decision is:

\[
\boxed{q_{0.10}(J_{L3}^{*})>0}
\]

Report the corresponding 95% interval, total net R, marked drawdown, S2/S5 results, trade count, cluster support, per-symbol contributions and deviations from the L1 profile.

These diagnostics do not create alternative success criteria.

| Outcome | Disposition |
|---|---|
| Valid complete audit and positive primary lower bound | `L3_PORTFOLIO_PASS` |
| Valid complete audit and nonpositive primary lower bound | `L3_PORTFOLIO_FAIL` |
| Invalid source, incomplete execution or technical failure after exposure | `L3_CONSUMED_INCONCLUSIVE` |
| Failed preflight before the exposure marker | `HOLD_PRE_EXPOSURE` |

The first outcome-bearing read consumes the grant, including failed runs. An uncertain exposure must be treated as consumed.

After consumption, the interval permanently loses unseen status. No rerun to improve results, portfolio subdivision, alternative benchmark promotion or parameter adjustment is allowed.

A new independent temporal test would require a newly accumulated untouched future interval and a separate Owner decision.

## 7.4 Feature Parity graduation

The production target is the existing StrategyProtocol and associated contracts (`main:packages/quant_core/src/quant_core/strategy_contracts.py`).

During research, use offline adapter fixtures against the production ABI. No production source change is authorized.

A graduating implementation must expose:

```text
spec() -> StrategySpec

evaluate_cycle(
    eval_input: StrategyEvaluationInput
) -> StrategyEvaluationOutput
```

Pin:

- `QUANT_STRATEGY_SPEC_V1`
- `QUANT_STRATEGY_DATA_REQUIREMENTS_V1`
- `QUANT_STRATEGY_IDENTITY_V1`
- Code and dependency digests.
- Feature and model hashes.
- Decision cadence and timestamp offset.
- Initial governance ceiling `SHADOW_ONLY`.
- Observation identity `SHADOW_OBSERVATION`.

Use `DataRequirements` to declare exactly the required symbols, frames, warmup counts, funding history, OI requirements and certified OI availability.

Use the production canonical serialization functions with decimal-safe values. The adapter must be pure stdlib and must not import `quant_research`, NumPy, pandas, PyArrow or scikit-learn.

A Ridge overlay can be represented through immutable means, scales, feature ordering, intercept and coefficients, evaluated with standard-library arithmetic.

### Feature route requirements

| Family | Primary graduation requirement |
|---|---|
| F1 | Tier A OHLCV and reproducible EMA/ATR state |
| F2 | Tier A completed OHLCV and exact Donchian window |
| F3 | Certified OI publication timing, OI history and funding-derived crowding state |
| F4 | Tier A realized-volatility windows and Bollinger-width rank |
| F5 | Bounded mark/index historical series and distinct settlement carry history |
| F6 | Exact BTC alignment and lagged rolling beta |
| ML-04 | Confirmed quote-volume and taker-flow inputs |
| ML-05 | Causal position watermark, marks and checkpoint timing |

The current production collection manifest (`main:packages/quant_core/src/quant_core/plan_manifest.py`) exposes frame-specific warmups and a completed-bar grace policy.

Use:

\[
W_f=\max(80,\ W_{\mathrm{dependency},f},\ W_{\mathrm{normalizer},f})
\]

for applicable 60-plus-bar dependencies. Retain larger existing production windows.

The 80-bar value is a lower bound. It is insufficient for several proposed dependencies, including 168-bar ranks, 180-bar basis ranks and exact recursive initialization.

For deterministic Feature Parity:

- Reproduce the writer's configured warmup and seed convention using a bounded rolling cache or a verified persisted indicator state.
- Match monthly boundary behavior explicitly. The existing writer defaults to 300 bar warmup and 45 funding-event warmup.
- Preserve feature-specific minimum observations and the availability clock.
- Replay the exact lagged-beta definition for F6.
- Preserve settled-event counting for funding features.
- Maintain sufficient history for the rank reference and the underlying feature's own warmup.

For B1, a subsequent authorized engineering change may extend bounded cache history or same-host allowed windows. F5 additionally needs historical mark/index kline routes. The current premium-index snapshot cannot reproduce a rolling basis series.

The inspected transport contract (`main:packages/quant_transport/src/quant_transport/routes.py`) limits the present funding request to a three-day window and the OI history request to five 5m periods. Any route or budget change must be explicitly reviewed at graduation.

No spot-host expansion is required by these MVPs. Tier C remains excluded from every qualifying decision dependency.

### Numerical Feature Parity matrix

Use the same historically authorized pre-cutoff evidence and independent synthetic edge fixtures.

| Comparison | Acceptance |
|---|---|
| Symbol, frame, close and availability timestamps | Exact |
| Readiness, missingness, provenance and stale-input decisions | Exact |
| Continuous feature values | `abs(error) ≤ 1e-10 + 1e-8 × abs(reference)` |
| Discrete features and directional comparisons | Exact |
| Ranked features | Exact ordering and percentile semantics within numerical tolerance |
| Integer price and quantity grids | Exact |
| Strategy entry, side, invalidation and abstention decisions | 100% agreement |
| Selected ML sizing and checkpoint decisions | 100% agreement |
| Model predictions | Absolute error ≤`1e-9 R` |

Cover at least 1,000 valid decision points per graduating symbol and family, all available regime classes, monthly boundaries, warmup transitions, delayed OI, settlement transitions and threshold-adjacent synthetic fixtures.

One decision disagreement is a blocking parity failure, even if its numeric inputs fall within a generic floating-point tolerance.

## 7.5 L4 Forward Shadow

L4 requires separate Owner authorization for bounded public-market collection and shadow observation.

The resulting system remains advisory-only and `SHADOW_ONLY`. No account access, private fills or order submission is required.

### Duration and evidence requirements

| Evidence | Minimum |
|---|---:|
| Continuous valid observation period | 90 calendar days |
| Valid scheduled decision cycles | ≥99% |
| Matched completed shadow round trips | ≥30 per graduating strategy |
| Matched round trips per proposed tradable symbol | ≥5 |
| Distinct observed settlements per symbol | ≥30 |
| Normalized public-book cost samples | ≥500 per symbol |

Use one scheduled public-book observation cohort every four hours, aligned to an available approved market snapshot, plus natural shadow entry and exit events. Existing production request budgets remain binding.

If sample requirements remain unmet after 90 days, continue observation under the authorized observation scope, up to an initial 180-day review point. An unresolved shortfall produces `L4_INCONCLUSIVE`.

### Microstructure acceptance

For each graduating symbol:

- Compare virtual taker execution against contemporaneous bid/ask and available depth at the frozen modeled size.
- Require mean one-way implementation shortfall ≤2.0 bps and 95th percentile ≤5.0 bps.
- Require mean estimated round-trip fee-plus-slippage ≤14.0 bps under the primary 5 bps-per-side fee assumption.
- Require no unmodeled systematic adverse slippage exceeding 0.5 bps per side relative to S1.
- Require exact settlement-event identity and signed funding direction.
- Require funding cash-flow reconstruction error ≤0.10 bps of outstanding notional per settlement and cumulative discrepancy ≤0.01R per completed shadow trade.
- Require exact logical signal timestamp, side, eligibility and checkpoint agreement between the shadow adapter and a causal reference reconstruction from the same captured inputs.
- Require at least 99% of eligible decisions to be available before their prescribed +5m execution opportunity.
- Require zero unexplained duplicate shadow decisions, unauthorized requests or forming-bar decisions.

Public-book virtual execution provides modeled microstructure evidence. It cannot establish actual exchange fill quality or account-specific fees without separately authorized evidence.

Do not use short-window shadow profitability to override the historical economic decision.

### Graduation state

A successful portfolio must complete:

```text
L1 qualification
→ L2 certification
→ accepted optional ML or deterministic baseline
→ frozen portfolio
→ L3 portfolio pass
→ Feature Parity pass
→ L4 microstructure pass
→ independent qualification review
→ separate Owner registry and advisory decision
```

No intermediate state grants production activation, deployment, advisory eligibility or trading permission.

The research system must preserve Frozen B2 and the existing production rollback boundary.

---

# 8. Risks, assumptions and trade-offs register

| ID | Classification | Risk or assumption | Disposition |
|---|---|---|---|
| R01 | Locked | L1 has prior research exposure | Disclose in every result. Treat discovery and CV as development evidence |
| R02 | Proposed statistical default | The 100/80-cluster floors and 20R/15R ceilings have no Research 2.0 empirical calibration | Freeze prospectively and test gate arithmetic synthetically. Reconsider only through a new prospective protocol |
| R03 | Statistical limitation | Temporal clustering cannot remove common market dependence | Report holding overlap, regime slices, bootstrap and 72H/120H sensitivity |
| R04 | Statistical limitation | LINK is one asset sharing the same macro history | Restrict the conclusion to cross-asset transfer. Preserve L3 as the temporal examination |
| R05 | Historical eligibility | F3, F4, F5 and F6 share broad themes with prior research | Require documented independent information and mechanism differentiation before admission. Preserve closed trials |
| R06 | Blocking engineering | Partial funding and interim marked accounting are incorrect for the current staged replay | Correct the shared kernel and verify against independent fixtures in Phase 0 |
| R07 | Blocking engineering | Existing DEV boundary and daily-panel endpoint semantics differ | Adopt the half-open calendar contract and strict observable-timestamp guard |
| R08 | Model limitation | OHLC paths cannot establish true intrabar order | Conservative stop-first execution, ambiguity reporting and Forward Shadow |
| R09 | Modeling trade-off | Open-to-stop R excludes prospective friction | Include all realized friction in the numerator. Preserve cross-scenario geometry |
| R10 | Model limitation | Equal normalized R can conceal instrument-size constraints | Require separate quantity and notional feasibility at graduation |
| R11 | Blocking graduation | Recursive indicators and calendar warmup can diverge from production | Reproduce initialization and require exact decision parity |
| R12 | Blocking graduation | B1 market histories exceed present production transport windows | Authorize bounded same-host changes only after economic qualification |
| R13 | Statistical limitation | Low event density can prevent meaningful ML fitting | Maintain C0 and avoid forced model construction |
| R14 | Deferred option | Elastic-Net, additional structural variants, maker targets, alternative exits and macro routing | Separate prospective studies only |
| R15 | Proposed Phase 4 default | Twelve complete months delays the earliest Holdout examination | Preserve a longer single-use temporal sample and avoid outcome-dependent timing |
| R16 | Open authority gate | Current machine-readable registry was not independently located | Verify the actual authoritative registry before Runtime eligibility work |
| R17 | Governance | An accepted design could be mistaken for execution authority | Every subsequent stage remains separately admitted by the Owner |

The principal scientific risk is selection bias from repeated exploration. The chosen budget intentionally limits the opportunity to manufacture apparent performance through small variations. Its cost is a higher probability of abandoning a mechanism that might have succeeded under another configuration.

The principal engineering risk is a superficially fast replay engine whose intermediate exposure, funding or marked accounting differs from the reference. Phase 0 therefore prioritizes economic equivalence and chronological integrity over additional acceleration.

---

# 9. Phase 0–1 execution sequencing checklist

## 9.1 Gate A — Master blueprint acceptance

**Status:** Pending independent review and Owner approval.

- [ ] Gemini 4 Neon WEB independently reviews this exact blueprint.
- [ ] Verify the actual executor family for opposite-family QA.
- [ ] Reconcile the D1 statistical constants, exploration budget and transfer policy.
- [ ] Review F1–F6 for historical mechanism duplication and causal feature validity.
- [ ] Approve the canonical R geometry and quantity-aware settlement precedence.
- [ ] Review the ML split schedule, multiple-comparison treatment and deterministic fallbacks.
- [ ] Review the twelve-month L3 endpoint rule and one-use failure disposition.
- [ ] Sol WEB consolidates findings and records unresolved scientific disagreements.
- [ ] Owner approves the final versioned blueprint and separately admits any subsequent implementation.

No follow-on task automatically originates from this gate.

## 9.2 Phase 0 — `PKG-R20-PHASE0-V2-ADAPTER`

**Proposed objective:** Establish the complete synthetic measurement and qualification infrastructure.

**Source baseline:** `research/foundation @ ceb4b9d9575dc10c148e7f30df9b2b743119cfc8`.

**Proposed future write boundary:** The research package's new v2 modules, its tests, minimal shared research-symbol validation and the necessary existing empirical replay, model-transform and statistical helper extensions.

Preserve existing production packages, archived hashes, data stores, runtime configuration and documentation authority.

| Sequence | Deliverable | Exit condition |
|---|---|---|
| 0A | Frozen v2 contracts, geometry, pool rules and ledger schema | Identity, cutoff and accounting tests pass |
| 0B | Dual-source feed and LINK compatibility | Synthetic causal alignment and pool rejection pass |
| 0C | Unified NumPy execution trace, staged exits, trails and checkpoints | Decimal differential and independent cash-flow tests pass |
| 0D | Linear-time daily MTM | Full conservation and midnight accounting pass |
| 0E | Statistical qualification engine | Deterministic D1 gate fixtures pass |
| 0F | ML split and fixed-feature infrastructure | Leakage, purging and deterministic comparator fixtures pass |
| 0G | Synthetic scale benchmark and complete regression | All 27 matrix rows pass under R5 |
| 0H | Evidence handoff and independent QA | Opposite-family acceptance on exact candidate and Owner-controlled closeout |

The worker's future evidence package should contain:

- Base and candidate identities and bounded diff summary.
- Offline commands, exit codes, counts and Ruff results.
- Machine-readable Phase 0 acceptance matrix.
- Numerical parity and conservation evidence.
- Synthetic benchmark timing and sampled memory profile.
- Frozen B2 and archived exit-contract identity evidence.
- Ledger fixture and count-reconciliation results.
- Explicit zero-real-data, zero-live-call, zero-trial and zero-Holdout declarations.
- SHA-256 manifest for the delivered evidence.

Stop on protected-path drift, unexpected real-data access, failed causal integrity, unresolved parity differences, resource failure or ledger inconsistency.

The rollback boundary is the clean research baseline. No production rollback is involved.

## 9.3 Phase 1A — Outcome-free mechanism readiness

After Phase 0 acceptance and separate authorization:

- [ ] Verify data pins and historical availability semantics.
- [ ] Implement the six central MVPs and their twelve registered perturbations.
- [ ] Freeze all feature dependencies, parameters, invalidation rules and target regimes.
- [ ] Establish distinct scientific rationales relative to closed Research 1.0 hypotheses.
- [ ] Validate X-only signal generation, joint feature support, decision clocks and candidate cluster counts.
- [ ] Measure raw co-firing, F1/F4 separation and F2/F3 separation.
- [ ] Confirm C3 reconstruction feasibility without inspecting economic outcomes.
- [ ] Register the complete Phase 1 configuration cohort.

Do not inspect LINK outcomes. Do not convert feasibility counts into an efficacy claim.

## 9.4 Phase 1B — Bounded L1 discovery

Under an explicit outcome-bearing execution grant:

- [ ] Evaluate the maximum 18 candidate configurations and one C3 reference.
- [ ] Record every exposure in Ledger 2.0.
- [ ] Produce S1, S2 and S5 results from the common execution contract.
- [ ] Reconcile trade-level P&L and synchronized daily MTM.
- [ ] Produce regime, cluster, LOSO, drawdown, concentration and bootstrap evidence.
- [ ] Evaluate the fixed central candidates using the complete Track A criteria.
- [ ] Preserve every failed or inconclusive result.
- [ ] Confirm `M_2.0` remains zero for the designated exploration records.

No unregistered retries, parameter replacements or additional outcome variants.

## 9.5 Phase 1C — Portfolio complement and cohort freeze

- [ ] Select the prospective Track A primary using the registered ordering.
- [ ] Compute the complete correlation, co-firing and co-drawdown matrices.
- [ ] Evaluate Track B candidates against the frozen primary.
- [ ] Apply deterministic redundancy pruning.
- [ ] Produce the complete survivor and rejection register.
- [ ] Freeze the L2 cohort, exact hashes, transfer thresholds and comparison hierarchy simultaneously.
- [ ] Obtain independent scientific and leakage review.
- [ ] Request a separate Owner decision for Phase 2.

If there are no qualifying survivors, close Phase 1 without an L2 opening. Preserve the remaining sealed evidence.

---

# 10. Delivery disposition

| Item | A-00 disposition |
|---|---|
| D1–D6 blueprint | Delivered for independent review |
| Static source and governance inspection | Completed within the stated scope |
| P-01/P-02/P-03 artifact seals | 5/5 verified |
| Source, configuration and documentation writes | 0 |
| Branch or worktree changes | 0 |
| Real-data or Holdout reads | 0 |
| New empirical trials | 0 |
| Ledger increments | 0 |
| Live-provider or trading calls | 0 |
| Follow-on dispatches | 0 |
| Implementation tests | Not run under the design-only envelope |
| Independent QA | Pending |
| Owner blueprint acceptance | Pending |
| Phase 0 execution authorization | Not granted by this delivery |

**Recommended next gate:** Gemini 4 Neon WEB performs independent scientific, accounting and leakage review of `BLUEPRINT-QUANT-R20-A00-ASTRA63-V1`, with particular attention to the statistical support thresholds, historical mechanism independence, partial-fill funding precedence, chronological ML validation and single-use Holdout design.

The research architecture is specified sufficiently for a bounded Phase 0 implementation contract once those decisions are accepted. All existing authority, production-isolation and Holdout invariants remain in force.

