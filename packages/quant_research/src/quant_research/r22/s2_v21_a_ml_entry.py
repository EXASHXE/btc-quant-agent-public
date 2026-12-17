"""V21-A-ML-ENTRY: Single-pass fast-kill ML-1 entry screen strictly vs Batch-Weight baseline.

Implements Astra Spec 1.6 expanding origin-grouped temporal CV:
  - Fold 1: 2023_H2   (trains on mature 2023_H1 origins)
  - Fold 2: 2024      (trains on mature 2023 origins)
  - Fold 3: 2025      (trains on mature 2023-2024 origins)
  - Fold 4: 2026_stub (trains on mature 2023-2025 origins)
  - Strict purge: origin_ms + 267_000_000 <= S and label_maturity_ms < S
  - >= 100 distinct origins per train fold; zero cross-fold origin_group_id leakage
  - Single pooled L2 Logistic (lambda = 0.01, unpenalized intercept, train-fold standardization,
    zero grid search) predicting Y = 1[adv_net_r > 0] from strictly causal t_0 inputs.
  - Strict fast-kill gate strictly against the causal Batch-Weight rule baseline.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .._common import ResearchError
from ..records import LookaheadError
from .s2_v15_exec_contracts import DEV_CUTOFF_MS, MS_DAY
from .s2_v15_exit_streams import load_readonly_mech_rows
from .s2_v15_short72_contracts import (
    ASSETS,
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
)

F1_F3_CACHE_DIR = Path(
    "/root/workspace/quant/evidence/PKG-R22-V20-B-PATH-20261217/feature_cache/frame=4h"
)

ML1_LAMBDA: float = 0.01
ML1_MIN_TRAIN_ORIGINS: int = 100

ML1_FOLDS: tuple[tuple[str, int, int], ...] = (
    (
        "2023_H2",
        int(datetime(2023, 7, 1, tzinfo=UTC).timestamp()) * 1000,
        int(datetime(2024, 1, 1, tzinfo=UTC).timestamp()) * 1000,
    ),
    (
        "2024",
        int(datetime(2024, 1, 1, tzinfo=UTC).timestamp()) * 1000,
        int(datetime(2025, 1, 1, tzinfo=UTC).timestamp()) * 1000,
    ),
    (
        "2025",
        int(datetime(2025, 1, 1, tzinfo=UTC).timestamp()) * 1000,
        int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()) * 1000,
    ),
    (
        "2026_stub",
        int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()) * 1000,
        OOS_72H_FULL_DAY_END_EXCL_MS,
    ),
)

M1_RAW_FEATURES: tuple[str, ...] = (
    "m1_atr_4h_pct",
    "m1_prior_comp_score",
    "m1_breakout_dist_12_atr",
    "m1_range_expansion_4h",
)

F1_F3_RAW_FEATURES: tuple[str, ...] = (
    "f1_spot_minus_perp_flow_3d_z",
    "f1_flow_price_response_resid",
    "f1_flow_dir_persistence_3d",
    "f2_cum_settled_funding_3d_bps",
    "f2_premium_vs_funding_dev_z",
    "f3_rel_ret_7d_vol_adj",
    "f3_universe_dir_breadth_7d",
)

ML1_FEATURE_NAMES: tuple[str, ...] = (
    "same_side_batch",
    "m1_atr_4h_pct",
    "m1_prior_comp_score",
    "m1_breakout_dist_12_atr_signed",
    "m1_range_expansion_4h",
    "f1_spot_minus_perp_flow_3d_z_signed",
    "f1_flow_price_response_resid_signed",
    "f1_flow_dir_persistence_3d_signed",
    "f2_cum_settled_funding_3d_bps_signed",
    "f2_premium_vs_funding_dev_z_signed",
    "f3_rel_ret_7d_vol_adj_signed",
    "f3_universe_dir_breadth_7d_signed",
)


@dataclass(frozen=True)
class L2LogisticFit:
    intercept: float
    weights: np.ndarray  # float64[D]
    mean: np.ndarray  # float64[D]
    std: np.ndarray  # float64[D]
    iterations: int
    grad_inf_norm: float

    def predict_proba(self, x: np.ndarray) -> np.ndarray:
        z = _standardize_apply(x, self.mean, self.std)
        logits = np.clip(self.intercept + z @ self.weights, -35.0, 35.0)
        return 1.0 / (1.0 + np.exp(-logits))


def _standardize_fit(x_train: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    x = np.asarray(x_train, dtype=np.float64)
    all_nan = np.isnan(x).all(axis=0)
    mean = np.where(all_nan, 0.0, np.nanmean(np.where(all_nan, 0.0, x), axis=0))
    std = np.where(all_nan, 1.0, np.nanstd(np.where(all_nan, 0.0, x), axis=0))
    std = np.where(std > 1e-12, std, 1.0)
    return _standardize_apply(x, mean, std), mean, std


def _standardize_apply(x: np.ndarray, mean: np.ndarray, std: np.ndarray) -> np.ndarray:
    z = (np.asarray(x, dtype=np.float64) - mean) / std
    return np.nan_to_num(z, nan=0.0, posinf=0.0, neginf=0.0)


def fit_l2_logistic(
    x_train: np.ndarray,
    y_train: np.ndarray,
    *,
    lam: float = ML1_LAMBDA,
    max_iter: int = 100,
    tol: float = 1e-12,
) -> L2LogisticFit:
    """Exact deterministic Newton-Raphson L2 logistic regression (unpenalized intercept).

    Minimizes:
        (1 / N) * sum_i [log(1 + exp(b + z_i^T w)) - y_i * (b + z_i^T w)] + (lam / 2) * ||w||_2^2
    where z is standardized strictly using x_train statistics.
    """
    if lam <= 0.0:
        raise ResearchError(f"L2 penalty lam must be positive, got {lam!r}")
    z, mean, std = _standardize_fit(x_train)
    y = np.asarray(y_train, dtype=np.float64)
    n, d = z.shape
    if n < 2 or len(y) != n:
        raise ResearchError("Invalid training data shape for L2 logistic")

    z_aug = np.column_stack((np.ones(n, dtype=np.float64), z))
    theta = np.zeros(d + 1, dtype=np.float64)
    p_bar = float(np.clip(y.mean(), 1e-6, 1.0 - 1e-6))
    theta[0] = float(np.log(p_bar / (1.0 - p_bar)))
    pen_diag = np.array([0.0] + [lam] * d, dtype=np.float64)

    def _loss(th: np.ndarray) -> float:
        eta = z_aug @ th
        # Numerically stable log(1 + exp(eta)) - y * eta
        ll = np.where(eta >= 0.0, eta + np.log1p(np.exp(-eta)), np.log1p(np.exp(eta))) - y * eta
        return float(ll.mean() + 0.5 * lam * np.dot(th[1:], th[1:]))

    grad_norm = float("inf")
    it = 0
    for it in range(1, max_iter + 1):
        eta = np.clip(z_aug @ theta, -35.0, 35.0)
        p = 1.0 / (1.0 + np.exp(-eta))
        grad = (z_aug.T @ (p - y)) / n + pen_diag * theta
        grad_norm = float(np.max(np.abs(grad)))
        if grad_norm < tol:
            break
        w_diag = np.maximum(p * (1.0 - p), 1e-12)
        hess = (z_aug.T * w_diag) @ z_aug / n + np.diag(pen_diag)
        # Tiny diagonal jitter on intercept only if degenerate
        hess[0, 0] += 1e-12
        step = np.linalg.solve(hess, grad)
        cur_loss = _loss(theta)
        slope = float(np.dot(grad, step))
        alpha = 1.0
        while alpha >= 1e-8:
            cand = theta - alpha * step
            if _loss(cand) <= cur_loss - 1e-4 * alpha * slope:
                theta = cand
                break
            alpha *= 0.5
        else:
            theta = theta - alpha * step

    return L2LogisticFit(
        intercept=float(theta[0]),
        weights=theta[1:].copy(),
        mean=mean,
        std=std,
        iterations=it,
        grad_inf_norm=grad_norm,
    )


def block_se_stats(origin_ms: np.ndarray, values: np.ndarray, block_days: int) -> dict[str, Any]:
    """Cluster-robust mean, SE, and t-statistic over contiguous UTC calendar blocks."""
    t = np.asarray(origin_ms, dtype=np.int64)
    v = np.asarray(values, dtype=np.float64)
    n = len(v)
    if n == 0:
        return {"n": 0, "blocks": 0, "mean": None, "se": None, "t_stat": None}
    mean = float(np.mean(v))
    block_ms = block_days * MS_DAY
    _, inv = np.unique(t // block_ms, return_inverse=True)
    block_sums = np.bincount(inv, weights=v - mean)
    n_blocks = len(block_sums)
    if n_blocks < 2:
        return {"n": n, "blocks": n_blocks, "mean": mean, "se": None, "t_stat": None}
    se = float(np.linalg.norm(block_sums) / n * np.sqrt(n_blocks / (n_blocks - 1)))
    t_stat = float(mean / se) if se > 0.0 else None
    return {"n": n, "blocks": n_blocks, "mean": mean, "se": se, "t_stat": t_stat}


def build_ml1_dataset(
    origins_df: pd.DataFrame,
    diag_df: pd.DataFrame,
    *,
    f1_f3_cache_dir: Path = F1_F3_CACHE_DIR,
) -> pd.DataFrame:
    """Join the 889 filled ADVERSE_PROXY origins with strictly causal M1 and F1-F3 t_0 features."""
    adv_diag = diag_df[
        (diag_df["cost_profile"] == "ADVERSE_PROXY") & (diag_df["path_kind"] == "FROZEN")
    ][["origin_id", "resolution_ms", "net_r", "gross_r", "friction_r", "exit_reason"]].copy()
    base = origins_df.merge(adv_diag, on="origin_id", how="inner", validate="one_to_one")
    if len(base) != len(origins_df):
        raise ResearchError("Mismatch joining origins with ADVERSE_PROXY FROZEN diagnostics")

    # Load M1 features from read-only MECH rows and F1-F3 features from 4H Parquet cache
    mech_map: dict[tuple[str, int], dict[str, float]] = {}
    f13_map: dict[tuple[str, int], dict[str, float]] = {}
    for asset in ASSETS:
        mrows, _ = load_readonly_mech_rows(asset)
        for r in mrows:
            if r.decision_ms >= DEV_CUTOFF_MS:
                raise LookaheadError(f"MECH feature reaches Holdout on {asset}")
            mech_map[(asset, int(r.decision_ms))] = {
                k: float(r.features[k]) if r.features.get(k) is not None else float("nan")
                for k in M1_RAW_FEATURES
            }
        fc_path = f1_f3_cache_dir / f"{asset}.parquet"
        fc = pq.ParquetFile(fc_path).read().to_pandas()
        if (fc["available_ms"] > fc["decision_ms"]).any():
            raise LookaheadError(f"F1-F3 cache available_ms > decision_ms on {asset}")
        if (fc["decision_ms"] >= DEV_CUTOFF_MS).any() or (fc["close_ms"] >= DEV_CUTOFF_MS).any():
            raise LookaheadError(f"F1-F3 cache reaches Holdout on {asset}")
        for row in fc.itertuples(index=False):
            dec_ms = int(row.decision_ms)
            avail_ms = int(row.available_ms)
            if avail_ms > dec_ms:
                raise LookaheadError(f"F1-F3 availability leak at {asset} {dec_ms}")
            f13_map[(asset, dec_ms)] = {k: float(getattr(row, k)) for k in F1_F3_RAW_FEATURES}

    records: list[dict[str, Any]] = []
    for row in base.itertuples(index=False):
        key = (str(row.symbol), int(row.origin_ms))
        if key not in mech_map:
            raise ResearchError(f"Missing M1 features for {key}")
        if key not in f13_map:
            raise ResearchError(f"Missing F1-F3 cache row for {key}")
        mf = mech_map[key]
        ff = f13_map[key]
        s = float(row.side)
        records.append(
            {
                "origin_id": str(row.origin_id),
                "origin_group_id": int(row.origin_group_id),
                "symbol": str(row.symbol),
                "side": int(row.side),
                "origin_ms": int(row.origin_ms),
                "label_maturity_ms": int(row.resolution_ms),
                "adv_net_r": float(row.net_r),
                "y_win": int(float(row.net_r) > 0.0),
                "same_side_batch": float(row.same_side_batch),
                "m1_atr_4h_pct": mf["m1_atr_4h_pct"],
                "m1_prior_comp_score": mf["m1_prior_comp_score"],
                "m1_breakout_dist_12_atr_signed": mf["m1_breakout_dist_12_atr"] * s,
                "m1_range_expansion_4h": mf["m1_range_expansion_4h"],
                "f1_spot_minus_perp_flow_3d_z_signed": ff["f1_spot_minus_perp_flow_3d_z"] * s,
                "f1_flow_price_response_resid_signed": ff["f1_flow_price_response_resid"] * s,
                "f1_flow_dir_persistence_3d_signed": ff["f1_flow_dir_persistence_3d"] * s,
                "f2_cum_settled_funding_3d_bps_signed": ff["f2_cum_settled_funding_3d_bps"] * s,
                "f2_premium_vs_funding_dev_z_signed": ff["f2_premium_vs_funding_dev_z"] * s,
                "f3_rel_ret_7d_vol_adj_signed": ff["f3_rel_ret_7d_vol_adj"] * s,
                "f3_universe_dir_breadth_7d_signed": ff["f3_universe_dir_breadth_7d"] * s,
            }
        )
    df = pd.DataFrame(records).sort_values(["origin_ms", "symbol"]).reset_index(drop=True)
    return df


def split_ml1_fold(
    df: pd.DataFrame,
    fold_start_ms: int,
    fold_end_ms: int,
    *,
    min_train_origins: int = ML1_MIN_TRAIN_ORIGINS,
) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Strict Astra Spec 1.6 origin-grouped purged expanding split."""
    if not (fold_start_ms < fold_end_ms <= DEV_CUTOFF_MS):
        raise LookaheadError(f"Invalid fold bounds [{fold_start_ms}, {fold_end_ms})")
    origin_ms = df["origin_ms"].to_numpy(dtype=np.int64)
    maturity_ms = df["label_maturity_ms"].to_numpy(dtype=np.int64)
    groups = df["origin_group_id"].to_numpy(dtype=np.int64)
    origin_ids = df["origin_id"].to_numpy()

    if np.any(origin_ms + PURGE_72H_MS >= DEV_CUTOFF_MS) or np.any(maturity_ms >= DEV_CUTOFF_MS):
        raise LookaheadError("Holdout contamination detected in ML-1 dataset")

    train = (origin_ms + PURGE_72H_MS <= fold_start_ms) & (maturity_ms < fold_start_ms)
    test = (origin_ms >= fold_start_ms) & (origin_ms < fold_end_ms)

    n_train_origins = len(set(origin_ids[train]))
    n_train_groups = len(set(groups[train]))
    n_test_origins = len(set(origin_ids[test]))
    n_test_groups = len(set(groups[test]))
    group_overlap = len(set(groups[train]) & set(groups[test]))

    if group_overlap != 0:
        raise LookaheadError(f"Cross-fold origin_group_id leakage detected: {group_overlap}")
    if n_train_origins < min_train_origins:
        raise ResearchError(
            f"Insufficient distinct train origins ({n_train_origins} < {min_train_origins}) "
            f"before {fold_start_ms}"
        )
    if n_test_origins == 0:
        raise ResearchError(f"Empty test fold [{fold_start_ms}, {fold_end_ms})")
    if np.any(origin_ms[train] + PURGE_72H_MS > fold_start_ms) or np.any(
        maturity_ms[train] >= fold_start_ms
    ):
        raise LookaheadError("Strict purge invariant failed")

    audit = {
        "fold_start_ms": int(fold_start_ms),
        "fold_end_ms": int(fold_end_ms),
        "purge_ms": int(PURGE_72H_MS),
        "train_origins": n_train_origins,
        "train_origin_groups": n_train_groups,
        "test_origins": n_test_origins,
        "test_origin_groups": n_test_groups,
        "train_last_origin_ms": int(origin_ms[train].max()),
        "train_max_maturity_ms": int(maturity_ms[train].max()),
        "test_first_origin_ms": int(origin_ms[test].min()),
        "test_last_origin_ms": int(origin_ms[test].max()),
        "cross_fold_group_overlap": 0,
    }
    return train, test, audit


def run_ml1_entry_screen(
    df: pd.DataFrame,
    *,
    folds: tuple[tuple[str, int, int], ...] = ML1_FOLDS,
    lam: float = ML1_LAMBDA,
    min_train_origins: int = ML1_MIN_TRAIN_ORIGINS,
) -> dict[str, Any]:
    """Run single-pass fast-kill ML-1 screen strictly against Batch-Weight rule baseline."""
    x_all = df[list(ML1_FEATURE_NAMES)].to_numpy(dtype=np.float64)
    y_all = df["y_win"].to_numpy(dtype=np.float64)
    r_all = df["adv_net_r"].to_numpy(dtype=np.float64)
    batch_all = df["same_side_batch"].to_numpy(dtype=np.float64)
    t_all = df["origin_ms"].to_numpy(dtype=np.int64)

    oos_rows: list[dict[str, Any]] = []
    fold_reports: dict[str, Any] = {}
    folds_lifted = 0

    for fold_name, f_start, f_end in folds:
        tr, te, audit = split_ml1_fold(df, f_start, f_end, min_train_origins=min_train_origins)
        fit = fit_l2_logistic(x_all[tr], y_all[tr], lam=lam)
        p_ml_tr = fit.predict_proba(x_all[tr])
        p_ml_te = fit.predict_proba(x_all[te])

        # Strictly causal Batch-Weight probability baseline (2-bin by same_side_batch >= 2)
        b1_tr = batch_all[tr] == 1.0
        b2_tr = batch_all[tr] >= 2.0
        p_flat_tr = float(np.clip(y_all[tr].mean(), 1e-6, 1.0 - 1e-6))
        p_b1 = (
            float(np.clip(y_all[tr][b1_tr].mean(), 1e-6, 1.0 - 1e-6)) if b1_tr.any() else p_flat_tr
        )
        p_b2 = (
            float(np.clip(y_all[tr][b2_tr].mean(), 1e-6, 1.0 - 1e-6)) if b2_tr.any() else p_flat_tr
        )
        p_batch_te = np.where(batch_all[te] == 1.0, p_b1, p_b2)
        p_flat_te = np.full(int(te.sum()), p_flat_tr, dtype=np.float64)

        # Matched-rate {0.5, 1.0} sizing rule: match Batch-Weight's train-fold half-size rate causally
        f_half_tr = float(b1_tr.mean())
        tau_half = float(np.quantile(p_ml_tr, f_half_tr))
        w_batch_te = np.where(batch_all[te] == 1.0, 0.5, 1.0)
        w_ml_te = np.where(p_ml_te >= tau_half, 1.0, 0.5)

        r_te = r_all[te]
        y_te = y_all[te]
        batch_mean_r = float(np.sum(w_batch_te * r_te) / np.sum(w_batch_te))
        ml_mean_r = float(np.sum(w_ml_te * r_te) / np.sum(w_ml_te))
        flat_mean_r = float(np.mean(r_te))
        lifted = ml_mean_r > batch_mean_r
        if lifted:
            folds_lifted += 1

        eps = 1e-12
        brier_ml = (p_ml_te - y_te) ** 2
        brier_batch = (p_batch_te - y_te) ** 2
        brier_flat = (p_flat_te - y_te) ** 2
        ll_ml = -(
            y_te * np.log(np.clip(p_ml_te, eps, 1 - eps))
            + (1 - y_te) * np.log(np.clip(1 - p_ml_te, eps, 1 - eps))
        )
        ll_batch = -(
            y_te * np.log(np.clip(p_batch_te, eps, 1 - eps))
            + (1 - y_te) * np.log(np.clip(1 - p_batch_te, eps, 1 - eps))
        )
        ll_flat = -(
            y_te * np.log(np.clip(p_flat_te, eps, 1 - eps))
            + (1 - y_te) * np.log(np.clip(1 - p_flat_te, eps, 1 - eps))
        )

        fold_reports[fold_name] = {
            **audit,
            "train_win_rate": float(y_all[tr].mean()),
            "test_win_rate": float(y_te.mean()),
            "p_batch_bin1": p_b1,
            "p_batch_bin2plus": p_b2,
            "tau_half": tau_half,
            "brier_ml": float(brier_ml.mean()),
            "brier_batch": float(brier_batch.mean()),
            "brier_flat": float(brier_flat.mean()),
            "logloss_ml": float(ll_ml.mean()),
            "logloss_batch": float(ll_batch.mean()),
            "logloss_flat": float(ll_flat.mean()),
            "realized_adv_net_r_flat": flat_mean_r,
            "realized_adv_net_r_batch": batch_mean_r,
            "realized_adv_net_r_ml": ml_mean_r,
            "realized_adv_net_r_lift_vs_batch": ml_mean_r - batch_mean_r,
            "lifted_vs_batch": bool(lifted),
            "weighted_sum_r_batch": float(np.sum(w_batch_te * r_te)),
            "weighted_sum_r_ml": float(np.sum(w_ml_te * r_te)),
            "fit_iterations": fit.iterations,
            "fit_grad_inf_norm": fit.grad_inf_norm,
            "intercept": fit.intercept,
            "weights": dict(zip(ML1_FEATURE_NAMES, fit.weights.tolist(), strict=True)),
        }

        te_indices = np.flatnonzero(te)
        for j, idx in enumerate(te_indices):
            oos_rows.append(
                {
                    "fold": fold_name,
                    "origin_ms": int(t_all[idx]),
                    "y_win": float(y_te[j]),
                    "adv_net_r": float(r_te[j]),
                    "p_ml": float(p_ml_te[j]),
                    "p_batch": float(p_batch_te[j]),
                    "p_flat": float(p_flat_te[j]),
                    "w_ml": float(w_ml_te[j]),
                    "w_batch": float(w_batch_te[j]),
                    "brier_ml": float(brier_ml[j]),
                    "brier_batch": float(brier_batch[j]),
                    "brier_flat": float(brier_flat[j]),
                    "ll_ml": float(ll_ml[j]),
                    "ll_batch": float(ll_batch[j]),
                    "ll_flat": float(ll_flat[j]),
                }
            )

    oos = pd.DataFrame(oos_rows)
    t_oos = oos["origin_ms"].to_numpy(dtype=np.int64)
    # Positive delta = ML-1 has LOWER (better) loss than Batch-Weight
    d_brier = (oos["brier_batch"] - oos["brier_ml"]).to_numpy(dtype=np.float64)
    d_ll = (oos["ll_batch"] - oos["ll_ml"]).to_numpy(dtype=np.float64)

    brier_14d = block_se_stats(t_oos, d_brier, 14)
    brier_28d = block_se_stats(t_oos, d_brier, 28)
    ll_14d = block_se_stats(t_oos, d_ll, 14)
    ll_28d = block_se_stats(t_oos, d_ll, 28)

    beats_both_prob = bool(float(d_brier.mean()) > 0.0 and float(d_ll.mean()) > 0.0)
    brier_sig = bool(
        brier_14d["t_stat"] is not None
        and brier_28d["t_stat"] is not None
        and brier_14d["t_stat"] > 1.0
        and brier_28d["t_stat"] > 1.0
    )
    ll_sig = bool(
        ll_14d["t_stat"] is not None
        and ll_28d["t_stat"] is not None
        and ll_14d["t_stat"] > 1.0
        and ll_28d["t_stat"] > 1.0
    )
    prob_sig_gt_1se = brier_sig or ll_sig

    # Top-decile right-tail positive PnL retention
    r_oos = oos["adv_net_r"].to_numpy(dtype=np.float64)
    w_ml_oos = oos["w_ml"].to_numpy(dtype=np.float64)
    w_batch_oos = oos["w_batch"].to_numpy(dtype=np.float64)
    q90 = float(np.quantile(r_oos, 0.90))
    top_dec = (r_oos >= q90) & (r_oos > 0.0)
    top_pnl_total = float(r_oos[top_dec].sum())
    # Under matched {0.5, 1.0} sizing vs full 1.0x and under hard filter (keep w_ml == 1.0)
    top_pnl_ret_sized = (
        float((w_ml_oos[top_dec] * r_oos[top_dec]).sum() / top_pnl_total)
        if top_pnl_total > 0
        else 0.0
    )
    top_pnl_ret_batch = (
        float((w_batch_oos[top_dec] * r_oos[top_dec]).sum() / top_pnl_total)
        if top_pnl_total > 0
        else 0.0
    )
    top_pnl_ret_hard_filter = (
        float(r_oos[top_dec & (w_ml_oos >= 1.0)].sum() / top_pnl_total)
        if top_pnl_total > 0
        else 0.0
    )
    top_decile_deletion_rate = float(np.mean(w_ml_oos[top_dec] < 1.0)) if top_dec.any() else 1.0
    top_decile_batch_downweight_rate = (
        float(np.mean(w_batch_oos[top_dec] < 1.0)) if top_dec.any() else 1.0
    )

    gate_folds = folds_lifted >= 3
    gate_tail_pnl = top_pnl_ret_sized >= 0.90 - 1e-12
    gate_tail_del = top_decile_deletion_rate <= 0.10 + 1e-12
    passed = beats_both_prob and prob_sig_gt_1se and gate_folds and gate_tail_pnl and gate_tail_del

    return {
        "model": "POOLED_L2_LOGISTIC",
        "lambda": lam,
        "features": list(ML1_FEATURE_NAMES),
        "oos_n": len(oos),
        "oos_win_rate": float(oos["y_win"].mean()),
        "pooled_oos": {
            "brier_ml": float(oos["brier_ml"].mean()),
            "brier_batch": float(oos["brier_batch"].mean()),
            "brier_flat": float(oos["brier_flat"].mean()),
            "brier_improvement_vs_batch": float(d_brier.mean()),
            "brier_block_14d": brier_14d,
            "brier_block_28d": brier_28d,
            "logloss_ml": float(oos["ll_ml"].mean()),
            "logloss_batch": float(oos["ll_batch"].mean()),
            "logloss_flat": float(oos["ll_flat"].mean()),
            "logloss_improvement_vs_batch": float(d_ll.mean()),
            "logloss_block_14d": ll_14d,
            "logloss_block_28d": ll_28d,
            "realized_adv_net_r_flat": float(r_oos.mean()),
            "realized_adv_net_r_batch": float((w_batch_oos * r_oos).sum() / w_batch_oos.sum()),
            "realized_adv_net_r_ml": float((w_ml_oos * r_oos).sum() / w_ml_oos.sum()),
            "weighted_sum_r_batch": float((w_batch_oos * r_oos).sum()),
            "weighted_sum_r_ml": float((w_ml_oos * r_oos).sum()),
        },
        "top_decile_tail_audit": {
            "q90_threshold_r": q90,
            "top_decile_n": int(top_dec.sum()),
            "top_decile_total_r": top_pnl_total,
            "ml_sized_pnl_retention": top_pnl_ret_sized,
            "batch_sized_pnl_retention": top_pnl_ret_batch,
            "ml_hard_filter_pnl_retention": top_pnl_ret_hard_filter,
            "ml_top_decile_downweight_or_deletion_rate": top_decile_deletion_rate,
            "batch_top_decile_downweight_rate": top_decile_batch_downweight_rate,
        },
        "folds_lifted_vs_batch": int(folds_lifted),
        "total_folds": len(folds),
        "folds": fold_reports,
        "gates": {
            "beats_batch_both_brier_and_logloss": beats_both_prob,
            "prob_improvement_gt_1se_14d_and_28d": prob_sig_gt_1se,
            "realized_adv_net_r_lifted_ge_3_of_4_folds": gate_folds,
            "top_decile_pnl_retention_ge_90pct": gate_tail_pnl,
            "top_decile_deletion_le_10pct": gate_tail_del,
        },
        "verdict": "KEEP_ML1" if passed else "KILL_ML1",
    }


__all__ = [
    "F1_F3_CACHE_DIR",
    "F1_F3_RAW_FEATURES",
    "M1_RAW_FEATURES",
    "ML1_FEATURE_NAMES",
    "ML1_FOLDS",
    "ML1_LAMBDA",
    "ML1_MIN_TRAIN_ORIGINS",
    "L2LogisticFit",
    "block_se_stats",
    "build_ml1_dataset",
    "fit_l2_logistic",
    "run_ml1_entry_screen",
    "split_ml1_fold",
]
