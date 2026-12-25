"""Training-prefix-only ridge and UTC folds shared by the R2.1 policies."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from itertools import pairwise

import numpy as np
from numpy.typing import ArrayLike, NDArray

from .._common import ResearchError, domain_digest, timestamp
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS

SCORE_START_MS = 1_672_531_200_000


class FitStatus(StrEnum):
    OK = "OK"
    UNSUPPORTED_INSUFFICIENT_SPANS = "UNSUPPORTED_INSUFFICIENT_SPANS"
    FIT_FAILED = "FIT_FAILED"


@dataclass(frozen=True, slots=True)
class FittedRidgeModel:
    """Coefficients are in standardized, retained-column order. Moments include constants."""

    feature_names: tuple[str, ...]
    means: tuple[float, ...]
    variances: tuple[float, ...]
    kept_columns: tuple[int, ...]
    intercept: float
    coefficients: tuple[float, ...]
    alpha: float
    effective_rows: float
    eff_dof: float

    @property
    def model_hash(self) -> str:
        return domain_digest(
            "R21_WEIGHTED_RIDGE_V1",
            (
                self.feature_names,
                self.kept_columns,
                tuple(
                    float.hex(v)
                    for v in (
                        *self.means,
                        *self.variances,
                        self.intercept,
                        *self.coefficients,
                        self.alpha,
                        self.effective_rows,
                        self.eff_dof,
                    )
                ),
            ),
        )

    def predict(self, X_new: ArrayLike, feature_names: Sequence[str]) -> NDArray[np.float64]:
        if tuple(feature_names) != self.feature_names:
            raise ResearchError("Prediction schema differs from training")
        x = _matrix(X_new, self.feature_names)
        keep = list(self.kept_columns)
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            z = (x[:, keep] - np.array(self.means)[keep]) / np.sqrt(np.array(self.variances)[keep])
            result = self.intercept + z @ self.coefficients
        if not np.isfinite(result).all():
            raise ResearchError("Non-finite prediction")
        return result


@dataclass(frozen=True, slots=True)
class FoldFitRecord:
    fit_ms: int
    end_ms: int
    training_cutoff_ms: int
    n_raw: int
    n_mature: int
    effective_rows: float
    disjoint_episodes: int
    kept_features: tuple[str, ...]
    dropped_constants: tuple[str, ...]
    eff_dof: float
    status: FitStatus
    model_hash: str | None


def _matrix(values, names):
    x = np.asarray(values, dtype=np.float64)
    if (
        x.ndim != 2
        or x.shape[1] != len(names)
        or not names
        or any(not isinstance(name, str) or not name for name in names)
        or len(set(names)) != len(names)
        or not np.isfinite(x).all()
    ):
        raise ResearchError("Invalid feature matrix or schema")
    return x


def fit_weighted_ridge_model(
    X: ArrayLike, y: ArrayLike, feature_names: Sequence[str], weights: ArrayLike | None = None
) -> FittedRidgeModel:
    """Fit one already mature prefix. An all-constant design estimates just the intercept."""
    names = tuple(feature_names)
    x, target = _matrix(X, names), np.asarray(y, dtype=np.float64)
    n = len(x)
    w = np.ones(n) if weights is None else np.asarray(weights, dtype=np.float64)
    if (
        not n
        or target.shape != (n,)
        or not np.isfinite(target).all()
        or w.shape != (n,)
        or not np.isfinite(w).all()
        or (w < 0).any()
    ):
        raise ResearchError("Invalid training rows or weights")
    with np.errstate(over="ignore"):
        total = w.sum()
    if total <= 0 or not np.isfinite(total):
        raise ResearchError("Expected positive finite weight sum")
    with np.errstate(over="raise", invalid="raise", divide="raise"):
        w = w / total * n
        W = w.sum()
        active = w > 0
        x, target, w = x[active], target[active], w[active]
        # Detect identical values exactly, before floating summation can introduce noise.
        varying = np.any(x != x[0], axis=0)
        mu = np.where(varying, w @ x / W, x[0])
        variance = w @ ((x - mu) ** 2) / W
        if (variance[varying] <= 0).any():
            raise ResearchError("Degenerate varying column")
        z = (x[:, varying] - mu[varying]) / np.sqrt(variance[varying])
        intercept = (w @ target) / W
        gram = z.T @ (w[:, None] * z)
        system = gram + W * np.eye(gram.shape[0])
        beta = np.linalg.solve(system, z.T @ (w * (target - intercept)))
        dof = 1.0 + np.trace(np.linalg.solve(system, gram))
        if not np.isfinite([*mu, *variance, intercept, *beta, dof]).all():
            raise ResearchError("Non-finite ridge solution")
        return FittedRidgeModel(
            names,
            tuple(map(float, mu)),
            tuple(map(float, variance)),
            tuple(map(int, np.flatnonzero(varying))),
            float(intercept),
            tuple(map(float, beta)),
            float(W),
            float(W**2 / (w @ w)),
            float(dof),
        )


def _times(values):
    a = np.asarray(values)
    if a.ndim != 1 or (
        a.size and (a.dtype.kind not in "iu" or (a < 0).any() or (a >= 2**63).any())
    ):
        raise ResearchError("Expected epoch milliseconds")
    return a.astype(np.int64)


def inverse_concurrency_weights(start_ms: ArrayLike, end_ms: ArrayLike) -> NDArray[np.float64]:
    """Integrate 1/concurrency on half-open spans. No pilot clipping or minimum duration."""
    starts, ends = _times(start_ms), _times(end_ms)
    if starts.shape != ends.shape or (ends <= starts).any():
        raise ResearchError("Invalid overlap spans")
    if not starts.size:
        return np.empty(0)
    points, indices = np.unique(np.concatenate((starts, ends)), return_inverse=True)
    left, right = np.split(indices, 2)
    changes = np.bincount(left, minlength=len(points)) - np.bincount(right, minlength=len(points))
    counts = np.cumsum(changes[:-1])
    mass = np.divide(np.diff(points), counts, where=counts > 0, out=np.zeros(len(counts)))
    prefix = np.r_[0.0, np.cumsum(mass)]
    weights = (prefix[right] - prefix[left]) / (ends - starts)
    return weights / weights.mean()


def quarterly_refit_schedule() -> tuple[tuple[int, int], ...]:
    """Half-open UTC validation windows. The training left edge never rolls."""
    starts = [
        int(datetime(y, m, 1, tzinfo=UTC).timestamp()) * 1000
        for y in range(2023, 2027)
        for m in (1, 4, 7, 10)
    ]
    edges = [s for s in starts if s < HOLDOUT_CUTOFF_MS] + [HOLDOUT_CUTOFF_MS]
    return tuple(pairwise(edges))


def mature_training_mask(
    horizon_ms: ArrayLike, available_ms: ArrayLike, fit_ms: int
) -> NDArray[np.bool_]:
    """Pass absolute full horizon ends, never early realization times."""
    horizon, available = _times(horizon_ms), _times(available_ms)
    if horizon.shape != available.shape or timestamp(fit_ms) > HOLDOUT_CUTOFF_MS:
        raise ResearchError("Invalid maturity inputs")
    return (horizon < fit_ms) & (available < fit_ms)


def fit_fold(
    X: ArrayLike,
    y: ArrayLike,
    feature_names: Sequence[str],
    *,
    start_ms: ArrayLike,
    horizon_ms: ArrayLike,
    available_ms: ArrayLike,
    fit_ms: int,
    end_ms: int,
    weight_overlaps: bool = False,
) -> tuple[FoldFitRecord, FittedRidgeModel | None]:
    """Select mature rows before weighting or numeric validation. Spans are [start,horizon)."""
    starts, ends = _times(start_ms), _times(horizon_ms)
    mask = mature_training_mask(ends, available_ms, fit_ms)
    if (
        starts.shape != mask.shape
        or (starts >= ends).any()
        or not fit_ms < timestamp(end_ms) <= HOLDOUT_CUTOFF_MS
        or len(X) != len(mask)
        or len(y) != len(mask)
    ):
        raise ResearchError("Invalid fold geometry")
    n = int(mask.sum())
    # Earliest-finish interval scheduling counts the maximum disjoint support.
    count, last = 0, -1
    for end, start in sorted(zip(ends[mask], starts[mask])):
        if start >= last:
            count += 1
            last = end
    names = tuple(feature_names)
    model = None
    kept = dropped = ()
    dof = effective = 0.0
    status = FitStatus.UNSUPPORTED_INSUFFICIENT_SPANS
    if n:
        weights = inverse_concurrency_weights(starts[mask], ends[mask]) if weight_overlaps else None
        try:
            fitted = fit_weighted_ridge_model(
                np.asarray(X)[mask], np.asarray(y)[mask], names, weights
            )
            kept = tuple(names[i] for i in fitted.kept_columns)
            dropped = tuple(name for name in names if name not in kept)
            effective = fitted.effective_rows
            if count >= len(kept) + 1:
                model, dof, status = fitted, fitted.eff_dof, FitStatus.OK
        except (TypeError, ValueError, ArithmeticError, np.linalg.LinAlgError):
            status = FitStatus.FIT_FAILED
    record = FoldFitRecord(
        fit_ms,
        end_ms,
        fit_ms,
        int((starts < fit_ms).sum()),
        n,
        effective,
        count,
        kept,
        dropped,
        dof,
        status,
        model.model_hash if model else None,
    )
    return record, model
