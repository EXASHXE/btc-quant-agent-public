"""Gate 1..6 decision engine, circular block bootstrap, L1WO/LOSO, and authorization-gated runner.

Implements R1.1 §8-§9 and R1.2/R1.2.1 Gate 2 strictly:
- Exact 6 mandatory alpha gates (no extra gates, no duplicate Sharpe or 3/5 gate).
- Explicit INCONCLUSIVE separation (data-validity/observability/integrity/tie-ambiguity).
- Post-pass asset attribution classification ONLY (BROAD_CORE_CANDIDATE vs
  SCOPED_ASSET_SPECIALIST_CANDIDATE; post-hoc specialist promotion from failed arm prohibited).
- Strict authorization barrier: target construction & empirical evaluation are blocked
  in ML-03B (SYNTHETIC_ONLY mode) and require explicit future ML-03C Owner grant +
  atomic QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 reservation + locked protocol SHA-256.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal

import numpy as np
import pandas as pd

from .authorization import (
    EmpiricalAuthorizationGate,
    EmpiricalSourceBundle,
    FoldWindowConfig,
    SyntheticFixtureBundle,
    VerifiedEmpiricalCapability,
)
from .execution import (
    ActionDecision,
    Bar5m,
    FundingEvent,
    ReplayResult,
    build_b0_no_trade_decisions,
    build_b2_simple_drift_mom_decisions,
    build_b3_equal_risk_det_score_decisions,
    map_action_and_size,
    simulate_portfolio_replay_5m,
)
from .features import CausalLeakageError, OutcomeAccessBlockedError, PoolingMode, RungName
from .gate2 import (
    ExpectedEventManifest,
    Gate2IntegrityError,
    OofEvent,
    compute_campbell_thompson_r2_oos,
    compute_canonical_gate2_quintile_spread,
    compute_oof_pinball_skill_score,
    compute_synthetic_fixture_gate2_quintile_spread,
)
from .models import FoldPredictions, QNetFoldModel
from .protocol import (
    AMBIGUOUS_TIE_WARNING_THRESHOLD,
    BAR_5M_MS,
    BOOT_14D_ONE_SIDED_P_MAX,
    CANONICAL_HOLDOUT_CUTOFF_MS,
    CORE_SYMBOLS,
    DAILY_MTM_CONSERVATION_TOL,
    EXIT_DIAG_TIME_ID,
    EXIT_PRIMARY_ID,
    EXPECTED_FOLDS,
    HORIZON_MS,
    MAX_LOW_ACTIVITY_FOLDS_EXCLUSIVE,
    MAX_MARKED_DD_R,
    MIN_FOLD_ACTIVE_DAYS,
    MIN_POSITIVE_PRE_V15_WF_FOLDS,
    MIN_POSITIVE_V15_WF_FOLDS,
    MIN_TOTAL_ACTIVE_DISJOINT_DAYS,
    PRE_V15_WF_FOLDS,
    QUANTILE_LEVELS,
    TARGET_SIGMA_FLOOR,
    V15_WF_FOLDS,
)

Disposition = Literal["PASS_TO_STAGE2B_PROPOSAL", "FAIL_NO_STRATEGY_CHANGE", "INCONCLUSIVE"]


def _filter_admissible_panel(
    panel_df: pd.DataFrame,
    fold_windows: Sequence[FoldWindowConfig],
) -> pd.DataFrame:
    admissible_mask = pd.Series(False, index=panel_df.index)
    for fw in fold_windows:
        admissible_mask |= (panel_df["decision_ms"] >= fw.train_start_ms) & (
            panel_df["decision_ms"] < fw.train_end_exclusive_ms
        )
        admissible_mask |= (panel_df["decision_ms"] >= fw.val_start_ms) & (
            panel_df["decision_ms"] < fw.val_evaluable_end_exclusive_ms
        )
    return panel_df.loc[admissible_mask].reset_index(drop=True)


def _compute_unconditional_24h_target_arrays(
    anchor_df: pd.DataFrame,
    bars_5m_by_symbol: Mapping[str, Sequence[Bar5m]],
    *,
    holdout_cutoff_ms: int = CANONICAL_HOLDOUT_CUTOFF_MS,
) -> np.ndarray:
    """Private lowest-level forward target array constructor.

    MUST ONLY be called from construct_unconditional_24h_target after provenance and
    authorization verification succeeds.
    """
    bar_maps: dict[str, dict[int, Bar5m]] = {}
    for sym, bars in bars_5m_by_symbol.items():
        bmap = {b.open_ms: b for b in bars}
        for b in bars:
            if b.close_ms >= holdout_cutoff_ms:
                raise CausalLeakageError(
                    f"Target construction saw 5m bar touching holdout cutoff: close_ms={b.close_ms}"
                )
        bar_maps[sym] = bmap

    y = np.empty(len(anchor_df), dtype=np.float64)
    for idx, (_, row) in enumerate(anchor_df.iterrows()):
        sym = str(row["symbol"])
        t_ms = int(row["decision_ms"])
        horizon_end_ms = t_ms + HORIZON_MS
        if horizon_end_ms >= holdout_cutoff_ms:
            raise CausalLeakageError(
                f"Target horizon end {horizon_end_ms} touches/crosses holdout cutoff {holdout_cutoff_ms}"
            )
        bmap = bar_maps.get(sym, {})
        entry_bar = bmap.get(t_ms)
        exit_bar = bmap.get(horizon_end_ms - BAR_5M_MS)
        if entry_bar is None or exit_bar is None:
            raise CausalLeakageError(f"Missing 5m target bars for {sym} at decision_ms={t_ms}")
        if exit_bar.close_ms != horizon_end_ms:
            raise CausalLeakageError("Exit 5m bar close_ms mismatch with decision_ms + 86_400_000")
        sigma = max(float(row["realized_vol_24h_equiv"]), TARGET_SIGMA_FLOOR)
        y[idx] = math.log(float(exit_bar.close) / float(entry_bar.open)) / sigma
    return y


def construct_unconditional_24h_target(
    source_bundle: SyntheticFixtureBundle | EmpiricalSourceBundle | Any = None,
    *extra_args: Any,
    auth_gate: EmpiricalAuthorizationGate | None = None,
    empirical_capability: VerifiedEmpiricalCapability | None = None,
    fold_windows: Sequence[FoldWindowConfig] | None = None,
    holdout_cutoff_ms: int = CANONICAL_HOLDOUT_CUTOFF_MS,
    is_synthetic_fixture: bool | None = None,
) -> np.ndarray:
    """Construct occupancy-independent 24h vol-normalized log-return target y_{s,t}.

    y_{s,t} = ln(P_close_5m([t + 86_100_000, t + 86_400_000)) / P_open_5m([t, t + 300_000)))
              / max(realized_vol_24h_equiv(t), 0.0100)

    Fail-closed lowest boundary:
    - Rejects raw caller-supplied frames, positional legacy arguments, and caller boolean
      is_synthetic_fixture assertions BEFORE target computation.
    - Synthetic execution requires an authentic SyntheticFixtureBundle minted by the controlled
      package synthetic-fixture factory (re-verifying HMAC seals & content digests).
    - Empirical execution requires an EmpiricalSourceBundle + opaque VerifiedEmpiricalCapability
      minted by a genuine trusted verifier (permanently disabled in ML-03B).
    """
    if extra_args:
        raise OutcomeAccessBlockedError(
            "Raw caller-supplied (panel_df, bars_5m) arguments are prohibited; "
            "pass a verified SyntheticFixtureBundle or authorized EmpiricalSourceBundle",
            error_code="RAW_CALLER_FRAMES_PROHIBITED",
        )
    if is_synthetic_fixture is not None:
        raise OutcomeAccessBlockedError(
            "Caller boolean is_synthetic_fixture is NOT valid provenance proof; "
            "pass an authentic SyntheticFixtureBundle from create_synthetic_pilot_fixture()",
            error_code="CALLER_BOOLEAN_PROVENANCE_PROHIBITED",
        )
    if auth_gate is None:
        gate = EmpiricalAuthorizationGate(mode="SYNTHETIC_ONLY")
    elif type(auth_gate) is EmpiricalAuthorizationGate:
        gate = auth_gate
    else:
        raise OutcomeAccessBlockedError(
            "Invalid auth_gate type supplied to construct_unconditional_24h_target",
            error_code="INVALID_AUTH_GATE",
        )

    gate.assert_target_construction_allowed(
        source_bundle=source_bundle,
        empirical_capability=empirical_capability,
    )

    if fold_windows is not None:
        if tuple(fold_windows) != tuple(source_bundle.fold_windows):
            raise OutcomeAccessBlockedError(
                "fold_windows override does not match verified source_bundle.fold_windows",
                error_code="FOLD_WINDOWS_PROVENANCE_MISMATCH",
            )
        anchor_df = _filter_admissible_panel(source_bundle.panel_df, source_bundle.fold_windows)
    else:
        anchor_df = source_bundle.panel_df

    return _compute_unconditional_24h_target_arrays(
        anchor_df,
        source_bundle.bars_5m_by_symbol,
        holdout_cutoff_ms=holdout_cutoff_ms,
    )


def circular_block_bootstrap_mean(
    series: Sequence[float],
    *,
    block_size: int = 14,
    n_boot: int = 2000,
    seed: int = 20261209,
) -> dict[str, float]:
    """Deterministic circular block bootstrap for daily MTM mean, 95% CI, and one-sided p-value (H0: mean <= 0)."""
    arr = np.asarray(series, dtype=np.float64)
    n = arr.size
    if n == 0:
        return {"mean": 0.0, "ci95_low": 0.0, "ci95_high": 0.0, "one_sided_p": 1.0}
    obs_mean = float(np.mean(arr))
    b = max(1, min(int(block_size), n))
    n_blocks = math.ceil(n / b)
    rng = np.random.default_rng(seed)

    starts = rng.integers(0, n, size=(n_boot, n_blocks))
    offsets = np.arange(b, dtype=np.int64)[None, None, :]
    idx = (starts[:, :, None] + offsets) % n
    idx = idx.reshape(n_boot, n_blocks * b)[:, :n]
    boot_means = arr[idx].mean(axis=1)

    ci_lo = float(np.quantile(boot_means, 0.025))
    ci_hi = float(np.quantile(boot_means, 0.975))
    # One-sided test of H0: E[X] <= 0 using centered null distribution
    centered = boot_means - obs_mean
    p_one_sided = float(np.mean(centered >= obs_mean))
    return {
        "mean": obs_mean,
        "ci95_low": ci_lo,
        "ci95_high": ci_hi,
        "one_sided_p": p_one_sided,
    }


def compute_l1wo_sum_net_r(daily_mtm_r: Mapping[int, float]) -> tuple[float, int | None, float]:
    """Leave-One-Week-Out sum net R (R1.1 §8): drop single highest-contributing 7-day UTC calendar week."""
    if not daily_mtm_r:
        return 0.0, None, 0.0
    week_sums: dict[int, float] = {}
    for day_idx, val in daily_mtm_r.items():
        wk = int(day_idx) // 7
        week_sums[wk] = week_sums.get(wk, 0.0) + float(val)
    total = float(sum(week_sums.values()))
    best_wk = max(week_sums.keys(), key=lambda w: (week_sums[w], -w))
    best_contrib = week_sums[best_wk]
    return total - best_contrib, best_wk, best_contrib


def evaluate_six_mandatory_gates(
    *,
    holdout_reads: int,
    causal_violations: int,
    leakage_violations: int,
    gate2_spread_result: Mapping[str, Any],
    pinball_result: Mapping[str, Any],
    s1_replay: ReplayResult,
    s2_replay: ReplayResult,
    s5_replay: ReplayResult,
    b0_replay: ReplayResult,
    b2_replay: ReplayResult,
    require_authoritative_gate2: bool = True,
    tie_1m_sign_reversal: bool = False,
    bootstrap_n_boot: int = 2000,
    bootstrap_seed: int = 20261209,
) -> dict[str, Any]:
    """Evaluate R1.1 §9 compact 6 mandatory alpha gates + INCONCLUSIVE + post-pass attribution.

    Strictly rejects non-authoritative Gate 2 results when require_authoritative_gate2=True
    (enforcing F01/F02 separation between authoritative runner and synthetic fixture helpers).
    """
    if require_authoritative_gate2 and (
        gate2_spread_result.get("authoritative") is not True
        or gate2_spread_result.get("manifest_is_canonical") is not True
        or gate2_spread_result.get("tail_fraction") != 0.20
    ):
        raise Gate2IntegrityError(
            "Authoritative Gate 2+ evaluation rejected non-authoritative or non-canonical "
            "Gate 2 spread result",
            error_code="NON_AUTHORITATIVE_GATE2_RESULT",
        )

    # Fold net sums
    fold_net_r: dict[str, float] = {
        f: float(sum(s1_replay.daily_mtm_by_fold.get(f, {}).values())) for f in EXPECTED_FOLDS
    }
    fold_active_days: dict[str, int] = {
        f: int(s1_replay.active_days_by_fold.get(f, 0)) for f in EXPECTED_FOLDS
    }

    # INCONCLUSIVE checks (R1.1 §9.1)
    inconclusive_reasons: list[str] = []
    if holdout_reads != 0:
        inconclusive_reasons.append(f"holdout_reads={holdout_reads} != 0")
    if causal_violations != 0:
        inconclusive_reasons.append(f"causal_violations={causal_violations} != 0")
    if leakage_violations != 0:
        inconclusive_reasons.append(f"leakage_violations={leakage_violations} != 0")
    if s1_replay.mtm_conservation_abs_diff >= DAILY_MTM_CONSERVATION_TOL:
        inconclusive_reasons.append(
            f"mtm_conservation_abs_diff={s1_replay.mtm_conservation_abs_diff} >= 1e-12"
        )
    if s1_replay.active_disjoint_days_total < MIN_TOTAL_ACTIVE_DISJOINT_DAYS:
        inconclusive_reasons.append(
            f"active_disjoint_days_total={s1_replay.active_disjoint_days_total} < "
            f"{MIN_TOTAL_ACTIVE_DISJOINT_DAYS}"
        )
    low_activity_folds = [f for f in EXPECTED_FOLDS if fold_active_days[f] < MIN_FOLD_ACTIVE_DAYS]
    if len(low_activity_folds) >= MAX_LOW_ACTIVITY_FOLDS_EXCLUSIVE:
        inconclusive_reasons.append(
            f"folds_with_lt_{MIN_FOLD_ACTIVE_DAYS}_active_days={len(low_activity_folds)} "
            f"({low_activity_folds}) >= {MAX_LOW_ACTIVITY_FOLDS_EXCLUSIVE}"
        )
    if s1_replay.ambiguous_tie_rate > AMBIGUOUS_TIE_WARNING_THRESHOLD and tie_1m_sign_reversal:
        inconclusive_reasons.append(
            f"ambiguous_tie_rate={s1_replay.ambiguous_tie_rate:.4f} > 0.10 with 1m sign reversal"
        )

    # Gate 1: Integrity
    gate_1_pass = (
        holdout_reads == 0
        and causal_violations == 0
        and leakage_violations == 0
        and s1_replay.mtm_conservation_abs_diff < DAILY_MTM_CONSERVATION_TOL
    )

    # Gate 2: Forecast Validity
    pss = float(pinball_result["oof_avg_pinball_skill_score_vs_b1"])
    s_gate2 = float(gate2_spread_result["S_Gate2"])
    gate_2_pass = (pss > 0.0) and (s_gate2 > 0.0)

    # Gate 3: Net Economics (s1_base_mean_net_r > 0 sole primary sign gate + S2 > 0 + S5 > 0)
    gate_3_pass = (
        s1_replay.mean_net_r_per_trade > 0.0
        and s2_replay.sum_trade_net_r > 0.0
        and s5_replay.sum_trade_net_r > 0.0
    )

    # Gate 4: Incremental Lift vs B0_NO_TRADE (boot14d p <= 0.10) & vs B2_SIMPLE_DRIFT_MOM (> 0)
    common_days = sorted(
        set(s1_replay.daily_mtm_r.keys())
        | set(b0_replay.daily_mtm_r.keys())
        | set(b2_replay.daily_mtm_r.keys())
    )
    diff_b0 = [
        s1_replay.daily_mtm_r.get(d, 0.0) - b0_replay.daily_mtm_r.get(d, 0.0) for d in common_days
    ]
    diff_b2 = [
        s1_replay.daily_mtm_r.get(d, 0.0) - b2_replay.daily_mtm_r.get(d, 0.0) for d in common_days
    ]
    boot14_b0 = circular_block_bootstrap_mean(
        diff_b0, block_size=14, n_boot=bootstrap_n_boot, seed=bootstrap_seed
    )
    boot7_b0 = circular_block_bootstrap_mean(
        diff_b0, block_size=7, n_boot=bootstrap_n_boot, seed=bootstrap_seed + 1
    )
    boot14_b2 = circular_block_bootstrap_mean(
        diff_b2, block_size=14, n_boot=bootstrap_n_boot, seed=bootstrap_seed + 2
    )
    gate_4_pass = (
        boot14_b0["mean"] > 0.0
        and boot14_b0["one_sided_p"] <= BOOT_14D_ONE_SIDED_P_MAX
        and boot14_b2["mean"] > 0.0
    )

    # Gate 5: Temporal Stability & Outlier Resilience (>= 1/2 pre-v1.5-WF, >= 2/3 v1.5-WF, L1WO > 0)
    pos_pre_wf = sum(1 for f in PRE_V15_WF_FOLDS if fold_net_r[f] > 0.0)
    pos_v15_wf = sum(1 for f in V15_WF_FOLDS if fold_net_r[f] > 0.0)
    l1wo_sum, l1wo_best_wk, l1wo_best_contrib = compute_l1wo_sum_net_r(s1_replay.daily_mtm_r)
    gate_5_pass = (
        pos_pre_wf >= MIN_POSITIVE_PRE_V15_WF_FOLDS
        and pos_v15_wf >= MIN_POSITIVE_V15_WF_FOLDS
        and l1wo_sum > 0.0
    )

    # Gate 6: Risk Ceiling (Marked MaxDD <= 12.0R)
    gate_6_pass = s1_replay.marked_max_dd_r <= MAX_MARKED_DD_R

    gates = {
        "gate_1_integrity": gate_1_pass,
        "gate_2_forecast_validity": gate_2_pass,
        "gate_3_net_economics": gate_3_pass,
        "gate_4_incremental_lift": gate_4_pass,
        "gate_5_temporal_stability_and_outlier_resilience": gate_5_pass,
        "gate_6_risk_ceiling": gate_6_pass,
    }

    if inconclusive_reasons:
        disposition: Disposition = "INCONCLUSIVE"
    elif all(gates.values()):
        disposition = "PASS_TO_STAGE2B_PROPOSAL"
    else:
        disposition = "FAIL_NO_STRATEGY_CHANGE"

    # Per-symbol & LOSO attribution (post-pass classification ONLY; never rescues failed arm!)
    sym_net_r = {
        sym: float(sum(s1_replay.daily_mtm_by_symbol.get(sym, {}).values())) for sym in CORE_SYMBOLS
    }
    total_sym_r = float(sum(sym_net_r.values()))
    loso_net_r = {sym: total_sym_r - sym_net_r[sym] for sym in CORE_SYMBOLS}
    positive_core_symbols = sum(1 for v in sym_net_r.values() if v > 0.0)
    positive_loso = sum(1 for v in loso_net_r.values() if v > 0.0)

    attribution_class: str | None = None
    if disposition == "PASS_TO_STAGE2B_PROPOSAL":
        if positive_core_symbols >= 2 and positive_loso >= 2:
            attribution_class = "BROAD_CORE_CANDIDATE"
        elif positive_core_symbols == 1:
            dom_sym = max(CORE_SYMBOLS, key=lambda s: sym_net_r[s])
            dom_daily = s1_replay.daily_mtm_by_symbol.get(dom_sym, {})
            dom_l1wo, _, _ = compute_l1wo_sum_net_r(dom_daily)
            # Check dominant symbol fold stability via trades
            dom_fold_r = {f: 0.0 for f in EXPECTED_FOLDS}
            for t in s1_replay.trades:
                if t.symbol == dom_sym:
                    dom_fold_r[t.fold] += t.net_r
            dom_pre = sum(1 for f in PRE_V15_WF_FOLDS if dom_fold_r[f] > 0.0)
            dom_v15 = sum(1 for f in V15_WF_FOLDS if dom_fold_r[f] > 0.0)
            if dom_pre >= 1 and dom_v15 >= 2 and dom_l1wo > 0.0:
                attribution_class = f"SCOPED_ASSET_SPECIALIST_CANDIDATE:{dom_sym}"
            else:
                attribution_class = "CONCENTRATED_UNCLASSIFIED"
        else:
            attribution_class = "CONCENTRATED_UNCLASSIFIED"

    return {
        "disposition": disposition,
        "asset_attribution_post_pass_only": attribution_class,
        "inconclusive_reasons": inconclusive_reasons,
        "mandatory_gates": gates,
        "all_six_mandatory_gates_pass": all(gates.values()),
        "metrics": {
            "oof_avg_pinball_skill_score_vs_b1": pss,
            "S_Gate2": s_gate2,
            "s1_base_mean_net_r_per_trade": s1_replay.mean_net_r_per_trade,
            "s1_base_sum_net_r": s1_replay.sum_trade_net_r,
            "s1_base_annualized_daily_mtm_sharpe_reported_only": s1_replay.annualized_daily_mtm_sharpe,
            "s2_fric_1_5x_sum_net_r": s2_replay.sum_trade_net_r,
            "s5_adverse_funding_1x_sum_net_r": s5_replay.sum_trade_net_r,
            "paired_lift_vs_b0_boot14d": boot14_b0,
            "paired_lift_vs_b0_boot7d": boot7_b0,
            "paired_lift_vs_b2_boot14d": boot14_b2,
            "fold_net_r": fold_net_r,
            "fold_active_days": fold_active_days,
            "positive_pre_v15_wf_folds": pos_pre_wf,
            "positive_v15_wf_folds": pos_v15_wf,
            "l1wo_sum_net_r": l1wo_sum,
            "l1wo_dropped_week": l1wo_best_wk,
            "l1wo_dropped_week_r": l1wo_best_contrib,
            "marked_max_dd_r": s1_replay.marked_max_dd_r,
            "symbol_net_r": sym_net_r,
            "loso_net_r": loso_net_r,
            "mtm_conservation_abs_diff": s1_replay.mtm_conservation_abs_diff,
            "ambiguous_tie_rate": s1_replay.ambiguous_tie_rate,
        },
    }


class NativePilotRunner:
    """End-to-end QNET_4H_24H_V1 runner with fail-closed Synthetic vs Empirical separation.

    - Synthetic tests MUST call run_synthetic_fixture(fixture) with an authentic
      SyntheticFixtureBundle minted by create_synthetic_pilot_fixture().
    - Empirical runs MUST call run_empirical(source, capability=...) with an explicit
      EmpiricalSourceBundle and an opaque VerifiedEmpiricalCapability minted by a genuine
      trusted verifier (permanently disabled in ML-03B).
    - run_end_to_end() has NO permissive synthetic default and rejects omitted/ambiguous
      provenance, raw caller frames, and caller is_synthetic_fixture booleans before target
      construction.
    """

    def __init__(
        self,
        *,
        auth_gate: EmpiricalAuthorizationGate | None = None,
        rung: RungName = "A4_CORE",
        pooling_mode: PoolingMode = "partial",
    ) -> None:
        if auth_gate is None:
            self.auth_gate = EmpiricalAuthorizationGate(mode="SYNTHETIC_ONLY")
        elif type(auth_gate) is EmpiricalAuthorizationGate:
            self.auth_gate = auth_gate
        else:
            raise OutcomeAccessBlockedError(
                "Invalid auth_gate type supplied to NativePilotRunner",
                error_code="INVALID_AUTH_GATE",
            )
        self.rung: RungName = rung
        self.pooling_mode: PoolingMode = pooling_mode

    def run_synthetic_fixture(
        self,
        fixture: SyntheticFixtureBundle,
        *,
        bootstrap_n_boot: int = 500,
    ) -> dict[str, Any]:
        """Dedicated synthetic-only test entrypoint.

        Accepts ONLY a sealed SyntheticFixtureBundle created by the controlled package
        synthetic-fixture factory. Rejects real-source objects, raw frames, and forged bundles
        before target construction.
        """
        self.auth_gate.verify_synthetic_fixture(fixture)
        return self._run_verified_pipeline(
            source_bundle=fixture,
            execution_mode="SYNTHETIC",
            empirical_capability=None,
            bootstrap_n_boot=bootstrap_n_boot,
        )

    def run_empirical(
        self,
        source: EmpiricalSourceBundle,
        *,
        capability: VerifiedEmpiricalCapability | None = None,
        bootstrap_n_boot: int = 2000,
    ) -> dict[str, Any]:
        """Dedicated empirical execution entrypoint (FAIL-CLOSED in ML-03B).

        Requires an explicit EmpiricalSourceBundle and an opaque VerifiedEmpiricalCapability
        minted by a genuine trusted verifier. Rejects synthetic fixtures, raw frames, strings,
        booleans, and forged objects before target construction.
        """
        if isinstance(source, SyntheticFixtureBundle):
            raise OutcomeAccessBlockedError(
                "SyntheticFixtureBundle cannot be executed on the empirical entrypoint",
                error_code="SYNTHETIC_FIXTURE_NOT_EMPIRICAL",
            )
        if type(source) is not EmpiricalSourceBundle:
            raise OutcomeAccessBlockedError(
                "Empirical entrypoint requires an explicit EmpiricalSourceBundle",
                error_code="UNVERIFIED_EMPIRICAL_SOURCE",
            )
        verified_cap = self.auth_gate.verify_empirical_authorization(source, capability=capability)
        return self._run_verified_pipeline(
            source_bundle=source,
            execution_mode="EMPIRICAL",
            empirical_capability=verified_cap,
            bootstrap_n_boot=bootstrap_n_boot,
        )

    def run_end_to_end(
        self,
        *,
        source_bundle: SyntheticFixtureBundle | EmpiricalSourceBundle | None = None,
        empirical_capability: VerifiedEmpiricalCapability | None = None,
        panel_df: pd.DataFrame | None = None,
        bars_5m_by_symbol: Mapping[str, Sequence[Bar5m]] | None = None,
        funding_by_symbol: Mapping[str, Sequence[FundingEvent]] | None = None,
        fold_windows: Sequence[FoldWindowConfig] | None = None,
        manifest: ExpectedEventManifest | None = None,
        is_synthetic_fixture: bool | None = None,
        bootstrap_n_boot: int = 500,
    ) -> dict[str, Any]:
        """Fail-closed dispatcher requiring explicit verified provenance (zero permissive defaults).

        Omitted provenance/auth, caller-provided raw frames, or caller boolean
        is_synthetic_fixture assertions always fail closed before target construction.
        """
        if is_synthetic_fixture is not None:
            raise OutcomeAccessBlockedError(
                "Caller boolean is_synthetic_fixture is NOT valid provenance proof; "
                "use run_synthetic_fixture(create_synthetic_pilot_fixture(...)) for synthetic tests "
                "or run_empirical(source, capability=...) for authorized empirical runs",
                error_code="CALLER_BOOLEAN_PROVENANCE_PROHIBITED",
            )
        if any(
            arg is not None
            for arg in (panel_df, bars_5m_by_symbol, funding_by_symbol, fold_windows, manifest)
        ):
            raise OutcomeAccessBlockedError(
                "Raw caller-supplied frames/manifests cannot establish provenance; "
                "pass an authentic SyntheticFixtureBundle to run_synthetic_fixture() "
                "or an authorized EmpiricalSourceBundle to run_empirical()",
                error_code="RAW_CALLER_FRAMES_PROHIBITED",
            )
        if source_bundle is None:
            raise OutcomeAccessBlockedError(
                "Missing source_bundle provenance: NativePilotRunner.run_end_to_end fails closed "
                "when provenance or authorization is omitted",
                error_code="MISSING_SOURCE_PROVENANCE",
            )
        if type(source_bundle) is SyntheticFixtureBundle:
            if empirical_capability is not None:
                raise OutcomeAccessBlockedError(
                    "Ambiguous inputs: SyntheticFixtureBundle combined with empirical_capability",
                    error_code="AMBIGUOUS_PROVENANCE_AND_AUTHORIZATION",
                )
            return self.run_synthetic_fixture(source_bundle, bootstrap_n_boot=bootstrap_n_boot)
        if type(source_bundle) is EmpiricalSourceBundle:
            return self.run_empirical(
                source_bundle,
                capability=empirical_capability,
                bootstrap_n_boot=bootstrap_n_boot,
            )
        raise OutcomeAccessBlockedError(
            f"Unverified or ambiguous source_bundle type {type(source_bundle).__name__!r}",
            error_code="UNVERIFIED_SOURCE_PROVENANCE",
        )

    def _run_verified_pipeline(
        self,
        *,
        source_bundle: SyntheticFixtureBundle | EmpiricalSourceBundle,
        execution_mode: Literal["SYNTHETIC", "EMPIRICAL"],
        empirical_capability: VerifiedEmpiricalCapability | None,
        bootstrap_n_boot: int,
    ) -> dict[str, Any]:
        verified_mode = self.auth_gate.assert_target_construction_allowed(
            source_bundle=source_bundle,
            empirical_capability=empirical_capability,
        )
        if verified_mode != execution_mode:
            raise OutcomeAccessBlockedError(
                f"Execution mode mismatch: verified={verified_mode!r}, requested={execution_mode!r}",
                error_code="EXECUTION_MODE_PROVENANCE_MISMATCH",
            )
        is_synthetic = verified_mode == "SYNTHETIC"
        panel_df = source_bundle.panel_df
        bars_5m_by_symbol = source_bundle.bars_5m_by_symbol
        funding_by_symbol = source_bundle.funding_by_symbol
        fold_windows = source_bundle.fold_windows

        # Filter strictly to admissible train + evaluable validation windows (excluding right-censored F5 tail)
        admissible_panel = _filter_admissible_panel(panel_df, fold_windows)

        # Lowest-boundary provenance & capability re-verification immediately before target construction
        y_all = construct_unconditional_24h_target(
            source_bundle,
            auth_gate=self.auth_gate,
            empirical_capability=empirical_capability,
            fold_windows=fold_windows,
        )
        panel_with_y = admissible_panel.copy()
        panel_with_y["_y_unconditional"] = y_all

        oof_events: list[OofEvent] = []
        y_oof_all: list[float] = []
        mu_oof_all: list[float] = []
        b1_mu_all: list[float] = []
        model_q_all: dict[float, list[float]] = {q: [] for q in QUANTILE_LEVELS}
        b1_q_all: dict[float, list[float]] = {q: [] for q in QUANTILE_LEVELS}

        primary_decisions: list[ActionDecision] = []
        b0_decisions: list[ActionDecision] = []
        b2_decisions: list[ActionDecision] = []
        b3_decisions: list[ActionDecision] = []
        fold_diagnostics: dict[str, dict[str, Any]] = {}
        eval_days_set: set[int] = set()

        for fw in fold_windows:
            tr_mask = (panel_with_y["decision_ms"] >= fw.train_start_ms) & (
                panel_with_y["decision_ms"] < fw.train_end_exclusive_ms
            )
            va_mask = (panel_with_y["decision_ms"] >= fw.val_start_ms) & (
                panel_with_y["decision_ms"] < fw.val_evaluable_end_exclusive_ms
            )
            tr_df = panel_with_y.loc[tr_mask].sort_values(["decision_ms", "symbol"]).reset_index(drop=True)
            va_df = panel_with_y.loc[va_mask].sort_values(["decision_ms", "symbol"]).reset_index(drop=True)
            y_tr = tr_df["_y_unconditional"].to_numpy(dtype=np.float64)
            y_va = va_df["_y_unconditional"].to_numpy(dtype=np.float64)

            # Fit strictly on outer training fold (zero outer-val features or outcomes!)
            model = QNetFoldModel(fold=fw.fold, rung=self.rung, pooling_mode=self.pooling_mode)
            model.fit(
                tr_df.drop(columns=["_y_unconditional"]),
                y_tr,
                train_end_exclusive_ms=fw.train_end_exclusive_ms,
            )
            preds: FoldPredictions = model.predict_validation(
                va_df.drop(columns=["_y_unconditional"]),
                expected_val_start_ms=fw.val_start_ms,
            )

            # Collect OOF events and proper scoring arrays
            fold_active_decisions = 0
            fold_risk_sum = 0.0
            for idx in range(len(va_df)):
                sym = preds.symbols[idx]
                t_ms = int(preds.decision_ms[idx])
                eval_days_set.add(t_ms // 86_400_000)
                oof_events.append(
                    OofEvent(
                        fold=fw.fold,
                        symbol=sym,
                        decision_ms=t_ms,
                        mu_hat=float(preds.mu_hat[idx]),
                        y=float(y_va[idx]),
                    )
                )
                y_oof_all.append(float(y_va[idx]))
                mu_oof_all.append(float(preds.mu_hat[idx]))
                b1_mu_all.append(float(preds.b1_mean[idx]))
                model_q_all[0.20].append(float(preds.q20[idx]))
                model_q_all[0.50].append(float(preds.q50[idx]))
                model_q_all[0.80].append(float(preds.q80[idx]))
                for q in QUANTILE_LEVELS:
                    b1_q_all[q].append(float(preds.b1_quantiles[q][idx]))

                carry_val = (
                    float(va_df.iloc[idx]["funding_event_carry_bps_day"])
                    if "funding_event_carry_bps_day" in va_df.columns
                    else 0.0
                )
                dec = map_action_and_size(
                    fold=fw.fold,
                    symbol=sym,
                    decision_ms=t_ms,
                    mu_hat=float(preds.mu_hat[idx]),
                    q20=float(preds.q20[idx]),
                    q50=float(preds.q50[idx]),
                    q80=float(preds.q80[idx]),
                    realized_vol_24h_equiv=float(va_df.iloc[idx]["realized_vol_24h_equiv"]),
                    funding_event_carry_bps_day=carry_val,
                    tau_train=preds.selected_tau_train,
                    q_scale_train=preds.q_scale_train,
                )
                primary_decisions.append(dec)
                if dec.direction != 0:
                    fold_active_decisions += 1
                    fold_risk_sum += dec.risk_r

            # Matched-coverage baseline thresholds computed strictly on outer training fold
            # Compute training active fraction from primary model's own training predictions
            x_tr_frozen = model.preprocessor.transform(
                tr_df.drop(columns=["_y_unconditional"]), is_validation=False
            )
            tr_mu = model._ridge.predict(x_tr_frozen)
            tr_q20 = model._quantiles[0.20].predict(x_tr_frozen)
            tr_q50 = model._quantiles[0.50].predict(x_tr_frozen)
            tr_q80 = model._quantiles[0.80].predict(x_tr_frozen)
            tr_active = 0
            for idx in range(len(tr_df)):
                carry_val = (
                    float(tr_df.iloc[idx]["funding_event_carry_bps_day"])
                    if "funding_event_carry_bps_day" in tr_df.columns
                    else 0.0
                )
                d_tr = map_action_and_size(
                    fold=fw.fold,
                    symbol=str(tr_df.iloc[idx]["symbol"]),
                    decision_ms=int(tr_df.iloc[idx]["decision_ms"]),
                    mu_hat=float(tr_mu[idx]),
                    q20=float(tr_q20[idx]),
                    q50=float(tr_q50[idx]),
                    q80=float(tr_q80[idx]),
                    realized_vol_24h_equiv=float(tr_df.iloc[idx]["realized_vol_24h_equiv"]),
                    funding_event_carry_bps_day=carry_val,
                    tau_train=preds.selected_tau_train,
                    q_scale_train=preds.q_scale_train,
                )
                if d_tr.direction != 0:
                    tr_active += 1
            tr_active_frac = max(tr_active / max(len(tr_df), 1), 0.15)
            matched_risk = (fold_risk_sum / fold_active_decisions) if fold_active_decisions > 0 else 0.75

            b0_decisions.extend(build_b0_no_trade_decisions(va_df, fw.fold))
            b2_decisions.extend(
                build_b2_simple_drift_mom_decisions(
                    tr_df, va_df, fold=fw.fold, target_active_fraction=tr_active_frac, matched_risk_r=matched_risk
                )
            )
            b3_decisions.extend(
                build_b3_equal_risk_det_score_decisions(
                    tr_df, va_df, fold=fw.fold, target_active_fraction=tr_active_frac, matched_risk_r=matched_risk
                )
            )

            fold_diagnostics[fw.fold] = {
                "selected_ridge_alpha": preds.selected_ridge_alpha,
                "selected_quantile_alpha": preds.selected_quantile_alpha,
                "selected_tau_train": preds.selected_tau_train,
                "tau_coverage_floor_met": preds.tau_coverage_floor_met,
                "q_scale_train": preds.q_scale_train,
                "raw_crossing_rate": preds.raw_crossing_rate,
                "p_eff": len(preds.selected_pooled_features),
                "selected_pooled_features": list(preds.selected_pooled_features),
                "val_events": len(va_df),
                "val_active_signals": fold_active_decisions,
            }

        # Gate 2: Authoritative canonical OR explicit non-authoritative synthetic fixture
        if is_synthetic:
            assert isinstance(source_bundle, SyntheticFixtureBundle)
            gate2_spread = compute_synthetic_fixture_gate2_quintile_spread(
                oof_events, manifest=source_bundle.manifest
            )
        else:
            gate2_spread = compute_canonical_gate2_quintile_spread(oof_events)

        pinball_res = compute_oof_pinball_skill_score(y_oof_all, model_q_all, b1_q_all)
        r2_oos = compute_campbell_thompson_r2_oos(y_oof_all, mu_oof_all, b1_mu_all)

        all_eval_days = sorted(eval_days_set)
        s1_replay = simulate_portfolio_replay_5m(
            primary_decisions, bars_5m_by_symbol, funding_by_symbol,
            scenario_id="S1_BASE", exit_policy_id=EXIT_PRIMARY_ID, all_eval_days=all_eval_days,
        )
        s2_replay = simulate_portfolio_replay_5m(
            primary_decisions, bars_5m_by_symbol, funding_by_symbol,
            scenario_id="S2_FRIC_1_5X", exit_policy_id=EXIT_PRIMARY_ID, all_eval_days=all_eval_days,
        )
        s5_replay = simulate_portfolio_replay_5m(
            primary_decisions, bars_5m_by_symbol, funding_by_symbol,
            scenario_id="S5_ADVERSE_FUNDING_1X", exit_policy_id=EXIT_PRIMARY_ID, all_eval_days=all_eval_days,
        )
        s7_replay = simulate_portfolio_replay_5m(
            primary_decisions, bars_5m_by_symbol, funding_by_symbol,
            scenario_id="S7_DELAY_5M", exit_policy_id=EXIT_PRIMARY_ID, all_eval_days=all_eval_days,
        )
        time_diag_replay = simulate_portfolio_replay_5m(
            primary_decisions, bars_5m_by_symbol, funding_by_symbol,
            scenario_id="S1_BASE", exit_policy_id=EXIT_DIAG_TIME_ID, all_eval_days=all_eval_days,
        )
        b0_replay = simulate_portfolio_replay_5m(
            b0_decisions, bars_5m_by_symbol, funding_by_symbol,
            scenario_id="S1_BASE", exit_policy_id=EXIT_PRIMARY_ID, all_eval_days=all_eval_days,
        )
        b2_replay = simulate_portfolio_replay_5m(
            b2_decisions, bars_5m_by_symbol, funding_by_symbol,
            scenario_id="S1_BASE", exit_policy_id=EXIT_PRIMARY_ID, all_eval_days=all_eval_days,
        )
        b3_replay = simulate_portfolio_replay_5m(
            b3_decisions, bars_5m_by_symbol, funding_by_symbol,
            scenario_id="S1_BASE", exit_policy_id=EXIT_PRIMARY_ID, all_eval_days=all_eval_days,
        )

        decision_eval = evaluate_six_mandatory_gates(
            holdout_reads=0,
            causal_violations=0,
            leakage_violations=0,
            gate2_spread_result=gate2_spread,
            pinball_result=pinball_res,
            s1_replay=s1_replay,
            s2_replay=s2_replay,
            s5_replay=s5_replay,
            b0_replay=b0_replay,
            b2_replay=b2_replay,
            require_authoritative_gate2=not is_synthetic,
            bootstrap_n_boot=bootstrap_n_boot,
        )

        return {
            "evaluation_mode": (
                "SYNTHETIC_FIXTURE_END_TO_END" if is_synthetic else "AUTHORITATIVE_EMPIRICAL_ML03C"
            ),
            "provenance_kind": source_bundle.provenance.provenance_kind,
            "authoritative": not is_synthetic,
            "rung": self.rung,
            "pooling_mode": self.pooling_mode,
            "fold_diagnostics": fold_diagnostics,
            "gate2_spread": gate2_spread,
            "pinball": pinball_res,
            "campbell_thompson_r2_oos": r2_oos,
            "replays": {
                "S1_BASE": s1_replay,
                "S2_FRIC_1_5X": s2_replay,
                "S5_ADVERSE_FUNDING_1X": s5_replay,
                "S7_DELAY_5M": s7_replay,
                "EXIT_ML3_TIME_24H_DIAG": time_diag_replay,
                "B0_NO_TRADE": b0_replay,
                "B2_SIMPLE_DRIFT_MOM": b2_replay,
                "B3_EQUAL_RISK_DET_SCORE": b3_replay,
            },
            "decision": decision_eval,
        }
