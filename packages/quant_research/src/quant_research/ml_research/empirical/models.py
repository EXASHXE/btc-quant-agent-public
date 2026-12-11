"""Frozen pure-NumPy ML-PILOT-01 models (T1-B Elastic Net + Platt, Fold-1 Ridge switch, C0/C1/C2)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd

from ..._common import ResearchError
from ..feasibility.contracts import MAX_HOLD_MS, PRIMARY_SYMBOLS, PURGE_ENTRY_MS
from .contracts import (
    COLLINEARITY_PRUNE_ABS_CORR,
    ENET_C_GRID,
    ENET_L1_RATIO_GRID,
    FROZEN_ADMITTED_MISSINGNESS_FLAGS,
    MIN_TRAIN_SELECTION_RATE,
    RIDGE_ALPHA_GRID,
    SWITCH_MINORITY_CLASS_MIN,
    T1B_ASSET_DEVIATION_GAMMA,
    T1B_EFF_DOF_BUDGET,
    T1B_MAX_BASE_FEATURES,
    T1B_MAX_INTERACT_FEATURES,
    T1B_MAX_MISSINGNESS_FLAGS,
    T1B_MAX_NOMINAL_PARAMS,
)

EstimatorFamily = Literal["M_TIER1_ENET_LOGISTIC", "M_TIER1_RIDGE_NET_R"]


# ---------------------------------------------------------------------------
# Inverse-Concurrency Fixed-24h Uniqueness Weights (Lopez de Prado)
# ---------------------------------------------------------------------------


def compute_inverse_concurrency_weights(
    entries_ms: np.ndarray,
    ends_ms: np.ndarray,
) -> np.ndarray:
    """Compute exact per-event average uniqueness weights over fixed [entry, end) intervals.

    Uses an O(N log N) sweep-line to compute concurrency c(t) across elementary segments and
    integrates 1/c(t) over each event's horizon. Normalized to mean 1.0 over the training fold.
    """
    n = len(entries_ms)
    if n == 0:
        return np.empty(0, dtype="float64")
    ent = np.asarray(entries_ms, dtype="int64")
    end = np.asarray(ends_ms, dtype="int64")
    pts = np.unique(np.concatenate([ent, end]))
    if len(pts) < 2:
        return np.ones(n, dtype="float64")

    seg_len = np.diff(pts).astype("float64")
    conc = np.zeros(len(seg_len), dtype="int64")
    s_idx = np.searchsorted(pts, ent)
    e_idx = np.searchsorted(pts, end)
    # Difference array for O(N + M) segment concurrency
    diff = np.zeros(len(pts), dtype="int64")
    np.add.at(diff, s_idx, 1)
    np.add.at(diff, e_idx, -1)
    conc = np.cumsum(diff[:-1])

    inv_c = np.where(conc > 0, seg_len / np.maximum(conc, 1), 0.0)
    prefix = np.concatenate([[0.0], np.cumsum(inv_c)])
    dur = np.maximum((end - ent).astype("float64"), 1.0)
    uniq = (prefix[e_idx] - prefix[s_idx]) / dur
    uniq = np.clip(uniq, 1e-6, 1.0)
    mean_u = float(np.mean(uniq))
    return uniq / mean_u if mean_u > 0.0 else np.ones(n, dtype="float64")


# ---------------------------------------------------------------------------
# Strictly Training-Only Feature Transformer & T1-B Design Matrix Builder
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FittedFoldTransformer:
    """Immutable training-only feature transformation state (zero validation leakage)."""

    selected_base_features: tuple[str, ...]
    interaction_features: tuple[str, ...]
    missingness_flags: tuple[str, ...]
    medians: dict[str, float]
    means: dict[str, float]
    stds: dict[str, float]
    non_btc_xasset_cols: frozenset[str]
    asset_deviation_gamma: float
    design_columns: tuple[str, ...]
    nominal_param_count: int

    def transform(self, df: pd.DataFrame) -> np.ndarray:
        """Transform any split strictly using training-fold medians/means/stds only."""
        n = len(df)
        if n == 0:
            return np.empty((0, len(self.design_columns)), dtype="float64")

        symbols = df["symbol"].astype(str).str.upper().to_numpy()
        is_eth = (symbols == "ETHUSDT").astype("float64")
        is_sol = (symbols == "SOLUSDT").astype("float64")
        is_non_btc = (symbols != "BTCUSDT").astype("float64")

        cols_out: list[np.ndarray] = [is_eth, is_sol]
        scaled_base: dict[str, np.ndarray] = {}

        for feat in self.selected_base_features:
            raw = (
                pd.to_numeric(df[feat], errors="coerce").to_numpy(dtype="float64", copy=True)
                if feat in df.columns
                else np.full(n, np.nan, dtype="float64")
            )
            med = self.medians[feat]
            filled = np.where(np.isfinite(raw), raw, med)
            z = (filled - self.means[feat]) / self.stds[feat]
            if feat in self.non_btc_xasset_cols:
                z = z * is_non_btc
            z = np.clip(z, -6.0, 6.0)
            scaled_base[feat] = z
            cols_out.append(z)

        # T1-B partial-pooling asset-slope deviations scaled by gamma=0.5 (4x L2 penalty)
        gamma = self.asset_deviation_gamma
        for feat in self.interaction_features:
            z = scaled_base[feat]
            cols_out.append(gamma * z * is_eth)
            cols_out.append(gamma * z * is_sol)

        for flag in self.missingness_flags:
            src_col = flag.removeprefix("isna_")
            if src_col in df.columns:
                raw = pd.to_numeric(df[src_col], errors="coerce").to_numpy(dtype="float64")
                ind = (~np.isfinite(raw)).astype("float64")
            else:
                ind = np.ones(n, dtype="float64")
            cols_out.append(ind)

        return np.column_stack(cols_out)


def _weighted_abs_corr(x: np.ndarray, y: np.ndarray, w: np.ndarray) -> float:
    w_sum = float(np.sum(w))
    if w_sum <= 0.0:
        return 0.0
    mx = float(np.sum(w * x) / w_sum)
    my = float(np.sum(w * y) / w_sum)
    dx = x - mx
    dy = y - my
    vx = float(np.sum(w * dx * dx))
    vy = float(np.sum(w * dy * dy))
    if vx <= 1e-12 or vy <= 1e-12:
        return 0.0
    return abs(float(np.sum(w * dx * dy)) / math.sqrt(vx * vy))


def fit_fold_transformer(
    train_df: pd.DataFrame,
    y_train: np.ndarray,
    weights: np.ndarray,
    candidate_features: Sequence[str],
    *,
    non_btc_xasset_cols: frozenset[str] = frozenset(
        {
            "rel_return_vs_btc_6",
            "rel_return_vs_btc_24",
            "rolling_corr_btc_24",
            "rolling_beta_btc_24",
            "btc_residual_return_24",
            "btc_context_ret_6",
            "btc_context_vol_24",
        }
    ),
    max_base_features: int = T1B_MAX_BASE_FEATURES,
    max_interact_features: int = T1B_MAX_INTERACT_FEATURES,
    asset_deviation_gamma: float = T1B_ASSET_DEVIATION_GAMMA,
    max_missingness_flags: int = T1B_MAX_MISSINGNESS_FLAGS,
    collinearity_threshold: float = COLLINEARITY_PRUNE_ABS_CORR,
    allowed_missingness_flags: Sequence[str] = FROZEN_ADMITTED_MISSINGNESS_FLAGS,
) -> FittedFoldTransformer:
    """Fit imputer, scaler, collinearity pruner, feature cap, and missingness flags on TRAIN ONLY."""
    if len(train_df) == 0:
        raise ResearchError("Cannot fit fold transformer on empty training fold")

    symbols = train_df["symbol"].astype(str).str.upper().to_numpy()
    non_btc_mask = symbols != "BTCUSDT"

    medians: dict[str, float] = {}
    means: dict[str, float] = {}
    stds: dict[str, float] = {}
    scaled_map: dict[str, np.ndarray] = {}
    surviving: list[str] = []

    for feat in candidate_features:
        if feat not in train_df.columns:
            continue
        raw = pd.to_numeric(train_df[feat], errors="coerce").to_numpy(dtype="float64", copy=True)
        app_mask = non_btc_mask if feat in non_btc_xasset_cols else np.ones(len(raw), dtype=bool)
        finite_app = raw[app_mask & np.isfinite(raw)]
        if len(finite_app) < 5:
            continue
        med = float(np.median(finite_app))
        filled = np.where(np.isfinite(raw), raw, med)
        app_vals = filled[app_mask]
        mu = float(np.mean(app_vals))
        sd = float(np.std(app_vals, ddof=0))
        if not math.isfinite(sd) or sd <= 1e-10:
            continue
        z = (filled - mu) / sd
        if feat in non_btc_xasset_cols:
            z = np.where(non_btc_mask, z, 0.0)
        z = np.clip(z, -6.0, 6.0)
        medians[feat] = med
        means[feat] = mu
        stds[feat] = sd
        scaled_map[feat] = z
        surviving.append(feat)

    # 1. Rank by training-fold weighted absolute correlation with target, then collinearity-prune
    scored = sorted(
        surviving,
        key=lambda f: (-_weighted_abs_corr(scaled_map[f], y_train, weights), f),
    )
    pruned: list[str] = []
    for feat in scored:
        z_f = scaled_map[feat]
        too_collinear = False
        for kept in pruned:
            z_k = scaled_map[kept]
            corr = abs(float(np.corrcoef(z_f, z_k)[0, 1]))
            if math.isfinite(corr) and corr > collinearity_threshold:
                too_collinear = True
                break
        if not too_collinear:
            pruned.append(feat)
        if len(pruned) >= max_base_features:
            break

    selected_base = tuple(pruned)
    interact = tuple(selected_base[: min(max_interact_features, len(selected_base))])

    # 2. Missingness flags admitted strictly when training-fold missingness in (0.01, 0.25]
    admitted_flags: list[str] = []
    for flag in allowed_missingness_flags:
        src = flag.removeprefix("isna_")
        if src not in candidate_features or src not in train_df.columns:
            continue
        raw = pd.to_numeric(train_df[src], errors="coerce").to_numpy(dtype="float64")
        miss_rate = float(np.mean(~np.isfinite(raw)))
        if 0.01 < miss_rate <= 0.25:
            admitted_flags.append(flag)
        if len(admitted_flags) >= max_missingness_flags:
            break

    design_cols = (
        ["intercept_ETHUSDT", "intercept_SOLUSDT"]
        + list(selected_base)
        + [f"{f}__x_{s}" for f in interact for s in ("ETHUSDT", "SOLUSDT")]
        + admitted_flags
    )
    nominal_params = 1 + len(design_cols)  # global intercept + design_cols
    if nominal_params > T1B_MAX_NOMINAL_PARAMS:
        raise ResearchError(
            f"Design matrix exceeds T1-B nominal parameter cap ({nominal_params} > {T1B_MAX_NOMINAL_PARAMS})"
        )

    return FittedFoldTransformer(
        selected_base_features=selected_base,
        interaction_features=interact,
        missingness_flags=tuple(admitted_flags),
        medians={f: medians[f] for f in selected_base},
        means={f: means[f] for f in selected_base},
        stds={f: stds[f] for f in selected_base},
        non_btc_xasset_cols=non_btc_xasset_cols,
        asset_deviation_gamma=asset_deviation_gamma,
        design_columns=tuple(design_cols),
        nominal_param_count=nominal_params,
    )


# ---------------------------------------------------------------------------
# Pure-NumPy Elastic Net Logistic Regression + Inner-CV Platt + Ridge
# ---------------------------------------------------------------------------


def _sigmoid(z: np.ndarray) -> np.ndarray:
    clipped = np.clip(z, -35.0, 35.0)
    return 1.0 / (1.0 + np.exp(-clipped))


def _weighted_log_loss(y: np.ndarray, p: np.ndarray, w: np.ndarray) -> float:
    pc = np.clip(p, 1e-7, 1.0 - 1e-7)
    loss = -(y * np.log(pc) + (1.0 - y) * np.log(1.0 - pc))
    w_sum = float(np.sum(w))
    return float(np.sum(w * loss) / w_sum) if w_sum > 0.0 else 0.0


def _soft_threshold(v: np.ndarray, thresh: float) -> np.ndarray:
    return np.sign(v) * np.maximum(np.abs(v) - thresh, 0.0)


def fit_weighted_enet_logistic(
    X: np.ndarray,
    y_bin: np.ndarray,
    weights: np.ndarray,
    *,
    c_reg: float,
    l1_ratio: float,
    max_iter: int = 400,
    tol: float = 1e-7,
) -> tuple[float, np.ndarray, float]:
    """Fit inverse-concurrency-weighted Elastic Net logistic regression via proximal gradient (FISTA).

    Objective: (1 / sum(w)) * sum(w_i * log_loss(y_i, b + X_i w)) + (1/(C*n)) * (l1_ratio*||w||_1 + 0.5*(1-l1_ratio)*||w||_2^2)
    Returns (intercept, coef, effective_dof_trace).
    """
    n, p = X.shape
    w = np.asarray(weights, dtype="float64")
    w_norm = w / max(float(np.sum(w)), 1e-12)
    y = np.asarray(y_bin, dtype="float64")

    p_bar = float(np.clip(np.sum(w_norm * y), 1e-4, 1.0 - 1e-4))
    b = math.log(p_bar / (1.0 - p_bar))
    coef = np.zeros(p, dtype="float64")
    if p == 0:
        return b, coef, 1.0

    # Regularization strength scaled to unit-mean weight objective
    lam_total = 1.0 / max(c_reg * float(n), 1e-6)
    lam_l1 = lam_total * l1_ratio
    lam_l2 = lam_total * (1.0 - l1_ratio)

    # Lipschitz upper bound for smooth part: 0.25 * ||X^T diag(w_norm) X||_2 + lam_l2
    gram = (X.T * w_norm) @ X
    max_eig = float(np.linalg.eigvalsh(gram)[-1]) if p > 0 else 0.0
    lip = max(0.25 * max_eig + lam_l2 + 0.25, 1e-4)
    step = 1.0 / lip

    # FISTA state
    yk_b = b
    yk_c = coef.copy()
    tk = 1.0

    for _ in range(max_iter):
        logits = yk_b + X @ yk_c
        probs = _sigmoid(logits)
        resid = w_norm * (probs - y)
        grad_b = float(np.sum(resid))
        grad_c = X.T @ resid + lam_l2 * yk_c

        new_b = yk_b - step * grad_b
        new_c = _soft_threshold(yk_c - step * grad_c, step * lam_l1)

        delta = max(abs(new_b - b), float(np.max(np.abs(new_c - coef))))
        tk_next = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * tk * tk))
        mom = (tk - 1.0) / tk_next
        yk_b = new_b + mom * (new_b - b)
        yk_c = new_c + mom * (new_c - coef)
        b, coef, tk = new_b, new_c, tk_next
        if delta < tol:
            break

    # Approximate effective degrees of freedom: 1 + tr(H_active)
    probs_final = _sigmoid(b + X @ coef)
    hess_w = w_norm * probs_final * (1.0 - probs_final)
    active = np.abs(coef) > 1e-8
    if np.any(active):
        xa = X[:, active]
        h_mat = (xa.T * hess_w) @ xa
        reg_mat = h_mat + max(lam_l2, 1e-8) * np.eye(xa.shape[1])
        eff_dof = 1.0 + float(np.trace(np.linalg.solve(reg_mat, h_mat)))
    else:
        eff_dof = 1.0
    return float(b), coef, eff_dof


def fit_platt_scaling(
    oof_logits: np.ndarray,
    y_bin: np.ndarray,
    weights: np.ndarray,
    *,
    max_iter: int = 200,
) -> tuple[float, float]:
    """Fit Platt calibration sigmoid(a * z + b) strictly on inner-CV OOF logits."""
    z = np.asarray(oof_logits, dtype="float64")
    y = np.asarray(y_bin, dtype="float64")
    w = np.asarray(weights, dtype="float64")
    w_norm = w / max(float(np.sum(w)), 1e-12)
    if len(z) < 4 or float(np.std(z)) <= 1e-10:
        return 0.0, 0.0

    # Target smoothing per Platt (1999) avoids infinite slope on small/separable OOF subsets
    n_pos = float(np.sum(y > 0.5))
    n_neg = float(np.sum(y <= 0.5))
    t_pos = (n_pos + 1.0) / (n_pos + 2.0)
    t_neg = 1.0 / (n_neg + 2.0)
    y_smooth = np.where(y > 0.5, t_pos, t_neg)

    a, b = 1.0, 0.0
    reg = 1e-4
    for _ in range(max_iter):
        p = _sigmoid(a * z + b)
        diff = w_norm * (p - y_smooth)
        h = w_norm * p * (1.0 - p)
        g0 = float(np.sum(diff * z)) + reg * a
        g1 = float(np.sum(diff))
        h00 = float(np.sum(h * z * z)) + reg + 1e-8
        h01 = float(np.sum(h * z))
        h11 = float(np.sum(h)) + 1e-8
        det = h00 * h11 - h01 * h01
        if abs(det) <= 1e-14:
            break
        da = (h11 * g0 - h01 * g1) / det
        db = (-h01 * g0 + h00 * g1) / det
        a -= da
        b -= db
        if max(abs(da), abs(db)) < 1e-7:
            break
    return float(a), float(b)


def fit_weighted_ridge(
    X: np.ndarray,
    y_cont: np.ndarray,
    weights: np.ndarray,
    *,
    alpha: float,
) -> tuple[float, np.ndarray, float]:
    """Fit exact closed-form inverse-concurrency-weighted Ridge regression."""
    _n, p = X.shape
    w = np.asarray(weights, dtype="float64")
    w_sum = max(float(np.sum(w)), 1e-12)
    y = np.asarray(y_cont, dtype="float64")

    y_mean = float(np.sum(w * y) / w_sum)
    if p == 0:
        return y_mean, np.zeros(0, dtype="float64"), 1.0

    x_mean = (w @ X) / w_sum
    xc = X - x_mean
    yc = y - y_mean
    xtx = (xc.T * w) @ xc
    xty = xc.T @ (w * yc)
    reg_mat = xtx + float(alpha) * np.eye(p)
    coef = np.linalg.solve(reg_mat, xty)
    intercept = float(y_mean - float(x_mean @ coef))
    eff_dof = 1.0 + float(np.trace(np.linalg.solve(reg_mat, xtx)))
    return intercept, coef, eff_dof


def _inner_expanding_purged_splits(
    entries_ms: np.ndarray,
    ends_ms: np.ndarray,
    *,
    n_splits: int = 3,
    purge_ms: int = PURGE_ENTRY_MS,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Build 3-fold inner expanding purged chronological CV indices strictly inside training fold."""
    n = len(entries_ms)
    if n < 12:
        return []
    order = np.argsort(entries_ms, kind="mergesort")
    chunks = np.array_split(order, n_splits + 1)
    splits: list[tuple[np.ndarray, np.ndarray]] = []
    for k in range(1, n_splits + 1):
        val_idx = chunks[k]
        if len(val_idx) == 0:
            continue
        val_start = int(np.min(entries_ms[val_idx]))
        cand_tr = np.concatenate(chunks[:k])
        # Strict 48h entry purge + 24h horizon gap before inner val start
        keep = (entries_ms[cand_tr] <= val_start - purge_ms) & (
            ends_ms[cand_tr] <= val_start - MAX_HOLD_MS
        )
        tr_idx = cand_tr[keep]
        if len(tr_idx) >= 6:
            splits.append((tr_idx, val_idx))
    return splits


@dataclass(frozen=True, slots=True)
class InnerCvSplitArtifact:
    """Fold-local inner-CV split preprocessing state fitted strictly on inner-train rows/labels."""

    split_index: int
    train_indices: tuple[int, ...]
    val_indices: tuple[int, ...]
    transformer: FittedFoldTransformer
    X_train: np.ndarray
    X_val: np.ndarray
    train_weights: np.ndarray


def _build_fold_local_inner_splits(
    train_df: pd.DataFrame,
    y_target: np.ndarray,
    entries_ms: np.ndarray,
    ends_ms: np.ndarray,
    candidate_features: Sequence[str],
    *,
    n_splits: int = 3,
    max_interact_features: int = T1B_MAX_INTERACT_FEATURES,
) -> list[InnerCvSplitArtifact]:
    """Fit ALL learned preprocessing strictly inside each purged inner-train split.

    Guarantees:
    - Each inner split fits imputation, scaling, y-dependent ranking, collinearity pruning,
      feature selection, and missingness flags ONLY on that split's inner-train rows/labels.
    - Inner-validation rows are transformed ONLY with that split's inner-train transformer.
    - Inner-validation sets are strictly pairwise disjoint and disjoint from their inner-train sets,
      so every eligible inner-validation observation receives exactly one genuine OOF prediction.
    - Fails closed if no valid purged inner split can be constructed (zero in-fold fallback).
    """
    inner_splits = _inner_expanding_purged_splits(entries_ms, ends_ms, n_splits=n_splits)
    if not inner_splits:
        raise ResearchError(
            "Cannot generate genuine purged inner-CV OOF predictions: insufficient training "
            "observations to form at least one purged chronological inner split"
        )

    artifacts: list[InnerCvSplitArtifact] = []
    seen_val_indices: set[int] = set()
    for split_idx, (tr_i, va_i) in enumerate(inner_splits):
        tr_set = {int(i) for i in tr_i.tolist()}
        va_set = {int(i) for i in va_i.tolist()}
        if not tr_set.isdisjoint(va_set):
            raise ResearchError(f"Inner CV split {split_idx} has overlapping train/val indices")
        if not seen_val_indices.isdisjoint(va_set):
            raise ResearchError(
                f"Inner CV split {split_idx} duplicates an inner-validation observation across splits"
            )
        seen_val_indices.update(va_set)

        tr_df_in = train_df.iloc[tr_i]
        va_df_in = train_df.iloc[va_i]
        w_tr_in = compute_inverse_concurrency_weights(entries_ms[tr_i], ends_ms[tr_i])
        tf_in = fit_fold_transformer(
            tr_df_in,
            y_target[tr_i],
            w_tr_in,
            candidate_features,
            max_interact_features=max_interact_features,
        )
        X_tr_in = tf_in.transform(tr_df_in)
        X_va_in = tf_in.transform(va_df_in)
        artifacts.append(
            InnerCvSplitArtifact(
                split_index=split_idx,
                train_indices=tuple(int(i) for i in tr_i.tolist()),
                val_indices=tuple(int(i) for i in va_i.tolist()),
                transformer=tf_in,
                X_train=X_tr_in,
                X_val=X_va_in,
                train_weights=w_tr_in,
            )
        )
    return artifacts


def _score_inner_cv_enet_config(
    n_train: int,
    y_bin: np.ndarray,
    outer_weights: np.ndarray,
    split_artifacts: Sequence[InnerCvSplitArtifact],
    *,
    l1_ratio: float,
    c_reg: float,
) -> tuple[np.ndarray, np.ndarray, float, float]:
    """Generate genuine fold-local OOF logits for one frozen (l1_ratio, C) configuration."""
    oof_logits = np.full(n_train, np.nan, dtype="float64")
    oof_counts = np.zeros(n_train, dtype="int64")
    max_inner_dof = 0.0

    for art in split_artifacts:
        tr_idx = np.asarray(art.train_indices, dtype="int64")
        va_idx = np.asarray(art.val_indices, dtype="int64")
        b_in, c_in, dof_in = fit_weighted_enet_logistic(
            art.X_train,
            y_bin[tr_idx],
            art.train_weights,
            c_reg=c_reg,
            l1_ratio=l1_ratio,
        )
        oof_logits[va_idx] = b_in + (art.X_val @ c_in if art.X_val.shape[1] > 0 else 0.0)
        oof_counts[va_idx] += 1
        max_inner_dof = max(max_inner_dof, dof_in)

    oof_mask = oof_counts > 0
    if not np.any(oof_mask) or not np.all(oof_counts[oof_mask] == 1):
        raise ResearchError("Inner-CV ENet OOF coverage/uniqueness invariant violated")
    if not np.all(np.isfinite(oof_logits[oof_mask])):
        raise ResearchError("Non-finite inner-CV ENet OOF logits produced")

    loss = _weighted_log_loss(
        y_bin[oof_mask], _sigmoid(oof_logits[oof_mask]), outer_weights[oof_mask]
    )
    return oof_logits, oof_mask, loss, max_inner_dof


def _score_inner_cv_ridge_config(
    n_train: int,
    y_cont: np.ndarray,
    outer_weights: np.ndarray,
    split_artifacts: Sequence[InnerCvSplitArtifact],
    *,
    alpha: float,
) -> tuple[np.ndarray, np.ndarray, float, float]:
    """Generate genuine fold-local OOF predictions for one frozen Ridge alpha configuration."""
    oof_ev = np.full(n_train, np.nan, dtype="float64")
    oof_counts = np.zeros(n_train, dtype="int64")
    max_inner_dof = 0.0

    for art in split_artifacts:
        tr_idx = np.asarray(art.train_indices, dtype="int64")
        va_idx = np.asarray(art.val_indices, dtype="int64")
        b_in, c_in, dof_in = fit_weighted_ridge(
            art.X_train,
            y_cont[tr_idx],
            art.train_weights,
            alpha=alpha,
        )
        oof_ev[va_idx] = b_in + (art.X_val @ c_in if art.X_val.shape[1] > 0 else 0.0)
        oof_counts[va_idx] += 1
        max_inner_dof = max(max_inner_dof, dof_in)

    oof_mask = oof_counts > 0
    if not np.any(oof_mask) or not np.all(oof_counts[oof_mask] == 1):
        raise ResearchError("Inner-CV Ridge OOF coverage/uniqueness invariant violated")
    if not np.all(np.isfinite(oof_ev[oof_mask])):
        raise ResearchError("Non-finite inner-CV Ridge OOF predictions produced")

    err = oof_ev[oof_mask] - y_cont[oof_mask]
    mse = float(np.average(err * err, weights=outer_weights[oof_mask]))
    return oof_ev, oof_mask, mse, max_inner_dof


@dataclass(frozen=True, slots=True)
class FittedPilotFoldModel:
    """Immutable fitted fold model (Elastic Net + Platt OR Ridge) with training-only threshold."""

    estimator_family: EstimatorFamily
    transformer: FittedFoldTransformer
    intercept: float
    coef: np.ndarray
    hyperparams: dict[str, Any]
    eff_dof: float
    platt_a: float | None
    platt_b: float | None
    mu_pos_train: float
    mu_neg_train: float
    tau_train: float
    train_selection_rate: float
    inner_cv_oof_loss: float
    inner_cv_oof_platt_slope: float | None
    train_pos_rate: float
    inner_cv_split_count: int = 0
    inner_cv_oof_count: int = 0
    inner_cv_fold_transformers: tuple[FittedFoldTransformer, ...] = ()
    inner_cv_oof_indices: tuple[int, ...] = ()
    inner_cv_oof_predictions: tuple[float, ...] = ()

    def predict(self, df: pd.DataFrame) -> tuple[np.ndarray, np.ndarray | None, np.ndarray]:
        """Return (ev_net_r_hat, p_net_pos_hat_or_None, selected_bool_mask)."""
        X = self.transformer.transform(df)
        raw_score = self.intercept + (X @ self.coef if X.shape[1] > 0 else 0.0)
        if self.estimator_family == "M_TIER1_ENET_LOGISTIC":
            assert self.platt_a is not None and self.platt_b is not None
            p_hat = _sigmoid(self.platt_a * raw_score + self.platt_b)
            ev_hat = p_hat * self.mu_pos_train + (1.0 - p_hat) * self.mu_neg_train
            selected = ev_hat >= self.tau_train
            return ev_hat, p_hat, selected
        ev_hat = raw_score
        selected = ev_hat >= self.tau_train
        return ev_hat, None, selected


def _compute_tau_train(ev_oof: np.ndarray, *, min_rate: float = MIN_TRAIN_SELECTION_RATE) -> tuple[float, float]:
    """Select tau_train strictly on training OOF scores: max(0.0, quantile at 1 - min_rate) enforcing >= 25%."""
    if len(ev_oof) == 0:
        return 0.0, 0.0
    pos_rate = float(np.mean(ev_oof >= 0.0))
    if pos_rate >= min_rate:
        tau = 0.0
    else:
        tau = float(np.quantile(ev_oof, 1.0 - min_rate))
    sel_rate = float(np.mean(ev_oof >= tau))
    return tau, sel_rate


def fit_enet_fold_model(
    train_df: pd.DataFrame,
    y_net_r: np.ndarray,
    candidate_features: Sequence[str],
    *,
    max_interact_features: int = T1B_MAX_INTERACT_FEATURES,
) -> FittedPilotFoldModel:
    """Fit M_TIER1_ENET_LOGISTIC strictly on training fold with true fold-local inner purged CV + OOF Platt."""
    y_cont = np.asarray(y_net_r, dtype="float64")
    y_bin = (y_cont > 0.0).astype("float64")
    entries = train_df["next_eligible_5m_open_ms"].to_numpy(dtype="int64", copy=False)
    ends = train_df["label_horizon_end_ms"].to_numpy(dtype="int64", copy=False)
    weights = compute_inverse_concurrency_weights(entries, ends)

    pos_mask = y_bin > 0.5
    neg_mask = ~pos_mask
    mu_pos = float(np.average(y_cont[pos_mask], weights=weights[pos_mask])) if np.any(pos_mask) else 0.0
    mu_neg = float(np.average(y_cont[neg_mask], weights=weights[neg_mask])) if np.any(neg_mask) else 0.0
    pos_rate = float(np.mean(y_bin))

    # 1. Build strictly fold-local inner-CV splits (NO global outer-train prefit before inner splits)
    split_artifacts = _build_fold_local_inner_splits(
        train_df,
        y_bin,
        entries,
        ends,
        candidate_features,
        n_splits=3,
        max_interact_features=max_interact_features,
    )

    best_loss = float("inf")
    best_cfg = (0.0, 0.05)
    best_oof_logits = np.full(len(train_df), np.nan, dtype="float64")
    best_oof_mask = np.zeros(len(train_df), dtype=bool)

    for l1_ratio in ENET_L1_RATIO_GRID:
        for c_reg in ENET_C_GRID:
            oof_logits, oof_mask, loss, max_inner_dof = _score_inner_cv_enet_config(
                len(train_df),
                y_bin,
                weights,
                split_artifacts,
                l1_ratio=l1_ratio,
                c_reg=c_reg,
            )
            penalized_loss = loss + (0.0 if max_inner_dof <= T1B_EFF_DOF_BUDGET else 1e3)
            if penalized_loss < best_loss:
                best_loss = penalized_loss
                best_cfg = (l1_ratio, c_reg)
                best_oof_logits = oof_logits
                best_oof_mask = oof_mask

    # 2. Fit Platt calibration & tau_train strictly on genuine fold-local inner-CV OOF logits
    oof_indices = np.flatnonzero(best_oof_mask)
    oof_logits_valid = best_oof_logits[oof_indices]
    platt_a, platt_b = fit_platt_scaling(
        oof_logits_valid, y_bin[oof_indices], weights[oof_indices]
    )
    p_oof = _sigmoid(platt_a * oof_logits_valid + platt_b)
    ev_oof = p_oof * mu_pos + (1.0 - p_oof) * mu_neg
    tau_train, train_sel_rate = _compute_tau_train(ev_oof)

    # 3. Final outer model preprocessing & fit ONLY on full outer-train partition (never outer val)
    best_l1, best_c = best_cfg
    transformer = fit_fold_transformer(
        train_df,
        y_bin,
        weights,
        candidate_features,
        max_interact_features=max_interact_features,
    )
    X_full = transformer.transform(train_df)
    b_final, c_final, eff_dof = fit_weighted_enet_logistic(
        X_full, y_bin, weights, c_reg=best_c, l1_ratio=best_l1
    )

    return FittedPilotFoldModel(
        estimator_family="M_TIER1_ENET_LOGISTIC",
        transformer=transformer,
        intercept=b_final,
        coef=c_final,
        hyperparams={"l1_ratio": best_l1, "C": best_c},
        eff_dof=eff_dof,
        platt_a=platt_a,
        platt_b=platt_b,
        mu_pos_train=mu_pos,
        mu_neg_train=mu_neg,
        tau_train=tau_train,
        train_selection_rate=train_sel_rate,
        inner_cv_oof_loss=float(best_loss),
        inner_cv_oof_platt_slope=platt_a,
        train_pos_rate=pos_rate,
        inner_cv_split_count=len(split_artifacts),
        inner_cv_oof_count=len(oof_indices),
        inner_cv_fold_transformers=tuple(art.transformer for art in split_artifacts),
        inner_cv_oof_indices=tuple(int(i) for i in oof_indices.tolist()),
        inner_cv_oof_predictions=tuple(float(v) for v in oof_logits_valid.tolist()),
    )


def fit_ridge_fold_model(
    train_df: pd.DataFrame,
    y_net_r: np.ndarray,
    candidate_features: Sequence[str],
    *,
    max_interact_features: int = T1B_MAX_INTERACT_FEATURES,
) -> FittedPilotFoldModel:
    """Fit M_TIER1_RIDGE_NET_R continuous ranker strictly on training fold via true fold-local inner purged CV."""
    y_cont = np.asarray(y_net_r, dtype="float64")
    y_bin = (y_cont > 0.0).astype("float64")
    entries = train_df["next_eligible_5m_open_ms"].to_numpy(dtype="int64", copy=False)
    ends = train_df["label_horizon_end_ms"].to_numpy(dtype="int64", copy=False)
    weights = compute_inverse_concurrency_weights(entries, ends)

    pos_mask = y_bin > 0.5
    neg_mask = ~pos_mask
    mu_pos = float(np.average(y_cont[pos_mask], weights=weights[pos_mask])) if np.any(pos_mask) else 0.0
    mu_neg = float(np.average(y_cont[neg_mask], weights=weights[neg_mask])) if np.any(neg_mask) else 0.0
    pos_rate = float(np.mean(y_bin))

    # 1. Build strictly fold-local inner-CV splits (NO global outer-train prefit before inner splits)
    split_artifacts = _build_fold_local_inner_splits(
        train_df,
        y_cont,
        entries,
        ends,
        candidate_features,
        n_splits=3,
        max_interact_features=max_interact_features,
    )

    best_mse = float("inf")
    best_alpha = RIDGE_ALPHA_GRID[1]
    best_oof_ev = np.full(len(train_df), np.nan, dtype="float64")
    best_oof_mask = np.zeros(len(train_df), dtype=bool)

    for alpha in RIDGE_ALPHA_GRID:
        oof_ev, oof_mask, mse, max_inner_dof = _score_inner_cv_ridge_config(
            len(train_df),
            y_cont,
            weights,
            split_artifacts,
            alpha=alpha,
        )
        penalized_mse = mse + (0.0 if max_inner_dof <= T1B_EFF_DOF_BUDGET else 1e3)
        if penalized_mse < best_mse:
            best_mse = penalized_mse
            best_alpha = alpha
            best_oof_ev = oof_ev
            best_oof_mask = oof_mask

    # 2. Compute tau_train strictly on genuine fold-local inner-CV OOF predictions
    oof_indices = np.flatnonzero(best_oof_mask)
    oof_ev_valid = best_oof_ev[oof_indices]
    tau_train, train_sel_rate = _compute_tau_train(oof_ev_valid)

    # 3. Final outer model preprocessing & fit ONLY on full outer-train partition (never outer val)
    transformer = fit_fold_transformer(
        train_df,
        y_cont,
        weights,
        candidate_features,
        max_interact_features=max_interact_features,
    )
    X_full = transformer.transform(train_df)
    b_final, c_final, eff_dof = fit_weighted_ridge(X_full, y_cont, weights, alpha=best_alpha)

    return FittedPilotFoldModel(
        estimator_family="M_TIER1_RIDGE_NET_R",
        transformer=transformer,
        intercept=b_final,
        coef=c_final,
        hyperparams={"alpha": best_alpha},
        eff_dof=eff_dof,
        platt_a=None,
        platt_b=None,
        mu_pos_train=mu_pos,
        mu_neg_train=mu_neg,
        tau_train=tau_train,
        train_selection_rate=train_sel_rate,
        inner_cv_oof_loss=float(best_mse),
        inner_cv_oof_platt_slope=None,
        train_pos_rate=pos_rate,
        inner_cv_split_count=len(split_artifacts),
        inner_cv_oof_count=len(oof_indices),
        inner_cv_fold_transformers=tuple(art.transformer for art in split_artifacts),
        inner_cv_oof_indices=tuple(int(i) for i in oof_indices.tolist()),
        inner_cv_oof_predictions=tuple(float(v) for v in oof_ev_valid.tolist()),
    )


def evaluate_fold1_switch_rule(f1_enet_model: FittedPilotFoldModel) -> dict[str, Any]:
    """Evaluate predetermined Fold-1 training-only switch rule (zero outer validation peeking)."""
    minority = min(f1_enet_model.train_pos_rate, 1.0 - f1_enet_model.train_pos_rate)
    platt_slope = f1_enet_model.inner_cv_oof_platt_slope
    cond_imbalance = minority < SWITCH_MINORITY_CLASS_MIN
    cond_platt = platt_slope is None or platt_slope <= 0.0
    switch_to_ridge = cond_imbalance or cond_platt
    selected_family: EstimatorFamily = (
        "M_TIER1_RIDGE_NET_R" if switch_to_ridge else "M_TIER1_ENET_LOGISTIC"
    )
    companion_family: EstimatorFamily = (
        "M_TIER1_ENET_LOGISTIC" if switch_to_ridge else "M_TIER1_RIDGE_NET_R"
    )
    return {
        "evaluated_strictly_on": "FOLD_1_TRAINING_SPLIT_ONLY",
        "train_f1_pos_rate": round(f1_enet_model.train_pos_rate, 6),
        "train_f1_minority_rate": round(minority, 6),
        "inner_cv_oof_platt_slope_f1": None if platt_slope is None else round(platt_slope, 6),
        "triggered_class_imbalance_lt_0_15": cond_imbalance,
        "triggered_platt_slope_le_0": cond_platt,
        "switched_to_ridge": switch_to_ridge,
        "active_primary_estimator": selected_family,
        "companion_diagnostic_estimator": companion_family,
    }


# ---------------------------------------------------------------------------
# Frozen Comparators C0, C1_SIMPLE_RANK, C2_STRATIFIED_SHUFFLE
# ---------------------------------------------------------------------------


def score_c1_simple_rank(
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    *,
    target_train_selection_rate: float,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Frozen heuristic C1: z(d * taker_buy_imbalance) + z(rel_quote_volume_20) - z(|crowding_overlay_score|).

    Mean/std computed strictly on train_df; missing components imputed to 0.0 so zero events dropped.
    Threshold selects top q_match quantile matching primary arm's training-fold selection rate (>= 0.25).
    """

    def _raw_components(df: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        d = df["direction"].to_numpy(dtype="float64")
        tbi = (
            d * pd.to_numeric(df["taker_buy_imbalance"], errors="coerce").to_numpy(dtype="float64")
            if "taker_buy_imbalance" in df.columns
            else np.full(len(df), np.nan)
        )
        rqv = (
            pd.to_numeric(df["rel_quote_volume_20"], errors="coerce").to_numpy(dtype="float64")
            if "rel_quote_volume_20" in df.columns
            else np.full(len(df), np.nan)
        )
        crowd = (
            np.abs(pd.to_numeric(df["crowding_overlay_score"], errors="coerce").to_numpy(dtype="float64"))
            if "crowding_overlay_score" in df.columns
            else np.full(len(df), np.nan)
        )
        return tbi, rqv, crowd

    tr_c = _raw_components(train_df)
    va_c = _raw_components(val_df)

    def _fit_z(tr_arr: np.ndarray, va_arr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        fin = tr_arr[np.isfinite(tr_arr)]
        if len(fin) < 2:
            return np.zeros(len(tr_arr)), np.zeros(len(va_arr))
        mu = float(np.mean(fin))
        sd = float(np.std(fin, ddof=0))
        if sd <= 1e-12:
            return np.zeros(len(tr_arr)), np.zeros(len(va_arr))
        z_tr = np.where(np.isfinite(tr_arr), (tr_arr - mu) / sd, 0.0)
        z_va = np.where(np.isfinite(va_arr), (va_arr - mu) / sd, 0.0)
        return z_tr, z_va

    z1_tr, z1_va = _fit_z(tr_c[0], va_c[0])
    z2_tr, z2_va = _fit_z(tr_c[1], va_c[1])
    z3_tr, z3_va = _fit_z(tr_c[2], va_c[2])

    s_tr = z1_tr + z2_tr - z3_tr
    s_va = z1_va + z2_va - z3_va
    q_match = max(MIN_TRAIN_SELECTION_RATE, min(1.0, float(target_train_selection_rate)))
    tau_c1 = float(np.quantile(s_tr, 1.0 - q_match)) if len(s_tr) > 0 else 0.0
    sel_va = s_va >= tau_c1
    return s_va, sel_va, tau_c1


def run_c2_stratified_shuffle_test(
    val_df: pd.DataFrame,
    selected_mask: np.ndarray,
    realized_net_r: np.ndarray,
    *,
    n_permutations: int = 1000,
    seed: int = 20261209,
) -> dict[str, Any]:
    """Stratified within-(val_fold, symbol) permutation test of selected mean net R (C2)."""
    sel = np.asarray(selected_mask, dtype=bool)
    y = np.asarray(realized_net_r, dtype="float64")
    n_sel = int(np.sum(sel))
    if n_sel == 0 or len(y) == 0:
        return {"observed_mean_r": 0.0, "shuffle_mean_r": 0.0, "one_sided_p": 1.0, "n_permutations": n_permutations}

    obs_mean = float(np.mean(y[sel]))
    rng = np.random.default_rng(seed)

    folds = (
        val_df["val_fold_assigned"].astype(str).to_numpy()
        if "val_fold_assigned" in val_df.columns
        else np.full(len(val_df), "ALL")
    )
    syms = val_df["symbol"].astype(str).to_numpy()
    strata: dict[tuple[str, str], tuple[np.ndarray, int]] = {}
    for f_val in sorted(set(folds.tolist())):
        for s_val in sorted(set(syms.tolist())):
            idx = np.flatnonzero((folds == f_val) & (syms == s_val))
            if len(idx) > 0:
                k_sel = int(np.sum(sel[idx]))
                strata[(f_val, s_val)] = (idx, k_sel)

    perm_means = np.empty(n_permutations, dtype="float64")
    for b in range(n_permutations):
        total = 0.0
        for idx, k_sel in strata.values():
            if k_sel > 0:
                chosen = rng.choice(idx, size=k_sel, replace=False)
                total += float(np.sum(y[chosen]))
        perm_means[b] = total / float(n_sel)

    p_val = float((1 + np.sum(perm_means >= obs_mean)) / (n_permutations + 1))
    return {
        "observed_mean_r": round(obs_mean, 6),
        "shuffle_mean_r": round(float(np.mean(perm_means)), 6),
        "shuffle_std_r": round(float(np.std(perm_means, ddof=1)), 6) if n_permutations > 1 else 0.0,
        "one_sided_p": round(p_val, 6),
        "n_permutations": n_permutations,
        "seed": seed,
    }


__all__ = [
    "PRIMARY_SYMBOLS",
    "EstimatorFamily",
    "FittedFoldTransformer",
    "FittedPilotFoldModel",
    "InnerCvSplitArtifact",
    "compute_inverse_concurrency_weights",
    "evaluate_fold1_switch_rule",
    "fit_enet_fold_model",
    "fit_fold_transformer",
    "fit_platt_scaling",
    "fit_ridge_fold_model",
    "fit_weighted_enet_logistic",
    "fit_weighted_ridge",
    "run_c2_stratified_shuffle_test",
    "score_c1_simple_rank",
]
