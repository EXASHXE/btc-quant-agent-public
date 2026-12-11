"""Frozen QNET_4H_24H_V1 estimators (Ridge + QuantileRegressor solver='highs') and nested purged CV.

Implements R1.1 §6 strictly:
- Conditional Mean Head: sklearn.linear_model.Ridge over alpha in {10, 50, 200, 1000}
- Conditional Quantile Heads: sklearn.linear_model.QuantileRegressor over q in {0.20, 0.50, 0.80},
  alpha in {0.005, 0.02, 0.05, 0.15}, solver='highs' (zero silent estimator swap!)
- Inverse-horizon-overlap sample weights w = 1/6
- Target winsorized to [-5.0, +5.0] strictly inside outer training folds (never in validation)
- Monotone rearrangement post-processing when q20 <= q50 <= q80 crosses (raw crossing rate logged)
- Nested 3-fold expanding purged inner CV (28h purge + 24h embargo) strictly inside outer training fold
- B1_NAIVE_DIST expanding per-symbol empirical mean & quantiles benchmark
"""

from __future__ import annotations

import importlib
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from .features import CausalLeakageError, FoldLocalPreprocessor, PoolingMode, RungName
from .gate2 import pinball_loss
from .protocol import (
    BAR_4H_MS,
    BASE_COST_RT,
    CORE_SYMBOLS,
    EMBARGO_MS,
    HURDLE_GRID_SIGMA,
    INNER_CV_FOLDS,
    MIN_TRAIN_ACTIVE_DAY_COVERAGE,
    OVERLAP_SAMPLE_WEIGHT,
    PURGE_MS,
    QUANTILE_ALPHAS,
    QUANTILE_LEVELS,
    QUANTILE_SOLVER,
    RIDGE_ALPHAS,
    TAIL_ASYMMETRY_DENOM_FLOOR,
    TAIL_ASYMMETRY_MIN_RATIO,
    TARGET_SIGMA_FLOOR,
    TARGET_TRAIN_WINSOR_BOUNDS,
)


class BlockedDependencyError(RuntimeError):
    """Raised when required scikit-learn or SciPy/HiGHS solver is unavailable."""

    status: str = "BLOCKED_DEPENDENCY"


def probe_solver_dependencies() -> dict[str, Any]:
    """Probe numpy/pandas/pyarrow/scipy/sklearn and fit minimal synthetic Ridge + HiGHS QR."""
    versions: dict[str, str | None] = {}
    missing: list[str] = []
    for mod_name in ("numpy", "pandas", "pyarrow", "scipy", "sklearn"):
        try:
            mod = importlib.import_module(mod_name)
            versions[mod_name] = str(getattr(mod, "__version__", "installed"))
        except ImportError:
            versions[mod_name] = None
            missing.append(mod_name)

    if missing:
        return {
            "status": "BLOCKED_DEPENDENCY",
            "python_executable": sys.executable,
            "python_version": sys.version.split()[0],
            "versions": versions,
            "missing_packages": missing,
            "highs_lp_ok": False,
            "ridge_smoke_ok": False,
            "quantile_highs_smoke_ok": False,
        }

    from scipy.optimize import linprog
    from sklearn.linear_model import QuantileRegressor, Ridge

    rng = np.random.default_rng(20261209)
    x_smoke = rng.normal(size=(72, 4))
    y_smoke = 0.4 * x_smoke[:, 0] - 0.25 * x_smoke[:, 1] + rng.normal(scale=0.15, size=72)
    w_smoke = np.full(72, OVERLAP_SAMPLE_WEIGHT, dtype=np.float64)

    lp_res = linprog([1.0, 2.0], A_ub=[[-1.0, -1.0]], b_ub=[-1.0], method=QUANTILE_SOLVER)
    ridge = Ridge(alpha=10.0).fit(x_smoke, y_smoke, sample_weight=w_smoke)
    ridge_pred = ridge.predict(x_smoke)

    qr_means: dict[str, float] = {}
    for q in QUANTILE_LEVELS:
        qr = QuantileRegressor(quantile=q, alpha=0.02, solver=QUANTILE_SOLVER)
        qr.fit(x_smoke, y_smoke, sample_weight=w_smoke)
        qr_means[f"q{round(q * 100):02d}"] = float(np.mean(qr.predict(x_smoke)))

    ok = (
        bool(lp_res.success)
        and bool(np.all(np.isfinite(ridge_pred)))
        and qr_means["q20"] <= qr_means["q50"] <= qr_means["q80"]
    )
    return {
        "status": "OK" if ok else "BLOCKED_DEPENDENCY",
        "python_executable": sys.executable,
        "python_version": sys.version.split()[0],
        "versions": versions,
        "missing_packages": [],
        "highs_lp_ok": bool(lp_res.success),
        "ridge_smoke_ok": bool(np.all(np.isfinite(ridge_pred))),
        "quantile_highs_smoke_ok": ok,
        "qr_smoke_means": qr_means,
    }


def _require_sklearn_solvers() -> tuple[Any, Any]:
    try:
        from sklearn.linear_model import QuantileRegressor, Ridge
    except ImportError as exc:
        raise BlockedDependencyError(
            "BLOCKED_DEPENDENCY: scikit-learn and SciPy/HiGHS are required for QNET_4H_24H_V1; "
            "silent estimator replacement is prohibited"
        ) from exc
    return Ridge, QuantileRegressor


def rearrange_monotone_quantiles(
    q20: np.ndarray,
    q50: np.ndarray,
    q80: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """Enforce q20 <= q50 <= q80 via row-wise sorting rearrangement and return raw crossing rate."""
    q20_a = np.asarray(q20, dtype=np.float64)
    q50_a = np.asarray(q50, dtype=np.float64)
    q80_a = np.asarray(q80, dtype=np.float64)
    crossed = (q20_a > q50_a) | (q50_a > q80_a) | (q20_a > q80_a)
    crossing_rate = float(np.mean(crossed)) if crossed.size > 0 else 0.0
    stacked = np.column_stack([q20_a, q50_a, q80_a])
    rearranged = np.sort(stacked, axis=1)
    return rearranged[:, 0], rearranged[:, 1], rearranged[:, 2], crossing_rate


def build_inner_expanding_purged_splits(
    decision_ms: np.ndarray,
    *,
    n_splits: int = INNER_CV_FOLDS,
    purge_ms: int = PURGE_MS,
    embargo_ms: int = EMBARGO_MS,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Construct nested expanding purged+embargoed splits strictly inside an outer training fold.

    Each split k uses training bars strictly < val_start - (purge_ms + embargo_ms) so zero
    24h label overlap or post-purge leakage occurs between inner train and inner validation.
    """
    unique_ts = np.sort(np.unique(decision_ms.astype(np.int64)))
    gap_ms = purge_ms + embargo_ms
    min_blocks = n_splits + 2
    if unique_ts.size < min_blocks * 6:
        raise CausalLeakageError(
            f"Outer training fold too short ({unique_ts.size} unique 4h timestamps) for "
            f"{n_splits}-fold purged inner CV"
        )

    # Reserve first 40% as minimum inner training anchor; divide remaining 60% into n_splits val windows
    anchor_idx = max(int(unique_ts.size * 0.40), 12)
    rem = unique_ts.size - anchor_idx
    chunk = rem // n_splits
    if chunk < 6:
        raise CausalLeakageError("Insufficient timestamps per inner validation split")

    splits: list[tuple[np.ndarray, np.ndarray]] = []
    for k in range(n_splits):
        val_lo_idx = anchor_idx + k * chunk
        val_hi_idx = unique_ts.size if k == n_splits - 1 else (anchor_idx + (k + 1) * chunk)
        val_start = int(unique_ts[val_lo_idx])
        val_end_incl = int(unique_ts[val_hi_idx - 1])
        inner_train_cutoff = val_start - gap_ms

        tr_mask = decision_ms < inner_train_cutoff
        va_mask = (decision_ms >= val_start) & (decision_ms <= val_end_incl)
        if int(np.sum(tr_mask)) < 18 or int(np.sum(va_mask)) < 6:
            continue
        # Assert strict inner purge+embargo separation
        if int(decision_ms[tr_mask].max()) >= val_start - gap_ms:
            raise CausalLeakageError("Inner CV split violated purge+embargo barrier")
        splits.append((np.flatnonzero(tr_mask), np.flatnonzero(va_mask)))

    if not splits:
        raise CausalLeakageError("Unable to build any valid purged inner CV splits")
    return splits


@dataclass(frozen=True, slots=True)
class B1NaiveDistBenchmark:
    """Fold-local empirical mean and {0.20, 0.50, 0.80} quantiles per symbol (B1_NAIVE_DIST)."""

    mean_by_symbol: Mapping[str, float]
    quantiles_by_symbol: Mapping[str, Mapping[float, float]]

    @classmethod
    def fit(cls, symbols: Sequence[str], y_train_unwinsorized: np.ndarray) -> B1NaiveDistBenchmark:
        sym_arr = np.asarray(symbols)
        y_arr = np.asarray(y_train_unwinsorized, dtype=np.float64)
        global_mean = float(np.mean(y_arr))
        global_q = {q: float(np.quantile(y_arr, q)) for q in QUANTILE_LEVELS}

        means: dict[str, float] = {}
        quants: dict[str, dict[float, float]] = {}
        for sym in CORE_SYMBOLS:
            mask = sym_arr == sym
            if np.any(mask):
                ys = y_arr[mask]
                means[sym] = float(np.mean(ys))
                quants[sym] = {q: float(np.quantile(ys, q)) for q in QUANTILE_LEVELS}
            else:
                means[sym] = global_mean
                quants[sym] = dict(global_q)
        return cls(mean_by_symbol=means, quantiles_by_symbol=quants)

    def predict(self, symbols: Sequence[str]) -> tuple[np.ndarray, dict[float, np.ndarray]]:
        n = len(symbols)
        mu = np.empty(n, dtype=np.float64)
        qs: dict[float, np.ndarray] = {q: np.empty(n, dtype=np.float64) for q in QUANTILE_LEVELS}
        for i, sym in enumerate(symbols):
            mu[i] = self.mean_by_symbol[sym]
            for q in QUANTILE_LEVELS:
                qs[q][i] = self.quantiles_by_symbol[sym][q]
        return mu, qs


@dataclass(frozen=True, slots=True)
class FoldPredictions:
    """Strictly out-of-fold predictions for one outer validation fold."""

    fold: str
    symbols: tuple[str, ...]
    decision_ms: np.ndarray
    mu_hat: np.ndarray
    q20: np.ndarray
    q50: np.ndarray
    q80: np.ndarray
    raw_crossing_rate: float
    selected_ridge_alpha: float
    selected_quantile_alpha: float
    selected_tau_train: float
    tau_coverage_floor_met: bool
    q_scale_train: float
    selected_pooled_features: tuple[str, ...]
    b1_mean: np.ndarray
    b1_quantiles: Mapping[float, np.ndarray]


def _evaluate_inner_hurdle_proxy(
    *,
    decision_ms: np.ndarray,
    sigma: np.ndarray,
    carry_bps_day: np.ndarray,
    mu_hat: np.ndarray,
    q20: np.ndarray,
    q50: np.ndarray,
    q80: np.ndarray,
    y_true: np.ndarray,
    tau: float,
) -> tuple[float, float]:
    """Compute inner-CV daily net MTM Sharpe proxy and active-day coverage for hurdle selection."""
    f_long = carry_bps_day * 1e-4
    f_short = -carry_bps_day * 1e-4

    e_long = (mu_hat * sigma - BASE_COST_RT - f_long) / sigma
    e_short = (-mu_hat * sigma - BASE_COST_RT - f_short) / sigma

    long_ok = (
        (e_long >= tau)
        & ((q50 * sigma) > BASE_COST_RT)
        & ((q80 / np.maximum(np.abs(q20), TAIL_ASYMMETRY_DENOM_FLOOR)) >= TAIL_ASYMMETRY_MIN_RATIO)
    )
    short_ok = (
        (e_short >= tau)
        & ((-q50 * sigma) > BASE_COST_RT)
        & ((np.abs(q20) / np.maximum(q80, TAIL_ASYMMETRY_DENOM_FLOOR)) >= TAIL_ASYMMETRY_MIN_RATIO)
    )

    direction = np.zeros(len(mu_hat), dtype=np.float64)
    both = long_ok & short_ok
    direction[long_ok & ~both] = 1.0
    direction[short_ok & ~both] = -1.0
    direction[both] = np.where(e_long[both] >= e_short[both], 1.0, -1.0)

    # Net return proxy strictly on inner-CV validation rows (zero outer-val access!)
    active = direction != 0.0
    gross_ret = direction * y_true * sigma
    funding_drag = np.where(direction > 0, f_long, np.where(direction < 0, f_short, 0.0))
    net_ret = np.where(active, (gross_ret - BASE_COST_RT - funding_drag) / sigma, 0.0)

    days = decision_ms // 86_400_000
    unique_days = np.unique(days)
    if unique_days.size == 0:
        return -1e9, 0.0

    daily_pnl = np.zeros(unique_days.size, dtype=np.float64)
    active_days = 0
    for idx, d in enumerate(unique_days):
        mask = days == d
        if np.any(active[mask]):
            active_days += 1
            # Scale overlapping 4h bar signals by 1/6 to approximate daily MTM return
            daily_pnl[idx] = float(np.sum(net_ret[mask]) * OVERLAP_SAMPLE_WEIGHT)

    coverage = active_days / float(unique_days.size)
    std = float(np.std(daily_pnl, ddof=1)) if daily_pnl.size > 1 else 0.0
    mean = float(np.mean(daily_pnl))
    sharpe = (mean / std) * math.sqrt(365.0) if std > 1e-12 else (0.0 if mean == 0.0 else np.sign(mean) * 1e-6)
    return sharpe, coverage


class QNetFoldModel:
    """Frozen QNET_4H_24H_V1 fold model (Ridge mean + HiGHS QuantileRegressor + inner purged CV)."""

    def __init__(
        self,
        *,
        fold: str,
        rung: RungName = "A4_CORE",
        pooling_mode: PoolingMode = "partial",
    ) -> None:
        self.fold = fold
        self.rung: RungName = rung
        self.pooling_mode: PoolingMode = pooling_mode
        self.preprocessor = FoldLocalPreprocessor(rung=rung, pooling_mode=pooling_mode)
        self._ridge: Any = None
        self._quantiles: dict[float, Any] = {}
        self._b1: B1NaiveDistBenchmark | None = None
        self.selected_ridge_alpha: float = RIDGE_ALPHAS[0]
        self.selected_quantile_alpha: float = QUANTILE_ALPHAS[0]
        self.selected_tau_train: float = HURDLE_GRID_SIGMA[0]
        self.tau_coverage_floor_met: bool = False
        self.q_scale_train: float = 1.0
        self._train_end_exclusive_ms: int = 0
        self._fitted: bool = False

    def fit(
        self,
        train_df: pd.DataFrame,
        y_train: np.ndarray,
        *,
        train_end_exclusive_ms: int,
    ) -> QNetFoldModel:
        """Fit strictly inside outer training fold using nested 3-fold purged inner CV."""
        Ridge, QuantileRegressor = _require_sklearn_solvers()

        if len(train_df) != len(y_train) or train_df.empty:
            raise CausalLeakageError("Training DataFrame and y_train length mismatch or empty")

        y_raw = np.asarray(y_train, dtype=np.float64)
        if not np.all(np.isfinite(y_raw)):
            raise CausalLeakageError("Non-finite y_train supplied to QNetFoldModel.fit")

        dec_ms = train_df["decision_ms"].to_numpy(dtype=np.int64)
        if int(dec_ms.max()) >= train_end_exclusive_ms:
            raise CausalLeakageError("Training fold exceeds train_end_exclusive_ms")
        self._train_end_exclusive_ms = int(train_end_exclusive_ms)

        # Fit B1_NAIVE_DIST on unwinsorized outer training target
        self._b1 = B1NaiveDistBenchmark.fit(train_df["symbol"].tolist(), y_raw)

        # Winsorize training targets strictly inside outer training fold [-5, +5]
        lo_y, hi_y = TARGET_TRAIN_WINSOR_BOUNDS
        y_wins = np.clip(y_raw, lo_y, hi_y)

        # Nested 3-fold expanding purged+embargoed inner CV strictly inside outer training fold
        inner_splits = build_inner_expanding_purged_splits(dec_ms)

        ridge_sse: dict[float, float] = {a: 0.0 for a in RIDGE_ALPHAS}
        ridge_oof: dict[float, dict[int, float]] = {a: {} for a in RIDGE_ALPHAS}
        q_pinball: dict[float, float] = {a: 0.0 for a in QUANTILE_ALPHAS}
        q_oof: dict[float, dict[float, dict[int, float]]] = {
            a: {q: {} for q in QUANTILE_LEVELS} for a in QUANTILE_ALPHAS
        }
        inner_val_indices: list[int] = []

        for tr_idx, va_idx in inner_splits:
            inner_tr_df = train_df.iloc[tr_idx]
            inner_va_df = train_df.iloc[va_idx]
            inner_cutoff = int(inner_tr_df["decision_ms"].max()) + BAR_4H_MS

            inner_prep = FoldLocalPreprocessor(rung=self.rung, pooling_mode=self.pooling_mode)
            inner_prep.fit(
                inner_tr_df,
                train_end_exclusive_ms=inner_cutoff,
                y_train=y_wins[tr_idx],
            )
            x_tr = inner_prep.transform(inner_tr_df, is_validation=False)
            x_va = inner_prep.transform(inner_va_df, is_validation=True)
            w_tr = np.full(len(tr_idx), OVERLAP_SAMPLE_WEIGHT, dtype=np.float64)
            y_tr_w = y_wins[tr_idx]
            y_va_raw = y_raw[va_idx]

            inner_val_indices.extend(int(i) for i in va_idx)

            for alpha_r in RIDGE_ALPHAS:
                m_r = Ridge(alpha=alpha_r).fit(x_tr, y_tr_w, sample_weight=w_tr)
                p_r = m_r.predict(x_va)
                ridge_sse[alpha_r] += float(np.sum((y_va_raw - p_r) ** 2))
                for orig_i, pred_v in zip(va_idx, p_r, strict=True):
                    ridge_oof[alpha_r][int(orig_i)] = float(pred_v)

            for alpha_q in QUANTILE_ALPHAS:
                split_pl = 0.0
                for q in QUANTILE_LEVELS:
                    m_q = QuantileRegressor(
                        quantile=q, alpha=alpha_q, solver=QUANTILE_SOLVER
                    ).fit(x_tr, y_tr_w, sample_weight=w_tr)
                    p_q = m_q.predict(x_va)
                    split_pl += pinball_loss(y_va_raw.tolist(), p_q.tolist(), q)
                    for orig_i, pred_v in zip(va_idx, p_q, strict=True):
                        q_oof[alpha_q][q][int(orig_i)] = float(pred_v)
                q_pinball[alpha_q] += split_pl / len(QUANTILE_LEVELS)

        self.selected_ridge_alpha = min(RIDGE_ALPHAS, key=lambda a: (ridge_sse[a], a))
        self.selected_quantile_alpha = min(QUANTILE_ALPHAS, key=lambda a: (q_pinball[a], a))

        # Select tau_train strictly on inner-CV OOF predictions (zero outer-fold tuning!)
        unique_inner_idx = sorted(set(inner_val_indices))
        idx_arr = np.asarray(unique_inner_idx, dtype=np.int64)
        mu_inner = np.asarray([ridge_oof[self.selected_ridge_alpha][i] for i in unique_inner_idx])
        q20_in_raw = np.asarray([q_oof[self.selected_quantile_alpha][0.20][i] for i in unique_inner_idx])
        q50_in_raw = np.asarray([q_oof[self.selected_quantile_alpha][0.50][i] for i in unique_inner_idx])
        q80_in_raw = np.asarray([q_oof[self.selected_quantile_alpha][0.80][i] for i in unique_inner_idx])
        q20_in, q50_in, q80_in, _ = rearrange_monotone_quantiles(q20_in_raw, q50_in_raw, q80_in_raw)

        sigma_in = np.maximum(
            train_df["realized_vol_24h_equiv"].to_numpy(dtype=np.float64)[idx_arr],
            TARGET_SIGMA_FLOOR,
        )
        carry_in = (
            train_df["funding_event_carry_bps_day"].to_numpy(dtype=np.float64)[idx_arr]
            if "funding_event_carry_bps_day" in train_df.columns
            else np.zeros(len(idx_arr), dtype=np.float64)
        )
        carry_in = np.where(np.isfinite(carry_in), carry_in, 0.0)

        feasible_taus: list[tuple[float, float]] = []
        all_taus: list[tuple[float, float, float]] = []
        for tau in HURDLE_GRID_SIGMA:
            sh, cov = _evaluate_inner_hurdle_proxy(
                decision_ms=dec_ms[idx_arr],
                sigma=sigma_in,
                carry_bps_day=carry_in,
                mu_hat=mu_inner,
                q20=q20_in,
                q50=q50_in,
                q80=q80_in,
                y_true=y_raw[idx_arr],
                tau=tau,
            )
            all_taus.append((tau, sh, cov))
            if cov >= MIN_TRAIN_ACTIVE_DAY_COVERAGE:
                feasible_taus.append((tau, sh))

        if feasible_taus:
            self.tau_coverage_floor_met = True
            self.selected_tau_train = max(feasible_taus, key=lambda t: (t[1], -t[0]))[0]
        else:
            self.tau_coverage_floor_met = False
            # Deterministic fallback: pick smallest hurdle (highest coverage), tie-break by Sharpe
            self.selected_tau_train = max(all_taus, key=lambda t: (t[2], t[1], -t[0]))[0]

        # Refit final preprocessor + Ridge + 3 HiGHS QuantileRegressors on full outer training fold
        self.preprocessor.fit(
            train_df,
            train_end_exclusive_ms=train_end_exclusive_ms,
            y_train=y_wins,
        )
        x_full = self.preprocessor.transform(train_df, is_validation=False)
        w_full = np.full(len(train_df), OVERLAP_SAMPLE_WEIGHT, dtype=np.float64)

        self._ridge = Ridge(alpha=self.selected_ridge_alpha).fit(
            x_full, y_wins, sample_weight=w_full
        )
        self._quantiles = {}
        for q in QUANTILE_LEVELS:
            self._quantiles[q] = QuantileRegressor(
                quantile=q,
                alpha=self.selected_quantile_alpha,
                solver=QUANTILE_SOLVER,
            ).fit(x_full, y_wins, sample_weight=w_full)

        # Compute training-fold median adverse 20% quantile magnitude (q_scale_train)
        adverse_mags = np.where(mu_inner >= 0.0, np.abs(q20_in), np.abs(q80_in))
        med_adv = float(np.median(adverse_mags)) if adverse_mags.size > 0 else 1.0
        self.q_scale_train = max(med_adv, 0.50)

        self._fitted = True
        return self

    def predict_validation(
        self,
        val_df: pd.DataFrame,
        *,
        expected_val_start_ms: int,
    ) -> FoldPredictions:
        """Score outer validation fold once with frozen scalers, weights, and tau_train."""
        if not self._fitted or self._b1 is None:
            raise RuntimeError("QNetFoldModel must be fitted before predict_validation")

        x_val = self.preprocessor.transform(
            val_df,
            is_validation=True,
            expected_val_start_ms=expected_val_start_ms,
        )
        mu_hat = np.asarray(self._ridge.predict(x_val), dtype=np.float64)
        q20_raw = np.asarray(self._quantiles[0.20].predict(x_val), dtype=np.float64)
        q50_raw = np.asarray(self._quantiles[0.50].predict(x_val), dtype=np.float64)
        q80_raw = np.asarray(self._quantiles[0.80].predict(x_val), dtype=np.float64)
        q20, q50, q80, crossing_rate = rearrange_monotone_quantiles(q20_raw, q50_raw, q80_raw)

        syms = tuple(str(s) for s in val_df["symbol"].tolist())
        b1_mu, b1_q = self._b1.predict(syms)

        return FoldPredictions(
            fold=self.fold,
            symbols=syms,
            decision_ms=val_df["decision_ms"].to_numpy(dtype=np.int64),
            mu_hat=mu_hat,
            q20=q20,
            q50=q50,
            q80=q80,
            raw_crossing_rate=crossing_rate,
            selected_ridge_alpha=self.selected_ridge_alpha,
            selected_quantile_alpha=self.selected_quantile_alpha,
            selected_tau_train=self.selected_tau_train,
            tau_coverage_floor_met=self.tau_coverage_floor_met,
            q_scale_train=self.q_scale_train,
            selected_pooled_features=self.preprocessor.summary.selected_pooled_features,
            b1_mean=b1_mu,
            b1_quantiles=b1_q,
        )
