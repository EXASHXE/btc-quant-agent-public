"""Direction-aware Ridge, forward calibration and incremental utility. No ledger charges."""

import numpy as np

from .s2_h6_data import HOUR
from .s2_h6_paths import ACTIONS

GRID = (0.03, 0.3, 3.0, 30.0, 300.0)
DAY = 24 * HOUR
# Per-side columns are Y and Z, in this order.
IDS12 = np.array([2, 6])
IDS24 = np.array([3, 7])


def ridge_grid(train, targets, test, penalties=GRID, actions=ACTIONS[1:]):
    """Targets exclude FLAT. Rotate action axis only, preserving the output axis."""
    train = np.where(np.isnan(train).all(axis=0), 0.0, train)
    mean, scale = np.nanmean(train, axis=0), np.nanstd(train, axis=0)

    def design(x):
        z = np.nan_to_num((x - mean) / np.where(scale > 1e-12, scale, 1)).clip(-6, 6)
        return np.column_stack((np.ones(len(x)), z))

    x, q = design(train), design(test)
    side, hours = np.array(actions).T
    z = np.log(hours)
    if z.std() > 1e-12:
        z = (z - z.mean()) / z.std()
        a = np.column_stack((np.ones(len(z)), side, z, side * z))
    else:
        a = np.column_stack((np.ones(len(z)), side))
    eig, v = np.linalg.eigh((a @ a.T) / len(z) + 0.12 * np.eye(len(z)))
    gram = x.T @ x
    penalty = np.eye(len(gram))
    penalty[0, 0] = 0
    # Subtract an observed level first so constant columns have exactly zero residual.
    offset = targets[0] + (targets - targets[0]).mean(0)
    rotated = np.einsum("naf,ak->nkf", targets - offset, v)
    fit = np.empty((len(q), len(z), targets.shape[2]))
    for lam in penalties:
        for k, value in enumerate(eig):
            matrix = gram + penalty * (len(x) * lam / value)
            fit[:, k] = q @ np.linalg.solve(matrix, x.T @ rotated[:, k])
        yield offset + np.einsum("nkf,ak->naf", fit, v)


def trees(train, targets, test):
    from sklearn.ensemble import HistGradientBoostingRegressor

    out = np.empty((len(test), *targets.shape[1:]))
    for j, k in np.ndindex(targets.shape[1:]):
        model = HistGradientBoostingRegressor(
            max_depth=2,
            max_iter=64,
            learning_rate=0.05,
            min_samples_leaf=64,
            early_stopping=False,
            random_state=0,
        )
        out[:, j, k] = model.fit(train, targets[:, j, k]).predict(test)
    return out


def linear(x, y):
    mx, my = x.mean(0), y.mean(0)
    var = ((x - mx) ** 2).mean(0)
    cov = ((x - mx) * (y - my)).mean(0)
    slope = np.divide(
        cov, var, out=np.zeros_like(cov), where=(np.ptp(x, axis=0) > 0) & (var > 0)
    ).clip(0, 1)
    return my - slope * mx, slope


def calibrate(t, pred, actual, test):
    """Jackknife the three means Y, Z, Y+Z with common contiguous deletions."""
    groups = t // (7 * DAY)
    blocks = np.unique(groups)
    if len(blocks) < 2 or not np.isfinite([pred, actual]).all():
        raise ValueError("Insufficient calibration support")
    intercept, slope = linear(pred, actual)
    total = np.zeros((*test.shape[:2], 3))
    squares = np.zeros_like(total)
    for i, week in enumerate(blocks, 1):
        keep = groups != week
        b, m = linear(pred[keep], actual[keep])
        sample = b + m * test
        joint = np.dstack((sample, sample.sum(2)))
        delta = joint - total
        total += delta / i
        squares += delta * (joint - total)
    se = np.sqrt(squares * ((len(blocks) - 1) / len(blocks)))
    return (
        intercept + slope * test,
        se,
        {"intercept": intercept.tolist(), "slope": slope.tolist(), "weeks": len(blocks)},
    )


def decide(mu, feasible, se=None, horizon=None):
    """Raw and calibration-only diagnostics maximize levels without the extension test."""
    y, z = mu.transpose(2, 0, 1)
    a, b = y, y + z
    if se is not None:
        a = a - se[:, :, 0]
        b = np.where(z > se[:, :, 1], b - se[:, :, 2], -np.inf)
    a = np.where(feasible[:, IDS12] & (horizon != 24), a, -np.inf)
    b = np.where(feasible[:, IDS24] & (horizon != 12), b, -np.inf)
    scores = np.column_stack((a, b))
    best = scores.argmax(1)
    win = scores.max(1)
    tie = np.where(best < 2, a[:, 0] == a[:, 1], b[:, 0] == b[:, 1])
    ok = np.isfinite(mu).all((1, 2)) & (win > 0) & ~tie
    if se is not None:
        ok &= np.isfinite(se).all((1, 2))
    return np.where(ok, np.r_[IDS12, IDS24][best], 0)
