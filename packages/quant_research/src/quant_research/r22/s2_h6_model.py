"""Expanding, purged multi-output conditional ridge and strictly training-only peers."""

from __future__ import annotations

import numpy as np

from .s2_h6_data import HORIZONS, january
from .s2_h6_features import BASE
from .s2_h6_paths import ACTIONS, FIELDS, MENU, PURGE, plan

PENALTIES = (0.03, 0.3, 3.0)
YEARS = (2023, 2024, 2025, 2026)
FIVE = [i for i, (_, h) in enumerate(ACTIONS) if h in (4, 12)]


def ridge(train, targets, test, penalty, actions=ACTIONS):
    """Separable design X tensor [1, side, duration, side*duration, residuals].

    Diagonalize the small action Gram matrix to solve the joint ridge without
    materializing eight copies of each state. Residuals shrink toward shared slopes.
    """
    mean = np.nanmean(train, axis=0)
    scale = np.nanstd(train, axis=0)

    def transform(x):
        z = np.nan_to_num((x - mean) / np.where(scale > 1e-12, scale, 1)).clip(-6, 6)
        return np.column_stack((np.ones(len(x)), z))

    x, q = transform(train), transform(test)
    side, hours = np.array(actions[1:]).T
    z = np.log(hours)
    z = (z - z.mean()) / z.std()
    a = np.column_stack((np.ones(len(z)), side, z, side * z))
    eig, v = np.linalg.eigh((a @ a.T) / len(z) + 0.12 * np.eye(len(z)))
    gram = x.T @ x
    rotated = np.einsum("naf,ak->nkf", targets[:, 1:], v)
    fit = np.empty((len(q), len(z), targets.shape[2]))
    for k, value in enumerate(eig):
        matrix = gram + np.eye(len(gram)) * (len(x) * penalty / value)
        fit[:, k] = q @ np.linalg.solve(matrix, x.T @ rotated[:, k])
    out = np.zeros((len(test), *targets.shape[1:]))
    out[:, 1:] = np.einsum("nkf,ak->naf", fit, v)
    if targets.shape[2] == 1:
        return out
    out[:, :, 1:] = out[:, :, 1:].clip(min=0)
    probs = out[:, :, 2:4]
    probs /= np.maximum(1, probs.sum(axis=2, keepdims=True))
    out[:, :, 5] = np.minimum(out[:, :, 5], np.array([h + 2.1 if h else 0 for _, h in actions]))
    return out


def choose(scores, allowed, feasible):
    ids = [0, *allowed]
    values = np.where(feasible, scores, -np.inf)[:, ids]
    return np.asarray(ids)[values.argmax(axis=1)]


def selected(values, actions):
    return values[np.arange(len(actions)), actions]


def fit_fold(x, y, t, valid, feasible, year):
    boundary = january(year)
    train = valid & (t + PURGE < boundary)
    test = (t >= boundary) & (t < january(year + 1))
    split = t[train][int(0.75 * train.sum())]
    inner = train & (t + PURGE < split)
    val = train & (t >= split)
    ids5 = [0, *FIVE]
    actions5 = [ACTIONS[i] for i in ids5]
    y5 = y[:, ids5, :1]
    errors5 = []
    errors = []
    scores = []
    for lam in PENALTIES:
        pred = ridge(x[inner], y[inner, :, :1], x[val], lam)[:, :, 0]
        small = ridge(x[inner], y5[inner], x[val], lam, actions5)
        errors5.append(float(np.mean((small[:, 1:] - y5[val, 1:]) ** 2)))
        scores.append(pred)
        errors.append(float(np.mean((pred[:, 1:] - y[val, 1:, 0]) ** 2)))
    lambda5 = PENALTIES[int(np.argmin(errors5))]
    pred5 = ridge(x[train], y5[train], x[test], lambda5, actions5)[:, :, 0]
    best = int(np.argmin(errors))
    fixed = {h: [i for i, (_, k) in enumerate(ACTIONS) if k == h] for h in HORIZONS}
    lifts = {
        h: float(selected(y[val, :, 0], choose(scores[best], ids, feasible[val])).mean())
        for h, ids in fixed.items()
    }
    horizon = max(lifts, key=lifts.get)
    constant = int(y[train, 1:, 0].mean(axis=0).argmax() + 1)
    pred = ridge(x[train], y[train], x[test], PENALTIES[best])
    all_ids = range(1, len(ACTIONS))

    def menu(ids):
        return choose(pred[:, :, 0], ids, feasible[test])

    ml = menu(all_ids)
    n = len(ml)
    policies = {
        "CASH": np.zeros(n, int),
        "CONSTANT": np.full(n, constant),
        "MOMENTUM": np.where(x[test, 3] > 0, ACTIONS.index((1, 12)), ACTIONS.index((-1, 12))),
        "FIXED": menu(fixed[horizon]),
        "ML5": np.asarray(ids5)[choose(pred5, range(1, len(ids5)), feasible[test][:, ids5])],
        "ML9_SHORT_MENU": menu(FIVE),
        "ML9": ml,
        "ACTIVITY_MATCHED": np.roll(ml, 7 * 24 // 4),
    }
    info = {
        "train_n": int(train.sum()),
        "inner_n": int(inner.sum()),
        "validation_n": int(val.sum()),
        "inner_last_mature_ms": int(t[inner][-1] + PURGE),
        "validation_start_ms": int(split),
        "outer_last_mature_ms": int(t[train][-1] + PURGE),
        "test_start_ms": int(t[test][0]),
        "penalty5": lambda5,
        "inner_mse5": errors5,
        "penalty": PENALTIES[best],
        "inner_mse": errors,
        "fixed_validation_R": lifts,
        "fixed_h": horizon,
        "constant": MENU[constant],
    }
    return pred, policies, info


def learn(asset, tape, feat, labels, augmented):
    t = feat["time"]
    x = feat["x"] if augmented else feat["x"][:, : len(BASE)]
    y = labels["y"]
    feasible = np.ones(y.shape[:2], bool)
    for s in (1, -1):
        ok = [
            plan(asset, tape, int(i), s, sigma) is not None
            for i, sigma in zip(feat["i"], x[:, 5], strict=True)
        ]
        feasible[:, [j for j, (side, _) in enumerate(ACTIONS) if side == s]] = np.asarray(ok)[
            :, None
        ]
    folds = [fit_fold(x, y, t, labels["valid"], feasible, year) for year in YEARS]
    forecasts = np.concatenate([f[0] for f in folds])
    signals = {name: np.concatenate([f[1][name] for f in folds]) for name in folds[0][1]}
    return forecasts, signals, {str(year): f[2] for year, f in zip(YEARS, folds, strict=True)}


def predictions(pred):
    """Conditional magnitudes are defined only where the estimated event mass is material."""
    fields = dict(zip(FIELDS, pred.transpose(2, 0, 1), strict=True))
    for amount, prob in (("gain", "win"), ("loss", "lose")):
        p = fields[prob]
        fields[amount + "_if_" + prob] = np.divide(
            fields[amount], p, out=np.full_like(p, np.nan), where=p > 0.05
        )
    return fields
