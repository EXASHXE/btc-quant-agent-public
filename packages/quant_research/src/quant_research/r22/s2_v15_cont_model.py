"""Expanding Q4 fits, origin-purged quarterly validation and Q3 calibration."""

from datetime import UTC, datetime
from itertools import pairwise

import numpy as np

from .s2_v15_cont_contracts import BO, COND, COSTS, PURGE, SIDES, eligible, tracks
from .s2_v15_cont_labels import FEATURES
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_DAY,
    OOS_FOLD_STARTS_MS,
    OOS_FOLD_YEARS,
    X0_12H,
)
from .s2_v15_exec_kernel import L3Signal, run_l3_account
from .s2_v15_policy_model import GRID, linear

QUARTERS = tuple(
    int(datetime(y, m, 1, tzinfo=UTC).timestamp() * 1000)
    for y in range(2022, 2026)
    for m in (1, 4, 7, 10)
)[2:] + (OOS_FOLD_STARTS_MS[-1],)


def split(origin, boundary, end, *, inner=False):
    """Split by entry, never checkpoint time. Inner validation must itself mature."""
    if not boundary < end <= DEV_CUTOFF_MS:
        raise ValueError("Invalid forward split")
    train = origin + PURGE <= boundary
    test = (origin >= boundary) & (origin < end) & (origin + PURGE < DEV_CUTOFF_MS)
    if inner:
        test &= origin + PURGE <= end
    overlap = np.intersect1d(origin[train], origin[test]).size
    violations = int(
        np.sum(origin[train] + PURGE > boundary) + np.sum(origin[test] + PURGE >= DEV_CUTOFF_MS)
    )
    if overlap or violations or not train.any() or not test.any():
        raise ValueError("Empty or contaminated origin split")
    return (
        train,
        test,
        {
            "boundary_ms": boundary,
            "end_ms": end,
            "train_n": int(train.sum()),
            "test_n": int(test.sum()),
            "train_last_ms": int(origin[train].max()),
            "test_first_ms": int(origin[test].min()),
            "test_last_ms": int(origin[test].max()),
            "overlap": int(overlap),
            "violations": violations,
            "purge_ms": PURGE,
        },
    )


def charges(tape, grid, momentum, path):
    """One chronological peer. Each prefix includes only fully resolved mature tickets."""
    rows = np.flatnonzero((grid.time + PURGE <= QUARTERS[-1]) & (momentum != 0))
    signals = [
        L3Signal(
            int(grid.time[r]), int(grid.bar_idx[r]), int(momentum[r]), X0_12H, grid.atr_4h_dec[r]
        )
        for r in rows
    ]
    peer = run_l3_account(
        tape,
        signals,
        path,
        policy_name="12H momentum training",
        start_ms=int(grid.time[0]),
        end_exclusive_ms=QUARTERS[-1],
    )
    result = {}
    for start in QUARTERS:
        n = int((grid.time + PURGE <= start).sum())
        trades = [e for e in peer.trades if e.filled and e.decision_ms + PURGE <= start]
        if any(e.unresolved_tail or e.resolution_ms >= start for e in trades):
            raise ValueError("Immature peer trade")
        total = float(sum(e.net_r for e in trades))
        result[start] = {
            "scheduled_clocks": n,
            "filled": len(trades),
            "total_net_R": total,
            "rho": max(0.0, total / n),
            "rho_is_zero": total <= 0,
        }
    return result


def ridge(train, y, test, penalties=GRID):
    """Mean squared loss + lambda * ||w||^2. Center after clipping to free the intercept."""
    train = np.where(np.isnan(train).all(axis=0), 0.0, train)
    mean, std = np.nanmean(train, axis=0), np.nanstd(train, axis=0)

    def scale(x):
        return np.nan_to_num((x - mean) / np.where(std > 1e-12, std, 1.0)).clip(-6, 6)

    x = scale(train)
    center = x.mean(0)
    x -= center
    q = scale(test) - center
    offset = y[0] + (y - y[0]).mean()
    gram, rhs = x.T @ x, x.T @ (y - offset)
    coef = np.stack(
        [np.linalg.solve(gram + lam * len(x) * np.eye(len(gram)), rhs) for lam in penalties]
    )
    return offset + coef @ q.T, coef


def calibration(t, pred, actual, test):
    """Scalar equivalent of Q3. Jackknife the calibrated value, including covariance."""
    groups = t // (7 * MS_DAY)
    blocks = np.unique(groups)
    if len(blocks) < 2 or not np.isfinite([pred, actual]).all():
        raise ValueError("Insufficient forward support")
    b, m = linear(pred, actual)
    fits = np.array([linear(pred[groups != w], actual[groups != w]) for w in blocks])
    deviations = fits - fits.mean(0)
    cov = deviations.T @ deviations * ((len(blocks) - 1) / len(blocks))
    se = np.sqrt(np.maximum(0.0, cov[0, 0] + test * (2 * cov[0, 1] + test * cov[1, 1])))
    return b + m * test, se, {"slope": float(m), "intercept": float(b), "weeks": len(blocks)}


def population(asset, track, breakout):
    if track not in tracks(asset):
        raise ValueError(f"Forbidden training population for {asset}")
    return breakout[:, None] == SIDES if track == COND else np.ones((len(breakout), 2), bool)


def fit_track(asset, track, grid, streams, shadow, rho):
    """Fit only on eligible forks. Score all live checkpoints without inspecting H."""
    pop = population(asset, track, streams[BO])
    live = np.isfinite(shadow["features"][..., 0])
    r, j, a = np.nonzero(live)
    t = grid.time[r]
    x = shadow["features"][r, j, a]
    outputs, audits = {}, {}
    for c, cost in enumerate(COSTS):
        d, slots = shadow["delta"][c, r, j, a].T
        keep = pop[r, j] & np.isfinite(d)
        inner_log, preds, ys, times = [], [], [], []
        for start, end in pairwise(QUARTERS):
            tr, va, audit = split(t[keep], start, end, inner=True)
            train, val = np.flatnonzero(keep)[tr], np.flatnonzero(keep)[va]
            y = d - rho[start]["rho"] * slots
            preds.append(ridge(x[train], y[train], x[val])[0])
            ys.append(y[val])
            times.append(t[val])
            inner_log.append(audit)
        out = {k: np.full(live.shape, np.nan) for k in ("raw", "cal", "se", "actual", "constant")}
        outer_log = {}
        for year, start, end in zip(
            OOS_FOLD_YEARS,
            OOS_FOLD_STARTS_MS,
            (*OOS_FOLD_STARTS_MS[1:], DEV_CUTOFF_MS),
            strict=True,
        ):
            tr, test, audit = split(t, start, end)
            train = tr & keep
            test &= eligible(t)
            n = QUARTERS.index(start)
            forward = np.concatenate(preds[:n], axis=1)
            actual = np.concatenate(ys[:n])
            origins = np.concatenate(times[:n])
            if origins.max() + PURGE > start or np.intersect1d(origins, t[test]).size:
                raise ValueError("Inner labels overlap outer test")
            mse = ((forward - actual) ** 2).mean(1)
            best = int(mse.argmin())
            y = d - rho[start]["rho"] * slots
            raw, weights = ridge(x[train], y[train], x[test], (GRID[best],))
            cal, se, info = calibration(origins, forward[best], actual, raw[0])
            idx = (r[test], j[test], a[test])
            for key, value in zip(out, (raw[0], cal, se, y[test], y[train].mean()), strict=True):
                out[key][idx] = value
            outer_log[year] = {
                **audit,
                "train_n": int(train.sum()),
                "train_last_ms": int(t[train].max()),
                "test_n": int(test.sum()),
                "rho": rho[start],
                "inner_count": n,
                "lambda": GRID[best],
                "mse_grid": dict(zip(map(str, GRID), mse.tolist(), strict=True)),
                "calibration": info,
                "weights": dict(zip(FEATURES, weights[0].tolist(), strict=True)),
                "missing": dict(zip(FEATURES, np.isnan(x[train]).sum(0).tolist(), strict=True)),
            }
        outputs[cost] = out
        audits[cost] = {"inner": inner_log, "outer": outer_log}
    return outputs, audits
