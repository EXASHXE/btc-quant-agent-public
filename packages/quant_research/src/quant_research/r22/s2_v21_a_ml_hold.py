"""V21-A-ML-HOLD: Post-entry incremental value (ML-2 Delta V_t) per Astra Spec 1.6-1.7.

Strict causality and scientific invariants:
  - Trains ONLY on ADVERSE_PROXY ``delta_r = r_continue - r_exit_now`` from Wave 1
    ``checkpoints.parquet`` (``eligible_policy & label_valid & coverage_ok``).
  - Strictly NEVER reads or imports the diagnostic summary parquet from Wave 1.
  - Strictly whitelisted 8 causal features ``x1_age_fraction .. x8_sync_persistence``
    (``feature_max_available_ms <= checkpoint_ms``), pooled across BTCUSDT/ETHUSDT/SOLUSDT.
  - Per-origin checkpoint weighting: checkpoints sharing an ``origin_id`` have total weight 1.0.
  - Exactly two fixed models (zero hyperparameter / threshold grid search, tracked separately
    in ``M_v21``):
      1. ``V21_ML2_LOGISTIC`` (``M_v21 +1``): weighted soft-label L2 logistic regression
         (``K = max(1, max_train(|Y|))``, ``z = (Y + K) / (2K)``, ``lambda = 0.01``).
      2. ``V21_ML2_TREE`` (``M_v21 +1``): deterministic shallow RegressionTree on raw ``delta_r``
         (``max_depth = 2``, ``max_leaf_nodes = 4``, ``min_distinct_origins_per_leaf = 40``,
         ``weighted_squared_error``, ``leaf_shrinkage = 20`` origin-equivalents, ``seed = 21``).
  - Expanding origin-grouped temporal CV (``2023_H2``, ``2024``, ``2025``, ``2026_stub``) with
    strict ``>= 74h10m`` (``267_000_000 ms``) purge + ``label_maturity_ms < S``, zero
    cross-fold ``origin_group_id`` overlap, and ``>= 100`` distinct valid train origins
    (else fallback to frozen X3 and tag ``INSUFFICIENT_SUPPORT``).
  - Anti-X4 early de-risking policy boundary:
      1. Mandatory protective / forced / time cap executes first;
      2. Else if frozen X3 / X3_PROT says EXIT -> EXIT (never veto frozen exit, never extend
         24H/72H cap, never modify BTC 24H+ floor/trail);
      3. Else if ``checkpoint_h in {4, 8, 12}`` AND ``features_valid`` AND ``delta_v_hat < 0`` -> EXIT;
      4. Else -> follow frozen strategy.
  - Dual reporting: (a) fixed 889-entry exit attribution AND (b) full signal-calendar
    re-admission in exact 5m Decimal shared-margin replay (``PORT_AGG_75+BATCH`` &
    ``PORT_MOD_175+BATCH``), where (b) determines final verdict across all 9 Astra Spec 1.7 gates.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from heapq import heappop, heappush
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .._common import ZERO, D, ResearchError, exact
from ..records import LookaheadError
from . import lifecycle as life
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    OOS_START_MS,
    EpisodeResult,
    V15AssetPath,
)
from .s2_v15_exec_kernel import L3Signal, _EpisodeSettled
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import (
    COSTS,
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
    ExtendedExitPolicySpec,
    make_short72_paths,
)
from .s2_v15_short72_exec import _X3ProtEpisodeManager, assert_short72_episode_parity
from .s2_v20_port_engine import (
    INITIAL,
    PHASES,
    PortfolioResult,
    Trade,
    _postings,
    prepare,
)
from .s2_v20_port_risk import FLOOR, TIERS, Exposure, PortfolioRiskSpec, allocate_batch
from .s2_v20_port_study import _key
from .s2_v21_a_ml_entry import ML1_FOLDS, block_se_stats
from .s2_v21_a_path_diag import (
    CHECKPOINT_HOURS,
    BarSnapshot,
    Flow5m,
    compute_checkpoint_features,
)
from .s2_v21_a_port import (
    VARIANT_BY_NAME,
    _compute_4h_marked_exposure,
    paired_v21,
    score_v21,
    simulate_v21,
)

BASE, ADV = COSTS
_HALF = D("0.5")
_ONE = D("1")

WAVE1_EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V21-A-WAVE1-20261218")

ML2_FEATURE_NAMES: tuple[str, ...] = (
    "x1_age_fraction",
    "x2_signed_move_r",
    "x3_mfe_so_far_r",
    "x4_mae_so_far_r",
    "x5_breakout_acceptance",
    "x6_volume_continuation",
    "x7_spot_perp_response",
    "x8_sync_persistence",
)

ML2_CHECKPOINT_HOURS: tuple[int, ...] = CHECKPOINT_HOURS  # (4, 8, 12)
ML2_FOLDS: tuple[tuple[str, int, int], ...] = ML1_FOLDS
ML2_MIN_TRAIN_ORIGINS: int = 100

ML2_LOGISTIC_LAMBDA: float = 0.01

ML2_TREE_MAX_DEPTH: int = 2
ML2_TREE_MAX_LEAF_NODES: int = 4
ML2_TREE_MIN_DISTINCT_ORIGINS: int = 40
ML2_TREE_LEAF_SHRINKAGE: float = 20.0
ML2_TREE_SEED: int = 21

ML2_MODEL_NAMES: tuple[str, ...] = ("V21_ML2_LOGISTIC", "V21_ML2_TREE")
ML2_PARENT_VARIANTS: tuple[str, ...] = ("PORT_AGG_75+BATCH", "PORT_MOD_175+BATCH")


class DeltaVModel(Protocol):
    """Unified deterministic interface for trained ML-2 fold models."""

    def predict(self, x: np.ndarray) -> np.ndarray: ...

    def predict_one(self, x_row: np.ndarray) -> float: ...


# ---------------------------------------------------------------------------
# 1. Read-Only Wave 1 Dataset Loading & Per-Origin Weighting
# ---------------------------------------------------------------------------


def load_wave1_ml2_inputs(
    evidence_dir: Path = WAVE1_EVIDENCE_DIR,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Load read-only Wave 1 origins, entry_tickets, and checkpoints with strict causal guards."""
    origins_df = pq.read_table(evidence_dir / "origins.parquet").to_pandas()
    tickets_df = pq.read_table(evidence_dir / "entry_tickets.parquet").to_pandas()
    cp_df = pq.read_table(evidence_dir / "checkpoints.parquet").to_pandas()

    if origins_df["origin_ms"].ge(DEV_CUTOFF_MS).any():
        raise LookaheadError("Holdout origin detected in origins.parquet")
    if (origins_df["origin_ms"] + PURGE_72H_MS >= DEV_CUTOFF_MS).any():
        raise LookaheadError("Purge boundary violation in origins.parquet")
    if (cp_df["feature_max_available_ms"] > cp_df["checkpoint_ms"]).any():
        raise LookaheadError("Feature availability leak in checkpoints.parquet")
    if cp_df["checkpoint_ms"].ge(DEV_CUTOFF_MS).any():
        raise LookaheadError("Checkpoint reaches Holdout cutoff")
    if cp_df["label_maturity_ms"].dropna().ge(DEV_CUTOFF_MS).any():
        raise LookaheadError("Label maturity reaches Holdout cutoff")

    missing_cols = [c for c in ML2_FEATURE_NAMES if c not in cp_df.columns]
    if missing_cols:
        raise ResearchError(f"Missing whitelisted ML-2 features in checkpoints: {missing_cols}")

    return origins_df, tickets_df, cp_df


def compute_origin_weights(origin_ids: np.ndarray | pd.Series) -> np.ndarray:
    """Assign equal per-origin total weight 1.0 across all checkpoints of each origin_id."""
    arr = np.asarray(origin_ids)
    n = len(arr)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    counts = Counter(arr.tolist())
    weights = np.fromiter((1.0 / counts[oid] for oid in arr.tolist()), dtype=np.float64, count=n)
    return weights


# ---------------------------------------------------------------------------
# 2. Primary Model: V21_ML2_LOGISTIC (Weighted Soft-Label L2 Logistic)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SoftLabelL2LogisticFit:
    intercept: float
    weights: np.ndarray  # float64[D]
    mean: np.ndarray  # float64[D]
    std: np.ndarray  # float64[D]
    scale_k: float
    lam: float
    iterations: int
    grad_inf_norm: float

    def predict_proba(self, x: np.ndarray) -> np.ndarray:
        z = _weighted_standardize_apply(x, self.mean, self.std)
        logits = np.clip(self.intercept + z @ self.weights, -35.0, 35.0)
        return 1.0 / (1.0 + np.exp(-logits))

    def predict(self, x: np.ndarray) -> np.ndarray:
        p = self.predict_proba(x)
        return self.scale_k * (2.0 * p - 1.0)

    def predict_one(self, x_row: np.ndarray) -> float:
        x2 = np.asarray(x_row, dtype=np.float64).reshape(1, -1)
        return float(self.predict(x2)[0])

    def as_dict(self, feature_names: tuple[str, ...] = ML2_FEATURE_NAMES) -> dict[str, Any]:
        return {
            "scale_k": self.scale_k,
            "lambda": self.lam,
            "intercept": self.intercept,
            "weights": dict(zip(feature_names, self.weights.tolist(), strict=True)),
            "mean": dict(zip(feature_names, self.mean.tolist(), strict=True)),
            "std": dict(zip(feature_names, self.std.tolist(), strict=True)),
            "iterations": self.iterations,
            "grad_inf_norm": self.grad_inf_norm,
        }


def _weighted_standardize_fit(
    x_train: np.ndarray, weights: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    x = np.asarray(x_train, dtype=np.float64)
    w = np.asarray(weights, dtype=np.float64)
    if not np.isfinite(x).all():
        raise ResearchError("Non-finite feature encountered in ML-2 training fold")
    w_sum = float(w.sum())
    if w_sum <= 0.0:
        raise ResearchError("Non-positive total sample weight in ML-2 training fold")
    wn = w / w_sum
    mean = wn @ x
    var = wn @ ((x - mean) ** 2)
    std = np.sqrt(np.maximum(var, 0.0))
    std = np.where(std > 1e-12, std, 1.0)
    return _weighted_standardize_apply(x, mean, std), mean, std


def _weighted_standardize_apply(x: np.ndarray, mean: np.ndarray, std: np.ndarray) -> np.ndarray:
    arr = np.asarray(x, dtype=np.float64)
    return (arr - mean) / std


def fit_soft_label_l2_logistic(
    x_train: np.ndarray,
    y_train: np.ndarray,
    weights: np.ndarray,
    *,
    lam: float = ML2_LOGISTIC_LAMBDA,
    max_iter: int = 100,
    tol: float = 1e-12,
) -> SoftLabelL2LogisticFit:
    """Exact deterministic weighted Newton-Raphson soft-label L2 logistic regression.

    Per Astra Spec 1.6:
      - ``K = max(1.0, max_train(|Y|))``
      - ``z_i = (Y_i + K) / (2 * K)`` in ``[0, 1]``
      - Minimizes weighted binary cross-entropy normalized by total weight ``W = sum(w_i)``
        plus ``(lam / 2) * ||beta||_2^2`` (intercept unpenalized), with train-fold mean/std
        feature standardization only.
      - Predicts ``delta_v_hat = K * (2 * p - 1)``.
    """
    if lam <= 0.0:
        raise ResearchError(f"L2 penalty lam must be positive, got {lam!r}")
    x = np.asarray(x_train, dtype=np.float64)
    y = np.asarray(y_train, dtype=np.float64)
    w = np.asarray(weights, dtype=np.float64)
    n, d = x.shape
    if n < 2 or len(y) != n or len(w) != n:
        raise ResearchError("Invalid training data shape for soft-label L2 logistic")
    if not np.isfinite(y).all() or not np.isfinite(w).all() or np.any(w <= 0.0):
        raise ResearchError("Invalid non-finite label or non-positive weight")

    scale_k = float(max(1.0, float(np.max(np.abs(y)))))
    z_target = np.clip((y + scale_k) / (2.0 * scale_k), 0.0, 1.0)
    x_std, mean, std = _weighted_standardize_fit(x, w)
    wn = w / float(w.sum())

    z_aug = np.column_stack((np.ones(n, dtype=np.float64), x_std))
    theta = np.zeros(d + 1, dtype=np.float64)
    z_bar = float(np.clip(np.dot(wn, z_target), 1e-6, 1.0 - 1e-6))
    theta[0] = float(np.log(z_bar / (1.0 - z_bar)))
    pen_diag = np.array([0.0] + [lam] * d, dtype=np.float64)

    def _loss(th: np.ndarray) -> float:
        eta = z_aug @ th
        ll = (
            np.where(eta >= 0.0, eta + np.log1p(np.exp(-eta)), np.log1p(np.exp(eta)))
            - z_target * eta
        )
        return float(np.dot(wn, ll) + 0.5 * lam * np.dot(th[1:], th[1:]))

    grad_norm = float("inf")
    it = 0
    for it in range(1, max_iter + 1):
        eta = np.clip(z_aug @ theta, -35.0, 35.0)
        p = 1.0 / (1.0 + np.exp(-eta))
        grad = z_aug.T @ (wn * (p - z_target)) + pen_diag * theta
        grad_norm = float(np.max(np.abs(grad)))
        if grad_norm < tol:
            break
        w_diag = wn * np.maximum(p * (1.0 - p), 1e-12)
        hess = (z_aug.T * w_diag) @ z_aug + np.diag(pen_diag)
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

    return SoftLabelL2LogisticFit(
        intercept=float(theta[0]),
        weights=theta[1:].copy(),
        mean=mean,
        std=std,
        scale_k=scale_k,
        lam=lam,
        iterations=it,
        grad_inf_norm=grad_norm,
    )


# ---------------------------------------------------------------------------
# 3. Sole Challenger: V21_ML2_TREE (Deterministic Depth-2 Shrunk RegressionTree)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TreeNode:
    node_id: int
    depth: int
    n_rows: int
    n_distinct_origins: int
    weight_sum: float
    raw_mean: float
    shrunk_value: float
    feature_idx: int | None = None
    threshold: float | None = None
    left_id: int | None = None
    right_id: int | None = None

    @property
    def is_leaf(self) -> bool:
        return self.feature_idx is None


@dataclass(frozen=True)
class ShrunkOriginRegressionTreeFit:
    nodes: tuple[TreeNode, ...]
    train_mean: float
    max_depth: int
    max_leaf_nodes: int
    min_distinct_origins_per_leaf: int
    leaf_shrinkage: float
    seed: int

    def _predict_single(self, row: np.ndarray) -> float:
        node = self.nodes[0]
        while not node.is_leaf:
            assert (
                node.feature_idx is not None
                and node.threshold is not None
                and node.left_id is not None
                and node.right_id is not None
            )
            if float(row[node.feature_idx]) <= node.threshold:
                node = self.nodes[node.left_id]
            else:
                node = self.nodes[node.right_id]
        return float(node.shrunk_value)

    def predict(self, x: np.ndarray) -> np.ndarray:
        arr = np.asarray(x, dtype=np.float64)
        return np.fromiter(
            (self._predict_single(arr[i]) for i in range(len(arr))),
            dtype=np.float64,
            count=len(arr),
        )

    def predict_one(self, x_row: np.ndarray) -> float:
        return self._predict_single(np.asarray(x_row, dtype=np.float64).reshape(-1))

    @property
    def n_leaves(self) -> int:
        return sum(1 for nd in self.nodes if nd.is_leaf)

    @property
    def realized_depth(self) -> int:
        return max((nd.depth for nd in self.nodes), default=0)

    def as_dict(self, feature_names: tuple[str, ...] = ML2_FEATURE_NAMES) -> dict[str, Any]:
        return {
            "train_mean": self.train_mean,
            "max_depth": self.max_depth,
            "max_leaf_nodes": self.max_leaf_nodes,
            "min_distinct_origins_per_leaf": self.min_distinct_origins_per_leaf,
            "leaf_shrinkage": self.leaf_shrinkage,
            "seed": self.seed,
            "n_leaves": self.n_leaves,
            "realized_depth": self.realized_depth,
            "nodes": [
                {
                    "node_id": nd.node_id,
                    "depth": nd.depth,
                    "is_leaf": nd.is_leaf,
                    "n_rows": nd.n_rows,
                    "n_distinct_origins": nd.n_distinct_origins,
                    "weight_sum": nd.weight_sum,
                    "raw_mean": nd.raw_mean,
                    "shrunk_value": nd.shrunk_value,
                    "feature": feature_names[nd.feature_idx]
                    if nd.feature_idx is not None
                    else None,
                    "threshold": nd.threshold,
                    "left_id": nd.left_id,
                    "right_id": nd.right_id,
                }
                for nd in self.nodes
            ],
        }


def _weighted_sse(y: np.ndarray, w: np.ndarray) -> float:
    w_sum = float(w.sum())
    if w_sum <= 0.0:
        return 0.0
    wy = float(np.dot(w, y))
    wy2 = float(np.dot(w, y * y))
    return float(max(0.0, wy2 - (wy * wy) / w_sum))


def _find_best_origin_split(
    x: np.ndarray,
    y: np.ndarray,
    w: np.ndarray,
    origin_codes: np.ndarray,
    indices: np.ndarray,
    min_distinct_origins: int,
) -> tuple[float, int, float, np.ndarray, np.ndarray] | None:
    """Find best weighted-SSE split satisfying >= min_distinct_origins in BOTH children."""
    if len(indices) < 2:
        return None
    sub_x = x[indices]
    sub_y = y[indices]
    sub_w = w[indices]
    sub_o = origin_codes[indices]

    parent_sse = _weighted_sse(sub_y, sub_w)
    total_w = float(sub_w.sum())
    total_wy = float(np.dot(sub_w, sub_y))
    total_wy2 = float(np.dot(sub_w, sub_y * sub_y))

    # Map local origin codes to 0..U-1 for O(1) incremental distinct-origin counting
    _, local_o = np.unique(sub_o, return_inverse=True)
    n_unique_origins = int(local_o.max()) + 1 if len(local_o) else 0
    if n_unique_origins < 2 * min_distinct_origins:
        return None
    total_origin_counts = np.bincount(local_o, minlength=n_unique_origins)

    best: tuple[float, int, float, np.ndarray, np.ndarray] | None = None
    best_gain = 1e-12

    n_rows, n_feat = sub_x.shape
    for feat_idx in range(n_feat):
        col = sub_x[:, feat_idx]
        order = np.argsort(col, kind="mergesort")
        s_col = col[order]
        s_y = sub_y[order]
        s_w = sub_w[order]
        s_o = local_o[order]

        left_counts = np.zeros(n_unique_origins, dtype=np.int64)
        left_distinct = 0
        right_distinct = n_unique_origins
        w_l = 0.0
        wy_l = 0.0
        wy2_l = 0.0

        for pos in range(n_rows - 1):
            oi = int(s_o[pos])
            if left_counts[oi] == 0:
                left_distinct += 1
            left_counts[oi] += 1
            if left_counts[oi] == total_origin_counts[oi]:
                right_distinct -= 1

            wi = float(s_w[pos])
            yi = float(s_y[pos])
            w_l += wi
            wy_l += wi * yi
            wy2_l += wi * yi * yi

            # Only split between strictly distinct feature values
            if s_col[pos] >= s_col[pos + 1] - 1e-15:
                continue
            if left_distinct < min_distinct_origins or right_distinct < min_distinct_origins:
                continue
            w_r = total_w - w_l
            if w_l <= 0.0 or w_r <= 0.0:
                continue

            wy_r = total_wy - wy_l
            wy2_r = total_wy2 - wy2_l
            sse_l = max(0.0, wy2_l - (wy_l * wy_l) / w_l)
            sse_r = max(0.0, wy2_r - (wy_r * wy_r) / w_r)
            gain = parent_sse - (sse_l + sse_r)

            if gain > best_gain + 1e-12:
                best_gain = gain
                thresh = 0.5 * float(s_col[pos] + s_col[pos + 1])
                left_idx = indices[order[: pos + 1]]
                right_idx = indices[order[pos + 1 :]]
                best = (float(gain), feat_idx, thresh, left_idx, right_idx)

    return best


def fit_shrunk_origin_regression_tree(
    x_train: np.ndarray,
    y_train: np.ndarray,
    weights: np.ndarray,
    origin_ids: np.ndarray | pd.Series,
    *,
    max_depth: int = ML2_TREE_MAX_DEPTH,
    max_leaf_nodes: int = ML2_TREE_MAX_LEAF_NODES,
    min_distinct_origins_per_leaf: int = ML2_TREE_MIN_DISTINCT_ORIGINS,
    leaf_shrinkage: float = ML2_TREE_LEAF_SHRINKAGE,
    seed: int = ML2_TREE_SEED,
) -> ShrunkOriginRegressionTreeFit:
    """Deterministic shallow RegressionTree on raw delta_r with origin-count leaf constraint & shrinkage.

    Fixed Astra Spec 1.6 parameters:
      - ``max_depth = 2``, ``max_leaf_nodes = 4``
      - ``min_distinct_origins_per_leaf = 40`` (distinct ``origin_id`` count)
      - ``criterion = weighted_squared_error``
      - ``leaf_shrinkage = 20`` origin-equivalents toward weighted training mean:
        ``shrunk_L = (sum_{i in L} w_i * y_i + m * train_mean) / (sum_{i in L} w_i + m)``
      - ``seed = 21`` (fully deterministic tie-breaking by feature index & sorted value).
    """
    x = np.asarray(x_train, dtype=np.float64)
    y = np.asarray(y_train, dtype=np.float64)
    w = np.asarray(weights, dtype=np.float64)
    oid_arr = np.asarray(origin_ids)
    n = len(y)
    if n < 1 or len(x) != n or len(w) != n or len(oid_arr) != n:
        raise ResearchError("Invalid training data shape for ShrunkOriginRegressionTree")
    if not np.isfinite(x).all() or not np.isfinite(y).all() or not np.isfinite(w).all():
        raise ResearchError("Non-finite input to ShrunkOriginRegressionTree")
    if np.any(w <= 0.0) or leaf_shrinkage < 0.0:
        raise ResearchError("Invalid sample weights or leaf_shrinkage")

    _, origin_codes = np.unique(oid_arr, return_inverse=True)
    train_mean = float(np.dot(w, y) / float(w.sum()))

    def _make_leaf(node_id: int, depth: int, idx: np.ndarray) -> TreeNode:
        w_sum = float(w[idx].sum())
        wy_sum = float(np.dot(w[idx], y[idx]))
        raw_m = wy_sum / w_sum if w_sum > 0.0 else train_mean
        shrunk = (
            (wy_sum + leaf_shrinkage * train_mean) / (w_sum + leaf_shrinkage)
            if (w_sum + leaf_shrinkage) > 0.0
            else train_mean
        )
        n_orig = len(np.unique(origin_codes[idx]))
        return TreeNode(
            node_id=node_id,
            depth=depth,
            n_rows=len(idx),
            n_distinct_origins=n_orig,
            weight_sum=w_sum,
            raw_mean=float(raw_m),
            shrunk_value=float(shrunk),
        )

    all_idx = np.arange(n, dtype=np.int64)
    nodes: list[TreeNode] = [_make_leaf(0, 0, all_idx)]
    leaf_indices: dict[int, np.ndarray] = {0: all_idx}

    # Best-first growth bounded by max_depth and max_leaf_nodes
    while len(leaf_indices) < max_leaf_nodes:
        best_choice: tuple[float, int, int, float, np.ndarray, np.ndarray] | None = None
        for nid in sorted(leaf_indices):
            nd = nodes[nid]
            if nd.depth >= max_depth:
                continue
            cand = _find_best_origin_split(
                x, y, w, origin_codes, leaf_indices[nid], min_distinct_origins_per_leaf
            )
            if cand is None:
                continue
            gain, feat_idx, thresh, l_idx, r_idx = cand
            if best_choice is None or gain > best_choice[0] + 1e-12:
                best_choice = (gain, nid, feat_idx, thresh, l_idx, r_idx)

        if best_choice is None:
            break

        _, parent_id, feat_idx, thresh, l_idx, r_idx = best_choice
        parent = nodes[parent_id]
        left_id = len(nodes)
        right_id = left_id + 1
        nodes.append(_make_leaf(left_id, parent.depth + 1, l_idx))
        nodes.append(_make_leaf(right_id, parent.depth + 1, r_idx))
        nodes[parent_id] = replace(
            parent,
            feature_idx=feat_idx,
            threshold=thresh,
            left_id=left_id,
            right_id=right_id,
        )
        del leaf_indices[parent_id]
        leaf_indices[left_id] = l_idx
        leaf_indices[right_id] = r_idx

    return ShrunkOriginRegressionTreeFit(
        nodes=tuple(nodes),
        train_mean=train_mean,
        max_depth=max_depth,
        max_leaf_nodes=max_leaf_nodes,
        min_distinct_origins_per_leaf=min_distinct_origins_per_leaf,
        leaf_shrinkage=leaf_shrinkage,
        seed=seed,
    )


# ---------------------------------------------------------------------------
# 4. Expanding Origin-Grouped Temporal CV (Astra Spec 1.6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FoldModelEntry:
    fold_name: str
    start_ms: int
    end_ms: int
    status: str  # "ACTIVE" | "INSUFFICIENT_SUPPORT"
    model: DeltaVModel | None
    train_rows: int
    train_origins: int
    train_origin_groups: int


@dataclass(frozen=True)
class FoldModelSchedule:
    """Maps any origin_ms causally to its frozen trained fold model (or None if inactive)."""

    model_name: str
    folds: tuple[FoldModelEntry, ...]

    def model_for_origin(self, origin_ms: int) -> tuple[str | None, DeltaVModel | None]:
        for entry in self.folds:
            if entry.start_ms <= origin_ms < entry.end_ms:
                if entry.status == "ACTIVE" and entry.model is not None:
                    return entry.fold_name, entry.model
                return entry.fold_name, None
        return None, None


def split_ml2_fold(
    cp_adv: pd.DataFrame,
    fold_start_ms: int,
    fold_end_ms: int,
    *,
    min_train_origins: int = ML2_MIN_TRAIN_ORIGINS,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict[str, Any]]:
    """Strict Astra Spec 1.6 origin-grouped purged expanding split on ADVERSE_PROXY checkpoints.

    Returns ``(train_mask, test_on_policy_mask, test_off_policy_mask, audit_dict)``.
    If distinct valid training origins < ``min_train_origins``, tags ``status = INSUFFICIENT_SUPPORT``
    (caller must fall back to frozen X3 without failing).
    """
    if not (fold_start_ms < fold_end_ms <= DEV_CUTOFF_MS):
        raise LookaheadError(f"Invalid ML-2 fold bounds [{fold_start_ms}, {fold_end_ms})")
    if (cp_adv["cost_profile"] != ADV).any():
        raise ResearchError("ML-2 fold split must run strictly on ADVERSE_PROXY rows")
    if (cp_adv["feature_max_available_ms"] > cp_adv["checkpoint_ms"]).any():
        raise LookaheadError("Feature availability leak detected in ML-2 split")

    origin_ms = cp_adv["origin_ms"].to_numpy(dtype=np.int64)
    maturity = cp_adv["label_maturity_ms"].to_numpy(dtype=np.float64)
    groups = cp_adv["origin_group_id"].to_numpy(dtype=np.int64)
    origin_ids = cp_adv["origin_id"].to_numpy()
    elig_pol = cp_adv["eligible_policy"].to_numpy(dtype=bool)
    elig_cf = cp_adv["eligible_cf"].to_numpy(dtype=bool)
    label_valid = cp_adv["label_valid"].to_numpy(dtype=bool)
    cov_ok = cp_adv["coverage_ok"].to_numpy(dtype=bool)
    feats = cp_adv[list(ML2_FEATURE_NAMES)].to_numpy(dtype=np.float64)
    feats_finite = np.isfinite(feats).all(axis=1)

    if np.any(origin_ms + PURGE_72H_MS >= DEV_CUTOFF_MS):
        raise LookaheadError("Holdout purge violation in ML-2 dataset")
    finite_mat = np.isfinite(maturity)
    if np.any(maturity[finite_mat] >= DEV_CUTOFF_MS):
        raise LookaheadError("Holdout label maturity violation in ML-2 dataset")

    usable_on = elig_pol & label_valid & cov_ok & feats_finite & finite_mat
    usable_off = elig_cf & (~elig_pol) & label_valid & cov_ok & feats_finite & finite_mat

    purged_before = (origin_ms + PURGE_72H_MS <= fold_start_ms) & (maturity < fold_start_ms)
    train_mask = usable_on & purged_before
    in_oos = (origin_ms >= fold_start_ms) & (origin_ms < fold_end_ms)
    test_on_mask = in_oos & elig_pol
    test_off_mask = in_oos & usable_off

    train_groups = set(groups[train_mask].tolist())
    test_groups = set(groups[in_oos].tolist())
    group_overlap = len(train_groups & test_groups)
    if group_overlap != 0:
        raise LookaheadError(f"Cross-fold origin_group_id overlap detected: {group_overlap}")

    if train_mask.any() and (
        np.any(origin_ms[train_mask] + PURGE_72H_MS > fold_start_ms)
        or np.any(maturity[train_mask] >= fold_start_ms)
    ):
        raise LookaheadError("Strict >= 74h10m purge invariant failed on ML-2 train fold")

    n_train_origins = len(set(origin_ids[train_mask].tolist()))
    n_train_groups = len(train_groups)
    n_test_on_origins = len(set(origin_ids[test_on_mask].tolist()))
    n_test_off_origins = len(set(origin_ids[test_off_mask].tolist()))
    status = "ACTIVE" if n_train_origins >= min_train_origins else "INSUFFICIENT_SUPPORT"

    audit = {
        "fold_start_ms": int(fold_start_ms),
        "fold_end_ms": int(fold_end_ms),
        "purge_ms": int(PURGE_72H_MS),
        "status": status,
        "min_train_origins": int(min_train_origins),
        "train_rows": int(train_mask.sum()),
        "train_origins": int(n_train_origins),
        "train_origin_groups": int(n_train_groups),
        "test_on_policy_rows": int(test_on_mask.sum()),
        "test_on_policy_valid_rows": int((in_oos & usable_on).sum()),
        "test_on_policy_origins": int(n_test_on_origins),
        "test_off_policy_rows": int(test_off_mask.sum()),
        "test_off_policy_origins": int(n_test_off_origins),
        "train_last_origin_ms": int(origin_ms[train_mask].max()) if train_mask.any() else None,
        "train_max_maturity_ms": int(maturity[train_mask].max()) if train_mask.any() else None,
        "test_first_origin_ms": int(origin_ms[in_oos].min()) if in_oos.any() else None,
        "test_last_origin_ms": int(origin_ms[in_oos].max()) if in_oos.any() else None,
        "cross_fold_group_overlap": 0,
    }
    return train_mask, test_on_mask, test_off_mask, audit


def _eval_pred_diagnostics(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    weights: np.ndarray,
) -> dict[str, Any]:
    if len(y_true) == 0:
        return {
            "n_rows": 0,
            "weight_sum": 0.0,
            "mean_actual_delta_r": None,
            "mean_pred_delta_v": None,
            "weighted_mse": None,
            "weighted_mae": None,
            "pred_neg_rate": None,
            "actual_neg_rate": None,
            "sign_agreement": None,
            "corr": None,
        }
    wn = weights / float(weights.sum())
    err = y_pred - y_true
    wmse = float(np.dot(wn, err * err))
    wmae = float(np.dot(wn, np.abs(err)))
    mu_y = float(np.dot(wn, y_true))
    mu_p = float(np.dot(wn, y_pred))
    std_y = float(np.sqrt(max(0.0, float(np.dot(wn, (y_true - mu_y) ** 2)))))
    std_p = float(np.sqrt(max(0.0, float(np.dot(wn, (y_pred - mu_p) ** 2)))))
    corr = (
        float(np.dot(wn, (y_true - mu_y) * (y_pred - mu_p)) / (std_y * std_p))
        if std_y > 1e-12 and std_p > 1e-12
        else None
    )
    return {
        "n_rows": len(y_true),
        "weight_sum": float(weights.sum()),
        "mean_actual_delta_r": mu_y,
        "mean_pred_delta_v": mu_p,
        "weighted_mse": wmse,
        "weighted_mae": wmae,
        "pred_neg_rate": float(np.dot(wn, (y_pred < 0.0).astype(np.float64))),
        "actual_neg_rate": float(np.dot(wn, (y_true < 0.0).astype(np.float64))),
        "sign_agreement": float(np.dot(wn, ((y_pred < 0.0) == (y_true < 0.0)).astype(np.float64))),
        "corr": corr,
    }


def fit_ml2_expanding_cv(
    cp_df: pd.DataFrame,
    *,
    folds: tuple[tuple[str, int, int], ...] = ML2_FOLDS,
    min_train_origins: int = ML2_MIN_TRAIN_ORIGINS,
) -> tuple[dict[str, FoldModelSchedule], pd.DataFrame, dict[str, Any]]:
    """Train V21_ML2_LOGISTIC and V21_ML2_TREE on ADVERSE_PROXY checkpoints with expanding CV."""
    cp_adv = (
        cp_df[cp_df["cost_profile"] == ADV]
        .sort_values(["origin_ms", "symbol", "checkpoint_h"])
        .reset_index(drop=True)
    )
    x_all = cp_adv[list(ML2_FEATURE_NAMES)].to_numpy(dtype=np.float64)
    y_all = cp_adv["delta_r"].to_numpy(dtype=np.float64)
    oid_all = cp_adv["origin_id"].to_numpy()
    cov_all = cp_adv["coverage_ok"].to_numpy(dtype=bool)
    feats_finite_all = np.isfinite(x_all).all(axis=1)

    log_entries: list[FoldModelEntry] = []
    tree_entries: list[FoldModelEntry] = []
    fold_reports: dict[str, Any] = {}
    oof_records: list[dict[str, Any]] = []

    off_policy_accum: dict[str, dict[str, list[Any]]] = {
        m: {"y": [], "p": [], "oid": [], "action": []} for m in ML2_MODEL_NAMES
    }
    on_policy_accum: dict[str, dict[str, list[Any]]] = {
        m: {"y": [], "p": [], "oid": []} for m in ML2_MODEL_NAMES
    }

    for fold_name, f_start, f_end in folds:
        tr_mask, te_on_mask, te_off_mask, audit = split_ml2_fold(
            cp_adv, f_start, f_end, min_train_origins=min_train_origins
        )
        active = audit["status"] == "ACTIVE"

        log_fit: SoftLabelL2LogisticFit | None = None
        tree_fit: ShrunkOriginRegressionTreeFit | None = None
        if active:
            tr_w = compute_origin_weights(oid_all[tr_mask])
            log_fit = fit_soft_label_l2_logistic(
                x_all[tr_mask], y_all[tr_mask], tr_w, lam=ML2_LOGISTIC_LAMBDA
            )
            tree_fit = fit_shrunk_origin_regression_tree(
                x_all[tr_mask],
                y_all[tr_mask],
                tr_w,
                oid_all[tr_mask],
                max_depth=ML2_TREE_MAX_DEPTH,
                max_leaf_nodes=ML2_TREE_MAX_LEAF_NODES,
                min_distinct_origins_per_leaf=ML2_TREE_MIN_DISTINCT_ORIGINS,
                leaf_shrinkage=ML2_TREE_LEAF_SHRINKAGE,
                seed=ML2_TREE_SEED,
            )

        log_entries.append(
            FoldModelEntry(
                fold_name=fold_name,
                start_ms=f_start,
                end_ms=f_end,
                status=audit["status"],
                model=log_fit,
                train_rows=audit["train_rows"],
                train_origins=audit["train_origins"],
                train_origin_groups=audit["train_origin_groups"],
            )
        )
        tree_entries.append(
            FoldModelEntry(
                fold_name=fold_name,
                start_ms=f_start,
                end_ms=f_end,
                status=audit["status"],
                model=tree_fit,
                train_rows=audit["train_rows"],
                train_origins=audit["train_origins"],
                train_origin_groups=audit["train_origin_groups"],
            )
        )

        # Build OOS prediction rows across all eligible_cf rows in [f_start, f_end)
        in_oos_cf = (
            (cp_adv["origin_ms"].to_numpy(dtype=np.int64) >= f_start)
            & (cp_adv["origin_ms"].to_numpy(dtype=np.int64) < f_end)
            & cp_adv["eligible_cf"].to_numpy(dtype=bool)
        )
        for idx in np.flatnonzero(in_oos_cf):
            row = cp_adv.iloc[int(idx)]
            feat_ok = bool(cov_all[idx] and feats_finite_all[idx])
            epol = bool(row["eligible_policy"])
            frozen_act = str(row["frozen_action"])

            log_pred: float | None = None
            tree_pred: float | None = None
            if active and feat_ok:
                assert log_fit is not None and tree_fit is not None
                log_pred = log_fit.predict_one(x_all[idx])
                tree_pred = tree_fit.predict_one(x_all[idx])

            def _policy_decision(
                pred: float | None,
                _epol: bool = epol,
                _fa: str = frozen_act,
                _fok: bool = feat_ok,
                _act: bool = active,
            ) -> str:
                if not _epol:
                    return _fa
                if not _act:
                    return "HOLD_INSUFFICIENT_SUPPORT"
                if not _fok or pred is None:
                    return "HOLD_FALLBACK_MISSING_INPUT"
                return "ML2_EXIT" if pred < 0.0 else "HOLD"

            oof_records.append(
                {
                    "fold": fold_name,
                    "fold_status": audit["status"],
                    "origin_id": str(row["origin_id"]),
                    "origin_group_id": int(row["origin_group_id"]),
                    "symbol": str(row["symbol"]),
                    "side": int(row["side"]),
                    "origin_ms": int(row["origin_ms"]),
                    "checkpoint_h": int(row["checkpoint_h"]),
                    "checkpoint_ms": int(row["checkpoint_ms"]),
                    "label_maturity_ms": int(row["label_maturity_ms"])
                    if pd.notna(row["label_maturity_ms"])
                    else None,
                    "eligible_cf": bool(row["eligible_cf"]),
                    "eligible_policy": epol,
                    "coverage_ok": bool(row["coverage_ok"]),
                    "features_valid": feat_ok,
                    "frozen_action": frozen_act,
                    "r_exit_now": float(row["r_exit_now"]) if pd.notna(row["r_exit_now"]) else None,
                    "r_continue": float(row["r_continue"]) if pd.notna(row["r_continue"]) else None,
                    "actual_delta_r": float(row["delta_r"]) if pd.notna(row["delta_r"]) else None,
                    "logistic_pred_delta_v": log_pred,
                    "logistic_policy_action": _policy_decision(log_pred),
                    "tree_pred_delta_v": tree_pred,
                    "tree_policy_action": _policy_decision(tree_pred),
                }
            )

        # On-policy and off-policy diagnostics for this fold
        fold_on_diag: dict[str, Any] = {}
        fold_off_diag: dict[str, Any] = {}
        on_valid_mask = (
            te_on_mask & cov_all & feats_finite_all & cp_adv["label_valid"].to_numpy(dtype=bool)
        )
        for mname, fit_obj in (("V21_ML2_LOGISTIC", log_fit), ("V21_ML2_TREE", tree_fit)):
            if fit_obj is None:
                fold_on_diag[mname] = {
                    "status": "INSUFFICIENT_SUPPORT",
                    "n_rows": int(on_valid_mask.sum()),
                }
                fold_off_diag[mname] = {
                    "status": "INSUFFICIENT_SUPPORT",
                    "n_rows": int(te_off_mask.sum()),
                }
                continue
            if on_valid_mask.any():
                y_on = y_all[on_valid_mask]
                p_on = fit_obj.predict(x_all[on_valid_mask])
                o_on = oid_all[on_valid_mask]
                w_on = compute_origin_weights(o_on)
                fold_on_diag[mname] = _eval_pred_diagnostics(y_on, p_on, w_on)
                on_policy_accum[mname]["y"].extend(y_on.tolist())
                on_policy_accum[mname]["p"].extend(p_on.tolist())
                on_policy_accum[mname]["oid"].extend(o_on.tolist())
            else:
                fold_on_diag[mname] = _eval_pred_diagnostics(np.empty(0), np.empty(0), np.empty(0))
            if te_off_mask.any():
                y_off = y_all[te_off_mask]
                p_off = fit_obj.predict(x_all[te_off_mask])
                o_off = oid_all[te_off_mask]
                a_off = cp_adv.loc[te_off_mask, "frozen_action"].to_numpy()
                w_off = compute_origin_weights(o_off)
                fold_off_diag[mname] = _eval_pred_diagnostics(y_off, p_off, w_off)
                off_policy_accum[mname]["y"].extend(y_off.tolist())
                off_policy_accum[mname]["p"].extend(p_off.tolist())
                off_policy_accum[mname]["oid"].extend(o_off.tolist())
                off_policy_accum[mname]["action"].extend(a_off.tolist())
            else:
                fold_off_diag[mname] = _eval_pred_diagnostics(np.empty(0), np.empty(0), np.empty(0))

        fold_reports[fold_name] = {
            **audit,
            "V21_ML2_LOGISTIC": {
                "fit": log_fit.as_dict() if log_fit is not None else None,
                "on_policy_oos": fold_on_diag["V21_ML2_LOGISTIC"],
                "off_policy_diagnostics": fold_off_diag["V21_ML2_LOGISTIC"],
            },
            "V21_ML2_TREE": {
                "fit": tree_fit.as_dict() if tree_fit is not None else None,
                "on_policy_oos": fold_on_diag["V21_ML2_TREE"],
                "off_policy_diagnostics": fold_off_diag["V21_ML2_TREE"],
            },
        }

    pooled_on: dict[str, Any] = {}
    pooled_off: dict[str, Any] = {}
    for mname in ML2_MODEL_NAMES:
        y_on = np.asarray(on_policy_accum[mname]["y"], dtype=np.float64)
        p_on = np.asarray(on_policy_accum[mname]["p"], dtype=np.float64)
        w_on = compute_origin_weights(np.asarray(on_policy_accum[mname]["oid"]))
        pooled_on[mname] = _eval_pred_diagnostics(y_on, p_on, w_on)

        y_off = np.asarray(off_policy_accum[mname]["y"], dtype=np.float64)
        p_off = np.asarray(off_policy_accum[mname]["p"], dtype=np.float64)
        o_off = np.asarray(off_policy_accum[mname]["oid"])
        a_off = np.asarray(off_policy_accum[mname]["action"])
        w_off = compute_origin_weights(o_off)
        by_act: dict[str, Any] = {}
        for act in ("EXIT", "EXITED"):
            m_act = a_off == act
            if m_act.any():
                by_act[act] = _eval_pred_diagnostics(
                    y_off[m_act], p_off[m_act], compute_origin_weights(o_off[m_act])
                )
        pooled_off[mname] = {
            "pooled": _eval_pred_diagnostics(y_off, p_off, w_off),
            "by_frozen_action": by_act,
        }

    schedules = {
        "V21_ML2_LOGISTIC": FoldModelSchedule("V21_ML2_LOGISTIC", tuple(log_entries)),
        "V21_ML2_TREE": FoldModelSchedule("V21_ML2_TREE", tuple(tree_entries)),
    }
    oof_df = (
        pd.DataFrame(oof_records)
        .sort_values(["origin_ms", "symbol", "checkpoint_h"])
        .reset_index(drop=True)
    )
    cv_summary = {
        "features": list(ML2_FEATURE_NAMES),
        "min_train_origins": min_train_origins,
        "purge_ms": int(PURGE_72H_MS),
        "folds": fold_reports,
        "pooled_active_oos_on_policy": pooled_on,
        "off_policy_diagnostics": pooled_off,
    }
    return schedules, oof_df, cv_summary


# ---------------------------------------------------------------------------
# 5. Native lifecycle.py Episode Manager for Anti-X4 ML-2 Policy
# ---------------------------------------------------------------------------


@dataclass
class _ML2EpisodeManager(_X3ProtEpisodeManager):
    """Anti-X4 ML-2 episode manager running natively on ``lifecycle.replay``.

    Strict decision tree:
      1. Mandatory protective / forced / time cap executes first;
      2. Else if frozen X3 / X3_PROT says EXIT -> EXIT (never vetoes frozen exit);
      3. Else if ``checkpoint_h in {4, 8, 12}`` AND ``features_valid`` AND ``delta_v_hat < 0`` -> EXIT;
      4. Else -> follow frozen strategy.
    """

    model: DeltaVModel | None = None
    ticket_unit_f: float = 0.0
    tapes: dict[str, Tape5m] | None = None
    flow: Flow5m | None = None
    bar_snapshots: list[BarSnapshot] = None  # type: ignore[assignment]

    entry_exec_notional_sum: Decimal = ZERO
    ml2_checkpoints_evaluated: int = 0
    ml2_exits_triggered: int = 0
    ml2_missing_input_fallbacks: int = 0
    ml2_exit_checkpoint_h: int | None = None
    ml2_exit_pred_delta_v: float | None = None
    frozen_exit_vetoes: int = 0  # invariant: always 0

    def __post_init__(self) -> None:
        super().__post_init__()
        self.bar_snapshots = []

    @property
    @exact
    def executed_entry_vwap(self) -> Decimal | None:
        if self.open_qty_sum <= ZERO:
            return None
        return self.entry_exec_notional_sum / self.open_qty_sum

    @exact
    def decide(
        self,
        now_ms: int,
        bar_close_price: Decimal,
        state: life.State,
        path: V15AssetPath,
    ) -> tuple[life.Intent | life.Cancel, ...]:
        if not self.entry_submitted:
            return super().decide(now_ms, bar_close_price, state, path)

        was_flattening = self.flattening
        actions = super().decide(now_ms, bar_close_price, state, path)

        # Anti-X4 invariant: NEVER veto frozen X3 / X3_PROT / TIME / PROTECTIVE exit!
        if self.flattening or was_flattening or state.quantity == ZERO or state.triggered:
            return actions
        if self.model is None or self.tapes is None or self.flow is None:
            return actions

        elapsed_ms = now_ms - self.origin_ms
        if elapsed_ms not in {h * MS_1H for h in ML2_CHECKPOINT_HOURS}:
            return actions

        cp_h = elapsed_ms // MS_1H
        tape = self.tapes[self.asset]
        k_last = tape.bar_index_for_open(now_ms - MS_5M)
        mv = bool(tape.mark_valid[k_last])
        mc = float(tape.m_close[k_last]) if mv else float("nan")
        ev = self.executed_entry_vwap

        # Include current completed bar k_last (available at now_ms before on_step fires)
        cur_snap = BarSnapshot(
            open_ms=int(tape.time[k_last]),
            close_ms=now_ms,
            bar_idx=k_last,
            perp_close=float(tape.close[k_last]),
            mark_close=mc,
            mark_valid=mv,
            signed_open_qty=float(state.quantity),
            entry_vwap_to_date=float(ev) if ev is not None else float("nan"),
            cum_funding_usdt=float(self.funding_usdt),
            cum_fees_usdt=float(self.fees_usdt),
            cum_impact_usdt=float(self.impact_usdt),
            path_alive=True,
            stop_triggered=False,
            exit_triggered=False,
            exit_event="",
        )
        prefix = [*self.bar_snapshots, cur_snap]
        feats = compute_checkpoint_features(
            symbol=self.asset,
            side=self.side,
            origin_ms=self.origin_ms,
            checkpoint_h=cp_h,
            signal_close=float(self.signal_close),
            ticket_unit=self.ticket_unit_f,
            hard_bars_prefix=prefix,
            tapes=self.tapes,
            flow=self.flow,
        )
        if feats["feature_max_available_ms"] > now_ms:
            raise LookaheadError("ML-2 live feature availability leak")

        vec = np.array([float(feats[k]) for k in ML2_FEATURE_NAMES], dtype=np.float64)
        self.ml2_checkpoints_evaluated += 1
        if (not feats["coverage_ok"]) or (not np.isfinite(vec).all()):
            self.ml2_missing_input_fallbacks += 1
            return actions

        pred_dv = self.model.predict_one(vec)
        if pred_dv < 0.0:
            self.flattening = True
            self.exit_reason = f"ML2_EXIT_{cp_h}H"
            self.ml2_exits_triggered += 1
            self.ml2_exit_checkpoint_h = cp_h
            self.ml2_exit_pred_delta_v = float(pred_dv)
            actions_list = list(actions)
            cancelled_keys = {a.key for a in actions_list if isinstance(a, life.Cancel)}
            flat_prefix = f"{self.ep_id}:f"
            for o in state.orders:
                if (
                    not o.intent.key.startswith(flat_prefix)
                    and o.cancel_ms is None
                    and o.intent.key not in cancelled_keys
                ):
                    actions_list.append(life.Cancel(o.intent.key))
                    cancelled_keys.add(o.intent.key)
            pending_red = sum((o.remaining for o in state.orders if o.intent.stop is None), ZERO)
            uncovered = abs(state.quantity) - pending_red
            if uncovered > ZERO:
                self.flatten_seq += 1
                delta = -uncovered if state.quantity > ZERO else uncovered
                actions_list.append(
                    life.Intent(f"{self.ep_id}:f{self.flatten_seq}", delta, stop=None)
                )
            return tuple(actions_list)

        return actions

    @exact
    def book_step(
        self,
        step: life.Step,
        prev_state: life.State | None,
        prev_time_ms: int | None,
    ) -> None:
        super().book_step(step, prev_state, prev_time_ms)
        for p in step.postings:
            if p.delta and p.phase == "OPEN":
                self.entry_exec_notional_sum += abs(p.delta) * p.price


@dataclass(frozen=True)
class ML2EpisodeOutcome:
    episode: EpisodeResult
    checkpoints_evaluated: int
    ml2_exits_triggered: int
    missing_input_fallbacks: int
    ml2_exit_checkpoint_h: int | None
    ml2_exit_pred_delta_v: float | None
    frozen_exit_vetoes: int


@exact
def run_episode_ml2_lifecycle(
    tapes: dict[str, Tape5m],
    flow: Flow5m,
    *,
    asset: str,
    bar_idx: int,
    side: int,
    atr_4h: Decimal,
    exit_spec: ExtendedExitPolicySpec,
    path: V15AssetPath,
    cash: Decimal,
    stop_px: Decimal,
    planned_qty: Decimal,
    ticket_unit: Decimal,
    model: DeltaVModel | None,
    max_bars_after_cap: int = 48,
) -> ML2EpisodeOutcome:
    """Execute one episode natively on ``lifecycle.replay`` with the Anti-X4 ML-2 manager."""
    tape = tapes[asset]
    origin_ms = int(tape.time[bar_idx])
    budget = cash * path.config.risk_fraction
    sig_close = to_dec(tape.close[bar_idx - 1])
    sig_mark_ok = bool(tape.mark_valid[bar_idx - 1])

    cap_bars = exit_spec.cap_hours * 12
    last_k = min(tape.n_bars - 1, bar_idx + cap_bars + max_bars_after_cap)
    hit_tape_end = last_k == tape.n_bars - 1
    last_close_ms = int(tape.time[last_k]) + MS_5M

    f_lo = int(np.searchsorted(tape.ft, origin_ms, side="right"))
    f_hi = int(np.searchsorted(tape.ft, last_close_ms, side="right"))
    funding_times = tuple(int(x) for x in tape.ft[f_lo:f_hi])

    ep_id = f"{asset}:{origin_ms}:{side}:{exit_spec.label}:ML2"
    mgr = _ML2EpisodeManager(
        asset=asset,
        origin_ms=origin_ms,
        side=side,
        exit_spec=exit_spec,  # type: ignore[arg-type]
        ep_id=ep_id,
        cash0=cash,
        budget=budget,
        entry_atr=atr_4h,
        signal_close=sig_close,
        planned_stop=stop_px,
        planned_qty=planned_qty,
        model=model,
        ticket_unit_f=float(ticket_unit),
        tapes=tapes,
        flow=flow,
    )

    terms = path.terms
    cap_frac = path.config.capacity_fraction
    probe_order = ("low", "high") if path.config.probes == "LOW_THEN_HIGH" else ("high", "low")
    quality = tape.quality
    prov = tape.source_tag

    rem_cap = ZERO
    current_bar_close_px = sig_close
    mark_gap_hit = not sig_mark_ok
    prev_state: life.State | None = None
    prev_time_ms: int | None = None
    settled_box: list[tuple[Decimal, int, bool]] = []
    active_k = bar_idx - 1
    max_cp_ms = origin_ms + max(ML2_CHECKPOINT_HOURS) * MS_1H

    def _rec(
        t_ms: int,
        src: str,
        obs: life.Observation,
        *,
        terminal: bool = False,
        allow_decision: bool = False,
    ) -> life.Record:
        return life.Record(
            instrument=asset,
            source=src,
            time_ms=t_ms,
            available_ms=t_ms,
            value=obs,
            provenance=prov,
            quality=quality,  # type: ignore[arg-type]
            terminal=terminal,
            allow_decision=allow_decision,
        )

    def _record_stream():
        nonlocal rem_cap, current_bar_close_px, mark_gap_hit, active_k
        current_bar_close_px = sig_close
        m_init = tape.mark_price(bar_idx - 1, "close", allow_perp_proxy=True)
        assert m_init is not None
        yield _rec(
            origin_ms,
            f"dec@{bar_idx}",
            life.Observation(mark=m_init, allow_discretionary=False),
            allow_decision=True,
        )
        f_cursor = f_lo
        for k in range(bar_idx, last_k + 1):
            active_k = k
            open_k = int(tape.time[k])
            close_k = open_k + MS_5M
            is_last = k == last_k
            tradable = bool(tape.volume[k] > 0.0)
            if not tape.mark_valid[k]:
                mark_gap_hit = True
            rem_cap = tape.bar_capacity(k, lot=terms.lot, capacity_fraction=cap_frac)

            m_open = tape.mark_price(k, "open", allow_perp_proxy=True)
            assert m_open is not None
            yield _rec(
                open_k,
                f"open@{k}",
                life.Observation(
                    mark=m_open,
                    trade=to_dec(tape.open[k]) if tradable else None,
                    capacity=rem_cap if tradable else ZERO,
                    allow_discretionary=tradable,
                ),
            )

            on_grid_rate: Decimal | None = None
            while f_cursor < f_hi and int(tape.ft[f_cursor]) <= close_k:
                ft_ms = int(tape.ft[f_cursor])
                f_rate_d = to_dec(tape.f_rate[f_cursor])
                f_cursor += 1
                if ft_ms == close_k:
                    on_grid_rate = f_rate_d
                    break
                m_prev = tape.mark_price(k - 1, "close", allow_perp_proxy=True)
                assert m_prev is not None
                if not tape.mark_valid[k - 1]:
                    mark_gap_hit = True
                yield _rec(
                    ft_ms,
                    f"fund@{ft_ms}",
                    life.Observation(
                        mark=m_prev,
                        rate=f_rate_d,
                        capacity=rem_cap if tradable else ZERO,
                        sequence="UNKNOWN" if tradable else None,
                        allow_discretionary=False,
                        protective_low=to_dec(tape.low[k]) if tradable else None,
                        protective_high=to_dec(tape.high[k]) if tradable else None,
                    ),
                )

            for field in probe_order:
                m_ext = tape.mark_price(k, field, allow_perp_proxy=True)
                assert m_ext is not None
                p_ext = to_dec(getattr(tape, field)[k]) if tradable else None
                yield _rec(
                    close_k,
                    f"{field}@{k}",
                    life.Observation(
                        mark=m_ext,
                        capacity=rem_cap if tradable else ZERO,
                        allow_discretionary=False,
                        protective_low=p_ext if field == "low" else None,
                        protective_high=p_ext if field == "high" else None,
                    ),
                )

            m_close = tape.mark_price(k, "close", allow_perp_proxy=True)
            assert m_close is not None
            current_bar_close_px = to_dec(tape.close[k])
            if is_last:
                yield _rec(
                    close_k,
                    f"term@{k}",
                    life.Observation(
                        mark=m_close,
                        trade=current_bar_close_px,
                        capacity=rem_cap if tradable else ZERO,
                        rate=on_grid_rate,
                        sequence=path.config.priority if on_grid_rate is not None else None,
                        allow_discretionary=False,
                    ),
                    terminal=True,
                    allow_decision=False,
                )
            else:
                yield _rec(
                    close_k,
                    f"close@{k}",
                    life.Observation(
                        mark=m_close,
                        rate=on_grid_rate,
                        allow_discretionary=False,
                    ),
                    terminal=False,
                    allow_decision=True,
                )

    def _policy(row: life.Record, state: life.State):
        return mgr.decide(row.available_ms, current_bar_close_px, state, path)

    def _on_step(step: life.Step) -> None:
        nonlocal rem_cap, prev_state, prev_time_ms
        for p in step.postings:
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED") and p.delta:
                used = abs(p.delta)
                if used >= rem_cap > ZERO and (step.state.orders or step.state.triggered):
                    mgr.capacity_clipped = True
                rem_cap = max(ZERO, rem_cap - used)
        mgr.book_step(step, prev_state, prev_time_ms)
        prev_state = step.state
        prev_time_ms = step.record.time_ms

        settled_now = bool(
            step.state.insolvent
            or step.record.terminal
            or (mgr.entry_submitted and step.state.quantity == ZERO and not step.state.orders)
        )
        if settled_now:
            if step.state.insolvent:
                settled_box.append((step.state.cash, step.record.time_ms, False))
                return
            if step.record.terminal:
                unresolved = any(p.phase == "TERMINAL" for p in step.postings) or any(
                    o.status == "EXPIRED" for o in step.finished
                )
                settled_box.append(
                    (step.state.cash, step.record.time_ms, unresolved or hit_tape_end)
                )
                return
            settled_box.append((step.state.cash, step.record.time_ms, False))
            raise _EpisodeSettled

        if (
            model is not None
            and step.record.source.startswith("close@")
            and active_k >= bar_idx
            and step.record.time_ms < max_cp_ms
        ):
            open_k = int(tape.time[active_k])
            close_k = open_k + MS_5M
            mv = bool(tape.mark_valid[active_k])
            mc = float(tape.m_close[active_k]) if mv else float("nan")
            ev = mgr.executed_entry_vwap
            mgr.bar_snapshots.append(
                BarSnapshot(
                    open_ms=open_k,
                    close_ms=close_k,
                    bar_idx=active_k,
                    perp_close=float(tape.close[active_k]),
                    mark_close=mc,
                    mark_valid=mv,
                    signed_open_qty=float(step.state.quantity),
                    entry_vwap_to_date=float(ev) if ev is not None else float("nan"),
                    cum_funding_usdt=float(mgr.funding_usdt),
                    cum_fees_usdt=float(mgr.fees_usdt),
                    cum_impact_usdt=float(mgr.impact_usdt),
                    path_alive=True,
                    stop_triggered=False,
                    exit_triggered=False,
                    exit_event="",
                )
            )

    try:
        life.replay(
            _record_stream(),
            _policy,
            cash=cash,
            terms=terms,
            execution=path.execution,
            funding_times=funding_times,
            scenario=path.config.priority,
            on_step=_on_step,
        )
    except _EpisodeSettled:
        pass

    if not settled_box:
        raise ResearchError(f"ML-2 episode {ep_id} failed to settle")
    final_cash, res_ms, unresolved = settled_box[-1]
    ep = mgr.build_result(
        path=path,
        final_cash=final_cash,
        resolution_ms=res_ms,
        unresolved_tail=unresolved,
        mark_gap_exposed=mark_gap_hit,
        strict_mark_gap_unsupported=False,
    )
    return ML2EpisodeOutcome(
        episode=ep,
        checkpoints_evaluated=mgr.ml2_checkpoints_evaluated,
        ml2_exits_triggered=mgr.ml2_exits_triggered,
        missing_input_fallbacks=mgr.ml2_missing_input_fallbacks,
        ml2_exit_checkpoint_h=mgr.ml2_exit_checkpoint_h,
        ml2_exit_pred_delta_v=mgr.ml2_exit_pred_delta_v,
        frozen_exit_vetoes=mgr.frozen_exit_vetoes,
    )


# ---------------------------------------------------------------------------
# 6. Full Signal-Calendar Re-Admission 5m Decimal Shared-Margin Replay
# ---------------------------------------------------------------------------


@exact
def simulate_v21_ml2(
    tapes: dict[str, Tape5m],
    flows: dict[str, Flow5m],
    signals: dict[str, list[L3Signal]],
    spec: PortfolioRiskSpec,
    schedule: FoldModelSchedule,
    *,
    adverse: bool = False,
    batch_weight: bool = True,
    start_ms: int = OOS_START_MS,
) -> tuple[PortfolioResult, dict[str, Any]]:
    """Chronological 5m Decimal shared-margin replay with Anti-X4 ML-2 early exits & re-admission."""
    if not tapes or set(signals) != set(tapes) or set(flows) != set(tapes) or start_ms % MS_5M:
        raise ResearchError("Missing ML-2 portfolio input or invalid start")
    ends = {t.last_close_ms for t in tapes.values()}
    if len(ends) != 1 or max(ends) >= DEV_CUTOFF_MS:
        raise ResearchError("Misaligned DEV tape endpoints")
    end_ms = ends.pop()
    bars = (end_ms - start_ms) // MS_5M

    sig_sched: dict[int, dict[str, L3Signal]] = defaultdict(dict)
    paths: dict[str, V15AssetPath] = {}
    for a, tape in tapes.items():
        if tape.asset != a or tape.bar_index_for_open(start_ms) < 1:
            raise ResearchError("Asset or warmup mismatch")
        paths[a] = make_short72_paths(a)[int(adverse)]
        for sig in signals[a]:
            t = sig.decision_ms
            if not (
                start_ms <= t < OOS_72H_FULL_DAY_END_EXCL_MS
                and t % MS_4H == 0
                and t + PURGE_72H_MS < DEV_CUTOFF_MS
                and tape.bar_index_for_open(t) == sig.bar_idx
                and a not in sig_sched[t]
            ):
                raise ResearchError("Duplicate, misaligned or out-of-calendar signal")
            sig_sched[t][a] = sig

    trades: list[Trade] = []
    decisions: list[dict[str, Any]] = []
    events: list[tuple[int, str, int, Decimal, Decimal]] = []
    busy: dict[str, Trade] = {}
    quantities: dict[str, Decimal] = defaultdict(lambda: ZERO)
    cash = INITIAL

    ml2_stats = {
        "checkpoints_evaluated": 0,
        "ml2_exits_triggered": 0,
        "ml2_exits_by_h": Counter(),
        "missing_input_fallbacks": 0,
        "frozen_exit_vetoes": 0,
        "active_fold_trades": 0,
    }

    for t in sorted(sig_sched):
        slot = (t - start_ms) // MS_5M * PHASES
        while events and events[0][0] < slot:
            _, a, _, dc, dq = heappop(events)
            cash += dc
            quantities[a] += dq
        busy = {a: tr for a, tr in busy.items() if tr.episode.free_decision_ms > t}

        batch = sig_sched[t]
        nav, held = _compute_4h_marked_exposure(t, cash, quantities, busy, tapes)
        raw_batch = len(batch)
        side_counts = Counter(s.side for s in batch.values())

        tickets, rows = {}, {}
        for a, sig in sorted(batch.items()):
            same_side_batch = side_counts[sig.side]
            batch_mult = _HALF if (batch_weight and same_side_batch == 1) else _ONE
            target = spec.per_trade_risk * batch_mult
            row: dict[str, Any] = {
                "ms": t,
                "asset": a,
                "side": sig.side,
                "policy": sig.exit_spec.label,
                "pre_nav": float(nav),
                "pre_gross": float(held.gross),
                "pre_signed": float(held.signed),
                "pre_leverage": float(held.leverage),
                "open_before": sum(bool(q) for q in quantities.values()),
                "target": float(target),
                "target_exact": str(target),
                "half": batch_mult < _ONE,
                "batch": raw_batch,
                "raw_batch": raw_batch,
                "same_side_batch": same_side_batch,
                "batch_mult": float(batch_mult),
                "dd_mult": 1.0,
                "dd_throttled": False,
                "hwm_4h": float(nav),
                "dd_4h": 0.0,
                "status": "BLOCKED",
                "reasons": [],
            }
            rows[a] = row
            decisions.append(row)
            if a in busy:
                row["reasons"] = ["SAME_SYMBOL"]
                continue
            ticket, reason = prepare(tapes[a], sig, paths[a], nav, target, "A")
            if ticket is None:
                row.update(reasons=["CAPACITY"], detail=reason)
                continue
            tickets[a] = replace(ticket, path=paths[a])

        grants = allocate_batch(spec, held, {a: v.request for a, v in tickets.items()})
        admit = {a: g.risk for a, g in grants.items() if g.risk}
        projected = Exposure(
            held.gross_a + sum(v for a, v in admit.items() if tickets[a].request.sleeve == "A"),
            held.gross + sum(admit.values()),
            held.signed + sum(tickets[a].signal.side * v for a, v in admit.items()),
            held.leverage + sum(tickets[a].request.leverage_per_risk * v for a, v in admit.items()),
        )
        if admit and (
            projected.gross_a > spec.sleeve_a_gross_cap
            or projected.gross > spec.combined_ab_gross_cap
            or abs(projected.signed) > spec.net_same_dir_cap
            or projected.leverage > spec.max_gross_leverage
        ):
            raise ResearchError(f"Admission cap violation at {t}: {projected}")

        sides = {1 if q > 0 else -1 for q in quantities.values() if q}
        for a, ticket in tickets.items():
            row, grant = rows[a], grants[a]
            row["allocated_risk"] = float(grant.risk)
            row["ceiling"] = str(grant.ceiling)
            row["reasons"] = list(grant.reasons)
            if not grant.risk:
                continue
            row.update(
                order_gross=float(projected.gross),
                order_net=float(abs(projected.signed)),
                order_leverage=float(projected.leverage),
            )
            sig, path, tape = ticket.signal, ticket.path, tapes[a]
            qty = (grant.risk / ticket.request.step).to_integral_value() * path.filters.resolve(
                t
            ).lot_step
            cap = tape.bar_capacity(
                sig.bar_idx + 1, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
            )
            if not cap:
                cap = tape.bar_capacity(
                    sig.bar_idx + 2,
                    lot=path.terms.lot,
                    capacity_fraction=path.config.capacity_fraction,
                )
            if cap * ticket.unit < FLOOR * D(row["target_exact"]) * nav:
                row["reasons"].append("CAPACITY")
                continue

            fold_name, fold_model = schedule.model_for_origin(t)
            if fold_model is not None:
                ml2_stats["active_fold_trades"] += 1
                outcome = run_episode_ml2_lifecycle(
                    tapes,
                    flows[a],
                    asset=a,
                    bar_idx=sig.bar_idx,
                    side=sig.side,
                    atr_4h=sig.atr_4h,
                    exit_spec=sig.exit_spec,  # type: ignore[arg-type]
                    path=path,
                    cash=nav,
                    stop_px=ticket.stop,
                    planned_qty=qty,
                    ticket_unit=ticket.unit,
                    model=fold_model,
                )
                ep = outcome.episode
                ml2_stats["checkpoints_evaluated"] += outcome.checkpoints_evaluated
                ml2_stats["ml2_exits_triggered"] += outcome.ml2_exits_triggered
                ml2_stats["missing_input_fallbacks"] += outcome.missing_input_fallbacks
                ml2_stats["frozen_exit_vetoes"] += outcome.frozen_exit_vetoes
                if outcome.ml2_exit_checkpoint_h is not None:
                    ml2_stats["ml2_exits_by_h"][f"{outcome.ml2_exit_checkpoint_h}H"] += 1
                row["ml2_fold"] = fold_name
                row["ml2_exit_h"] = outcome.ml2_exit_checkpoint_h
                row["ml2_exit_pred_dv"] = outcome.ml2_exit_pred_delta_v
            else:
                ep = ticket.price(tape, qty)
                row["ml2_fold"] = fold_name
                row["ml2_exit_h"] = None
                row["ml2_exit_pred_dv"] = None

            if (
                ep.unresolved_tail
                or ep.resolution_ms >= DEV_CUTOFF_MS
                or ep.resolution_ms - t > PURGE_72H_MS
                or ep.exit_reason == "FORCED"
            ):
                raise ResearchError(f"Unsafe ML-2 execution tail {a} {t}")
            tr = Trade(ticket, ep, _postings(ticket, ep, start_ms, tape))
            busy[a] = tr
            for j, (at, dc, dq) in enumerate(tr.postings):
                heappush(events, (at, a, j, dc, dq))
            trades.append(tr)
            if ep.filled_qty < qty:
                row["reasons"].append("CAPACITY")
            if ep.filled:
                row["status"] = "CLIPPED" if row["reasons"] else "ADMITTED"
            row.update(
                qty=float(ep.filled_qty),
                planned_qty=float(qty),
                stop=float(ticket.stop),
                committed=float(tr.committed),
                initial_risk_ratio=float(tr.committed / nav),
                exit_ms=ep.resolution_ms,
                entry_ms=ep.first_fill_ms,
                exit=ep.exit_reason,
                net_pnl=float(ep.net_usdt),
                funding=float(ep.funding_usdt),
                mark_gap=ep.mark_gap_exposed,
            )
        filled = [r for r in rows.values() if r["status"] != "BLOCKED"]
        sides.update(r["side"] for r in filled)
        for row in filled:
            row["simultaneous"] = len(filled)
            row["hedged_third"] = row["open_before"] + len(filled) == 3 and len(sides) == 2

    for _, a, _, dc, dq in sorted(events):
        cash += dc
        quantities[a] += dq
    if any(quantities.values()) or cash != INITIAL + sum(tr.episode.net_usdt for tr in trades):
        raise ResearchError("ML-2 shared cash conservation failed")

    last = max((tr.episode.resolution_ms for tr in trades), default=start_ms)
    if last < OOS_72H_FULL_DAY_END_EXCL_MS:
        bars = min(bars, (OOS_72H_FULL_DAY_END_EXCL_MS - start_ms) // MS_5M)

    ml2_stats["ml2_exits_by_h"] = dict(ml2_stats["ml2_exits_by_h"])
    return PortfolioResult(trades, decisions, cash, start_ms, bars), ml2_stats


def verify_ml2_native_parity(
    tapes: dict[str, Tape5m],
    flows: dict[str, Flow5m],
    result: PortfolioResult,
    parent_result: PortfolioResult,
    schedule: FoldModelSchedule,
    *,
    label: str,
) -> list[dict[str, Any]]:
    """Stratified native Decimal lifecycle.py parity check across ML-2, frozen, and re-admitted trades."""
    parent_keys = {
        (tr.episode.asset, tr.episode.decision_ms)
        for tr in parent_result.trades
        if tr.episode.filled
    }
    strata: dict[str, list[Trade]] = {
        "ml2_exit": [],
        "readmitted": [],
        "frozen_x3": [],
        "protection": [],
    }
    for tr in result.trades:
        ep = tr.episode
        if not ep.filled:
            continue
        if ep.exit_reason.startswith("ML2_EXIT_"):
            strata["ml2_exit"].append(tr)
        if (ep.asset, ep.decision_ms) not in parent_keys:
            strata["readmitted"].append(tr)
        if ep.exit_reason.startswith("X3_INVAL_"):
            strata["frozen_x3"].append(tr)
        if ep.exit_reason.startswith("X3P_") or ep.exit_reason == "PROTECTIVE":
            strata["protection"].append(tr)

    receipts: list[dict[str, Any]] = []
    for grp_name, group in strata.items():
        if not group:
            continue
        for idx in np.linspace(0, len(group) - 1, min(len(group), 8), dtype=int):
            tr = group[int(idx)]
            ep = tr.episode
            _, fold_model = schedule.model_for_origin(ep.decision_ms)
            direct_out = run_episode_ml2_lifecycle(
                tapes,
                flows[ep.asset],
                asset=ep.asset,
                bar_idx=tr.ticket.signal.bar_idx,
                side=ep.side,
                atr_4h=tr.ticket.signal.atr_4h,
                exit_spec=tr.ticket.signal.exit_spec,  # type: ignore[arg-type]
                path=tr.ticket.path,
                cash=tr.ticket.nav,
                stop_px=tr.ticket.stop,
                planned_qty=ep.planned_qty,
                ticket_unit=tr.ticket.unit,
                model=fold_model,
            )
            direct = direct_out.episode
            assert_short72_episode_parity(ep, direct, ctx=f"{label} {grp_name} {ep.decision_ms}")
            if ep.cash_qty_checkpoints != direct.cash_qty_checkpoints or _key(ep) != _key(direct):
                raise ResearchError(f"ML-2 posting/decision flip on {label} {ep.decision_ms}")
            receipts.append(
                {
                    "label": label,
                    "group": grp_name,
                    "asset": ep.asset,
                    "ms": ep.decision_ms,
                    "exit": ep.exit_reason,
                    "cost": ep.cost_name,
                    "net": str(ep.net_usdt),
                    "decision_flips": 0,
                }
            )
    return receipts


# ---------------------------------------------------------------------------
# 7. Dual Reporting: (a) Fixed 889-Entry Attribution & (b) 9-Gate Hard Kill Evaluator
# ---------------------------------------------------------------------------


def _fold_period_returns_from_curves(
    curves: list[dict[str, Any]],
) -> dict[str, dict[str, float]]:
    """Compute exact compounded net_return and MaxDD over the 4 OOS folds from daily NAV curves."""
    fold_bounds = (
        ("2023_H2", "2023-07-01", "2024-01-01"),
        ("2024", "2024-01-01", "2025-01-01"),
        ("2025", "2025-01-01", "2026-01-01"),
        ("2026_stub", "2026-01-01", "2027-01-01"),
    )
    out: dict[str, dict[str, float]] = {}
    for fname, d_lo, d_hi in fold_bounds:
        prev_nav = 10000.0
        for row in curves:
            if row["date"] < d_lo:
                prev_nav = float(row["nav"])
            else:
                break
        sub = [row for row in curves if d_lo <= row["date"] < d_hi]
        if not sub:
            out[fname] = {"net_return": 0.0, "max_dd": 0.0}
            continue
        navs = np.array([prev_nav] + [float(r["nav"]) for r in sub], dtype=np.float64)
        peak = np.maximum.accumulate(navs)
        dd = float(np.max(1.0 - navs / peak))
        out[fname] = {"net_return": float(navs[-1] / prev_nav - 1.0), "max_dd": dd}
    return out


def _paired_weekly_lbwo(
    parent_curves: list[dict[str, Any]],
    child_curves: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute leave-best-7D-week-out of paired excess return (child vs parent) on common UTC days."""
    if len(parent_curves) != len(child_curves):
        raise ResearchError("Mismatched curve lengths for paired LBWO")
    p_wk: dict[int, float] = {}
    c_wk: dict[int, float] = {}
    for pr, cr in zip(parent_curves, child_curves, strict=True):
        if pr["date"] != cr["date"]:
            raise ResearchError("Misaligned dates for paired LBWO")
        dt = datetime.fromisoformat(pr["date"]).replace(tzinfo=UTC)
        wk = int(dt.timestamp()) // 86400 // 7
        p_wk[wk] = p_wk.get(wk, 1.0) * (1.0 + float(pr["daily_return"]))
        c_wk[wk] = c_wk.get(wk, 1.0) * (1.0 + float(cr["daily_return"]))

    wk_ids = sorted(p_wk)
    excess_ratio = {w: c_wk[w] / p_wk[w] for w in wk_ids}
    best_wk = max(wk_ids, key=lambda w: excess_ratio[w])
    total_ratio = float(np.prod([excess_ratio[w] for w in wk_ids]))
    paired_lbwo_ratio = float(total_ratio / excess_ratio[best_wk] - 1.0)
    sum_wk_diff_ex_best = float(
        sum((c_wk[w] - 1.0) - (p_wk[w] - 1.0) for w in wk_ids if w != best_wk)
    )
    return {
        "best_excess_week_id": int(best_wk),
        "best_excess_week_rel": float(excess_ratio[best_wk] - 1.0),
        "paired_excess_total_rel": float(total_ratio - 1.0),
        "paired_lbwo_rel": paired_lbwo_ratio,
        "paired_lbwo_sum_wk_diff": sum_wk_diff_ex_best,
    }


def evaluate_ml2_fixed_entry_attribution(
    cp_df: pd.DataFrame,
    origins_df: pd.DataFrame,
    parent_runs: dict[str, PortfolioResult],
    schedules: dict[str, FoldModelSchedule],
    tapes: dict[str, Tape5m],
    flows: dict[str, Flow5m],
) -> dict[str, Any]:
    """Dual Report Part (a): fixed 889-entry exit attribution strictly on common origins (zero re-admission)."""
    oos_start = ML2_FOLDS[0][1]
    parent_trades_by_cost: dict[str, dict[tuple[str, int], Trade]] = {}
    for cost in COSTS:
        parent_trades_by_cost[cost] = {
            (tr.episode.asset, tr.episode.decision_ms): tr
            for tr in parent_runs[cost].trades
            if tr.episode.filled
        }

    # Index ADVERSE_PROXY checkpoints for fast lookup (BASE reuses trained ADV model via native episode run)
    cp_adv_map: dict[tuple[str, int], dict[int, Any]] = defaultdict(dict)
    cp_adv = cp_df[cp_df["cost_profile"] == ADV]
    for row in cp_adv.itertuples(index=False):
        cp_adv_map[(str(row.symbol), int(row.origin_ms))][int(row.checkpoint_h)] = row

    out: dict[str, Any] = {}
    for mname in ML2_MODEL_NAMES:
        sched = schedules[mname]
        by_cost: dict[str, Any] = {}
        for cost in COSTS:
            t_list: list[int] = []
            r_frozen_list: list[float] = []
            r_ml2_list: list[float] = []
            early_exits = 0
            early_by_h: Counter[str] = Counter()

            for orow in origins_df.itertuples(index=False):
                sym = str(orow.symbol)
                oms = int(orow.origin_ms)
                tr_p = parent_trades_by_cost[cost][(sym, oms)]
                r_f = float(tr_p.episode.net_usdt / tr_p.committed)
                _, fold_model = sched.model_for_origin(oms)

                if fold_model is None:
                    r_m = r_f
                elif cost == ADV:
                    # Exact chronological check across 4H, 8H, 12H from ADVERSE checkpoints
                    cps = cp_adv_map[(sym, oms)]
                    r_m = r_f
                    for h in ML2_CHECKPOINT_HOURS:
                        c = cps[h]
                        if not bool(c.eligible_policy):
                            # Either already exited/stopped or frozen X3 exits here -> never veto
                            break
                        vec = np.array(
                            [float(getattr(c, k)) for k in ML2_FEATURE_NAMES], dtype=np.float64
                        )
                        if (not bool(c.coverage_ok)) or (not np.isfinite(vec).all()):
                            continue
                        if fold_model.predict_one(vec) < 0.0:
                            r_m = float(c.r_exit_now)
                            early_exits += 1
                            early_by_h[f"{h}H"] += 1
                            break
                else:
                    # BASE_PROXY: replay exact fixed entry ticket with exact frozen ADV model
                    out_ep = run_episode_ml2_lifecycle(
                        tapes,
                        flows[sym],
                        asset=sym,
                        bar_idx=tr_p.ticket.signal.bar_idx,
                        side=tr_p.ticket.signal.side,
                        atr_4h=tr_p.ticket.signal.atr_4h,
                        exit_spec=tr_p.ticket.signal.exit_spec,  # type: ignore[arg-type]
                        path=tr_p.ticket.path,
                        cash=tr_p.ticket.nav,
                        stop_px=tr_p.ticket.stop,
                        planned_qty=tr_p.episode.planned_qty,
                        ticket_unit=tr_p.ticket.unit,
                        model=fold_model,
                    )
                    r_m = float(out_ep.episode.net_usdt / tr_p.committed)
                    if out_ep.ml2_exits_triggered:
                        early_exits += 1
                        early_by_h[f"{out_ep.ml2_exit_checkpoint_h}H"] += 1

                t_list.append(oms)
                r_frozen_list.append(r_f)
                r_ml2_list.append(r_m)

            t_arr = np.asarray(t_list, dtype=np.int64)
            rf_arr = np.asarray(r_frozen_list, dtype=np.float64)
            rm_arr = np.asarray(r_ml2_list, dtype=np.float64)
            oos_m = t_arr >= oos_start
            delta_all = rm_arr - rf_arr
            delta_oos = delta_all[oos_m]

            # Top-10% right-tail positive PnL preservation on OOS origins
            rf_oos = rf_arr[oos_m]
            rm_oos = rm_arr[oos_m]
            q90 = float(np.quantile(rf_oos, 0.90))
            top10 = (rf_oos >= q90) & (rf_oos > 0.0)
            top10_total = float(rf_oos[top10].sum())
            tail_ret = float(rm_oos[top10].sum() / top10_total) if top10_total > 0 else 0.0
            tail_flipped = float(np.mean(rm_oos[top10] <= 0.0)) if top10.any() else 1.0

            by_cost[cost] = {
                "n_all_origins": len(t_arr),
                "n_oos_origins": int(oos_m.sum()),
                "early_exits": int(early_exits),
                "early_exits_by_h": dict(early_by_h),
                "mean_r_frozen_all": float(rf_arr.mean()),
                "mean_r_ml2_all": float(rm_arr.mean()),
                "delta_mean_r_all": float(delta_all.mean()),
                "sum_delta_r_all": float(delta_all.sum()),
                "mean_r_frozen_oos": float(rf_oos.mean()),
                "mean_r_ml2_oos": float(rm_oos.mean()),
                "delta_mean_r_oos": float(delta_oos.mean()),
                "sum_delta_r_oos": float(delta_oos.sum()),
                "oos_block_14d": block_se_stats(t_arr[oos_m], delta_oos, 14),
                "oos_block_28d": block_se_stats(t_arr[oos_m], delta_oos, 28),
                "top10_tail_oos": {
                    "q90_r": q90,
                    "n": int(top10.sum()),
                    "frozen_sum_r": top10_total,
                    "ml2_sum_r": float(rm_oos[top10].sum()),
                    "pnl_retention": tail_ret,
                    "flipped_non_profitable_rate": tail_flipped,
                },
            }
        out[mname] = by_cost
    return out


def evaluate_ml2_hard_gates(
    *,
    model_name: str,
    parent_name: str,
    parent_adv_stats: dict[str, Any],
    parent_adv_curves: list[dict[str, Any]],
    parent_adv_run: PortfolioResult,
    parent_base_stats: dict[str, Any],
    ml2_adv_stats: dict[str, Any],
    ml2_adv_curves: list[dict[str, Any]],
    ml2_adv_run: PortfolioResult,
    ml2_adv_meta: dict[str, Any],
    ml2_base_stats: dict[str, Any],
    parity_receipts: list[dict[str, Any]],
    cv_summary: dict[str, Any],
    fixed_attr_adv: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate ALL 9 Astra Spec 1.7 hard kill gates on full signal-calendar re-admission replay."""
    spec = TIERS[VARIANT_BY_NAME[parent_name].tier]
    oos_start = ML2_FOLDS[0][1]

    # Gate 1: Causality
    cross_overlaps = sum(f["cross_fold_group_overlap"] for f in cv_summary["folds"].values())
    g1_causality = bool(
        cross_overlaps == 0
        and ml2_adv_meta["frozen_exit_vetoes"] == 0
        and ml2_adv_stats["unresolved"] == 0
        and ml2_adv_stats["max_elapsed_ms"] <= PURGE_72H_MS
    )

    # Gate 2: Exact 5m Decimal lifecycle.py parity (0 decision flips)
    flips = sum(r["decision_flips"] for r in parity_receipts)
    g2_parity = bool(
        len(parity_receipts) > 0 and flips == 0 and ml2_adv_stats["admission_breaches"] == 0
    )

    # Gate 3: Matched risk envelope
    po = ml2_adv_stats["peak_at_order"]
    g3_matched_risk = bool(
        ml2_adv_stats["admission_breaches"] == 0
        and po["gross"] <= float(spec.sleeve_a_gross_cap) + 1e-12
        and po["net"] <= float(spec.net_same_dir_cap) + 1e-12
        and po["leverage"] <= float(spec.max_gross_leverage) + 1e-12
    )

    # Gate 4: ADV per-opportunity net R lift > 1 SE on BOTH 14D & 28D blocks (full re-admission calendar)
    p_dec = {(d["ms"], d["asset"]): d for d in parent_adv_run.decisions}
    m_dec = {(d["ms"], d["asset"]): d for d in ml2_adv_run.decisions}
    common_keys = sorted(set(p_dec) | set(m_dec))
    oos_keys = [k for k in common_keys if k[0] >= oos_start]

    def _opp_r(d: dict[str, Any] | None) -> float:
        if d is None or d["status"] == "BLOCKED":
            return 0.0
        denom = float(d["pre_nav"]) * float(spec.per_trade_risk)
        return float(d["net_pnl"]) / denom if denom > 0.0 else 0.0

    t_oos = np.asarray([k[0] for k in oos_keys], dtype=np.int64)
    p_opp = np.asarray([_opp_r(p_dec.get(k)) for k in oos_keys], dtype=np.float64)
    m_opp = np.asarray([_opp_r(m_dec.get(k)) for k in oos_keys], dtype=np.float64)
    d_opp = m_opp - p_opp
    b14 = block_se_stats(t_oos, d_opp, 14)
    b28 = block_se_stats(t_oos, d_opp, 28)
    g4_net_r_lift_1se = bool(
        b14["mean"] is not None
        and b14["mean"] > 0.0
        and b14["t_stat"] is not None
        and b28["t_stat"] is not None
        and b14["t_stat"] > 1.0
        and b28["t_stat"] > 1.0
    )

    # Gate 5: ADV Ret/MaxDD >= +10% with MaxDD not increased
    p_rdd = parent_adv_stats["return_over_dd"]
    m_rdd = ml2_adv_stats["return_over_dd"]
    rdd_lift = (
        float(m_rdd / p_rdd - 1.0)
        if p_rdd is not None and p_rdd > 0 and m_rdd is not None
        else None
    )
    dd_not_increased = bool(ml2_adv_stats["max_dd"] <= parent_adv_stats["max_dd"] + 1e-12)
    g5_rdd_and_dd = bool(rdd_lift is not None and rdd_lift >= 0.10 - 1e-12 and dd_not_increased)

    # Gate 6: >= 3/4 OOS periods positive & ex-best-delta-year positive
    p_oos_per = _fold_period_returns_from_curves(parent_adv_curves)
    m_oos_per = _fold_period_returns_from_curves(ml2_adv_curves)
    oos_period_deltas = {
        fname: float(m_oos_per[fname]["net_return"] - p_oos_per[fname]["net_return"])
        for fname, _, _ in ML2_FOLDS
    }
    pos_periods = sum(1 for v in oos_period_deltas.values() if v > 0.0)
    best_delta_period = max(oos_period_deltas, key=lambda k: oos_period_deltas[k])
    ex_best_delta_sum = float(
        sum(v for k, v in oos_period_deltas.items() if k != best_delta_period)
    )
    g6_oos_stability = bool(pos_periods >= 3 and ex_best_delta_sum > 0.0)

    # Gate 7: Top-10% tail preservation >= 90% positive PnL and <= 10% flipped non-profitable
    # Evaluate on matched OOS top-10% parent winners inside full replay (plus compare fixed attribution)
    p_oos_filled = [
        (k, float(p_dec[k]["net_pnl"]) / float(p_dec[k]["committed"]))
        for k in oos_keys
        if k in p_dec and p_dec[k]["status"] != "BLOCKED" and p_dec[k].get("committed", 0.0) > 0.0
    ]
    p_oos_rs = np.asarray([r for _, r in p_oos_filled], dtype=np.float64)
    q90_full = float(np.quantile(p_oos_rs, 0.90)) if len(p_oos_rs) else 0.0
    top_items = [(k, r) for k, r in p_oos_filled if r >= q90_full and r > 0.0]
    top_parent_sum = float(sum(r for _, r in top_items))
    top_ml2_rs = []
    for k, _ in top_items:
        md = m_dec.get(k)
        if md is not None and md["status"] != "BLOCKED" and md.get("committed", 0.0) > 0.0:
            top_ml2_rs.append(float(md["net_pnl"]) / float(md["committed"]))
        else:
            top_ml2_rs.append(0.0)
    top_ml2_arr = np.asarray(top_ml2_rs, dtype=np.float64)
    tail_pnl_ret = float(top_ml2_arr.sum() / top_parent_sum) if top_parent_sum > 0 else 0.0
    tail_flipped = float(np.mean(top_ml2_arr <= 0.0)) if len(top_ml2_arr) else 1.0
    g7_tail = bool(tail_pnl_ret >= 0.90 - 1e-12 and tail_flipped <= 0.10 + 1e-12)

    # Gate 8: Paired LBWO > 0 (both standalone ML-2 LBWO > 0 and paired excess LBWO > 0)
    paired_lbwo = _paired_weekly_lbwo(parent_adv_curves, ml2_adv_curves)
    g8_paired_lbwo = bool(ml2_adv_stats["lbwo"] > 0.0 and paired_lbwo["paired_lbwo_rel"] > 0.0)

    # Gate 9: BASE agrees in positive sign
    base_ret_delta = float(ml2_base_stats["net_return"] - parent_base_stats["net_return"])
    base_rdd_delta = (
        float(ml2_base_stats["return_over_dd"] - parent_base_stats["return_over_dd"])
        if ml2_base_stats["return_over_dd"] is not None
        and parent_base_stats["return_over_dd"] is not None
        else None
    )
    g9_base_sign = bool(
        base_ret_delta > 0.0 and (base_rdd_delta is not None and base_rdd_delta > 0.0)
    )

    # Re-admission accounting
    p_filled_keys = {k for k, d in p_dec.items() if d["status"] != "BLOCKED"}
    m_filled_keys = {k for k, d in m_dec.items() if d["status"] != "BLOCKED"}
    newly_admitted = sorted(m_filled_keys - p_filled_keys)
    displaced = sorted(p_filled_keys - m_filled_keys)

    gates = {
        "g1_causality": g1_causality,
        "g2_lifecycle_parity_zero_flips": g2_parity,
        "g3_matched_risk": g3_matched_risk,
        "g4_adv_net_r_lift_gt_1se_14d_and_28d": g4_net_r_lift_1se,
        "g5_adv_rdd_lift_ge_10pct_no_dd_increase": g5_rdd_and_dd,
        "g6_oos_ge_3_of_4_and_ex_best_delta_pos": g6_oos_stability,
        "g7_top10_tail_ge_90pct_and_le_10pct_flip": g7_tail,
        "g8_paired_lbwo_positive": g8_paired_lbwo,
        "g9_base_agrees_positive": g9_base_sign,
    }
    passed_count = sum(1 for v in gates.values() if v)
    verdict = "KEEP_ML2" if all(gates.values()) else "KILL_ML2"

    return {
        "model": model_name,
        "parent": parent_name,
        "gates_passed": passed_count,
        "gates_total": len(gates),
        "gates": gates,
        "verdict": verdict,
        "metrics": {
            "parent_adv_net_return": parent_adv_stats["net_return"],
            "ml2_adv_net_return": ml2_adv_stats["net_return"],
            "adv_net_return_delta": ml2_adv_stats["net_return"] - parent_adv_stats["net_return"],
            "parent_adv_max_dd": parent_adv_stats["max_dd"],
            "ml2_adv_max_dd": ml2_adv_stats["max_dd"],
            "adv_max_dd_delta": ml2_adv_stats["max_dd"] - parent_adv_stats["max_dd"],
            "parent_adv_rdd": p_rdd,
            "ml2_adv_rdd": m_rdd,
            "adv_rdd_lift": rdd_lift,
            "parent_adv_lbwo": parent_adv_stats["lbwo"],
            "ml2_adv_lbwo": ml2_adv_stats["lbwo"],
            "paired_lbwo": paired_lbwo,
            "parent_base_net_return": parent_base_stats["net_return"],
            "ml2_base_net_return": ml2_base_stats["net_return"],
            "base_net_return_delta": base_ret_delta,
            "base_rdd_delta": base_rdd_delta,
            "oos_per_opp_r_delta_mean": float(d_opp.mean()) if len(d_opp) else 0.0,
            "oos_per_opp_block_14d": b14,
            "oos_per_opp_block_28d": b28,
            "oos_period_parent": p_oos_per,
            "oos_period_ml2": m_oos_per,
            "oos_period_deltas": oos_period_deltas,
            "oos_positive_periods": pos_periods,
            "best_delta_period": best_delta_period,
            "ex_best_delta_sum": ex_best_delta_sum,
            "top10_tail_full_replay": {
                "q90_r": q90_full,
                "n": len(top_items),
                "parent_sum_r": top_parent_sum,
                "ml2_sum_r": float(top_ml2_arr.sum()),
                "pnl_retention": tail_pnl_ret,
                "flipped_non_profitable_rate": tail_flipped,
            },
            "top10_tail_fixed_attribution": fixed_attr_adv["top10_tail_oos"],
            "readmission": {
                "parent_trades": len(p_filled_keys),
                "ml2_trades": len(m_filled_keys),
                "newly_admitted_count": len(newly_admitted),
                "displaced_count": len(displaced),
                "ml2_early_exits": ml2_adv_meta["ml2_exits_triggered"],
                "ml2_early_exits_by_h": ml2_adv_meta["ml2_exits_by_h"],
                "missing_input_fallbacks": ml2_adv_meta["missing_input_fallbacks"],
            },
            "parity_checks": len(parity_receipts),
            "parity_decision_flips": flips,
        },
    }


def run_v21_a_ml_hold_study(
    tapes: dict[str, Tape5m],
    flows: dict[str, Flow5m],
    baseline_signals: dict[str, list[L3Signal]],
    *,
    evidence_dir: Path = WAVE1_EVIDENCE_DIR,
) -> tuple[dict[str, Any], pd.DataFrame, dict[str, FoldModelSchedule]]:
    """Run complete V21-A-ML-HOLD study: expanding CV, fixed 889 attribution, full re-admission & 9 gates."""
    origins_df, _, cp_df = load_wave1_ml2_inputs(evidence_dir)
    schedules, oof_df, cv_summary = fit_ml2_expanding_cv(cp_df)

    # Reference PORT_AGG_75 paired baseline matching Wave 1 origins.parquet bit-for-bit
    agg_runs, _ = paired_v21(tapes, baseline_signals, VARIANT_BY_NAME["PORT_AGG_75"])
    fixed_attribution = evaluate_ml2_fixed_entry_attribution(
        cp_df, origins_df, agg_runs, schedules, tapes, flows
    )

    # Full signal-calendar re-admission replay on BOTH PORT_AGG_75+BATCH and PORT_MOD_175+BATCH
    parent_runs: dict[str, dict[str, PortfolioResult]] = {}
    parent_stats: dict[str, dict[str, Any]] = {}
    parent_curves: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for pname in ML2_PARENT_VARIANTS:
        var = VARIANT_BY_NAME[pname]
        spec = TIERS[var.tier]
        parent_runs[pname] = {}
        parent_stats[pname] = {}
        parent_curves[pname] = {}
        for cost, adv_flag in ((BASE, False), (ADV, True)):
            run = simulate_v21(
                tapes, baseline_signals, spec, adverse=adv_flag, batch_weight=var.batch_weight
            )
            st, cv = score_v21(run, tapes, spec)
            parent_runs[pname][cost] = run
            parent_stats[pname][cost] = st
            parent_curves[pname][cost] = cv

    full_replay_results: dict[str, dict[str, Any]] = {}
    model_verdicts: dict[str, str] = {}
    all_parity_receipts: list[dict[str, Any]] = []

    for mname in ML2_MODEL_NAMES:
        sched = schedules[mname]
        full_replay_results[mname] = {}
        parent_pass_flags: list[bool] = []
        for pname in ML2_PARENT_VARIANTS:
            var = VARIANT_BY_NAME[pname]
            spec = TIERS[var.tier]
            ml2_adv_run, ml2_adv_meta = simulate_v21_ml2(
                tapes,
                flows,
                baseline_signals,
                spec,
                sched,
                adverse=True,
                batch_weight=var.batch_weight,
            )
            ml2_adv_st, ml2_adv_cv = score_v21(ml2_adv_run, tapes, spec)

            ml2_base_run, ml2_base_meta = simulate_v21_ml2(
                tapes,
                flows,
                baseline_signals,
                spec,
                sched,
                adverse=False,
                batch_weight=var.batch_weight,
            )
            ml2_base_st, _ = score_v21(ml2_base_run, tapes, spec)

            parity = verify_ml2_native_parity(
                tapes,
                flows,
                ml2_adv_run,
                parent_runs[pname][ADV],
                sched,
                label=f"{mname}:{pname}:ADV",
            )
            all_parity_receipts.extend(parity)

            gate_eval = evaluate_ml2_hard_gates(
                model_name=mname,
                parent_name=pname,
                parent_adv_stats=parent_stats[pname][ADV],
                parent_adv_curves=parent_curves[pname][ADV],
                parent_adv_run=parent_runs[pname][ADV],
                parent_base_stats=parent_stats[pname][BASE],
                ml2_adv_stats=ml2_adv_st,
                ml2_adv_curves=ml2_adv_cv,
                ml2_adv_run=ml2_adv_run,
                ml2_adv_meta=ml2_adv_meta,
                ml2_base_stats=ml2_base_st,
                parity_receipts=parity,
                cv_summary=cv_summary,
                fixed_attr_adv=fixed_attribution[mname][ADV],
            )
            gate_eval["base_meta"] = ml2_base_meta
            full_replay_results[mname][pname] = gate_eval
            parent_pass_flags.append(gate_eval["verdict"] == "KEEP_ML2")

        model_verdicts[mname] = "KEEP_ML2" if all(parent_pass_flags) else "KILL_ML2"

    report = {
        "m_v21_increment": {
            "V21_ML2_LOGISTIC": 1,
            "V21_ML2_TREE": 1,
            "total": 2,
        },
        "cv": cv_summary,
        "fixed_889_entry_attribution": fixed_attribution,
        "full_signal_calendar_replay": full_replay_results,
        "verdicts": model_verdicts,
        "passing_models": [m for m, v in model_verdicts.items() if v == "KEEP_ML2"],
        "parity": {
            "checks": len(all_parity_receipts),
            "decision_flips": sum(r["decision_flips"] for r in all_parity_receipts),
            "samples": all_parity_receipts[:24],
        },
    }
    return report, oof_df, schedules


__all__ = [
    "ML2_CHECKPOINT_HOURS",
    "ML2_FEATURE_NAMES",
    "ML2_FOLDS",
    "ML2_LOGISTIC_LAMBDA",
    "ML2_MIN_TRAIN_ORIGINS",
    "ML2_MODEL_NAMES",
    "ML2_PARENT_VARIANTS",
    "ML2_TREE_LEAF_SHRINKAGE",
    "ML2_TREE_MAX_DEPTH",
    "ML2_TREE_MAX_LEAF_NODES",
    "ML2_TREE_MIN_DISTINCT_ORIGINS",
    "ML2_TREE_SEED",
    "WAVE1_EVIDENCE_DIR",
    "DeltaVModel",
    "FoldModelEntry",
    "FoldModelSchedule",
    "ML2EpisodeOutcome",
    "ShrunkOriginRegressionTreeFit",
    "SoftLabelL2LogisticFit",
    "TreeNode",
    "compute_origin_weights",
    "evaluate_ml2_fixed_entry_attribution",
    "evaluate_ml2_hard_gates",
    "fit_ml2_expanding_cv",
    "fit_shrunk_origin_regression_tree",
    "fit_soft_label_l2_logistic",
    "load_wave1_ml2_inputs",
    "run_episode_ml2_lifecycle",
    "run_v21_a_ml_hold_study",
    "simulate_v21_ml2",
    "split_ml2_fold",
    "verify_ml2_native_parity",
]
