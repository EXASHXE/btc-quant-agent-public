"""Purged forward policy fitting. Signed actions ±1/2/3 denote 12H, 24H, X3."""

from itertools import pairwise

import numpy as np

from .s2_v15_cont_contracts import BO, COSTS, LEADERS, PURGE, paths
from .s2_v15_cont_model import QUARTERS, calibration, charges, ridge, split
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_DAY,
    OOS_FOLD_STARTS_MS,
    OOS_FOLD_YEARS,
)
from .s2_v15_exit_eval import block_stats
from .s2_v15_exit_streams import _select_best_x0_horizon_on_mask
from .s2_v15_joint_cache import calendar
from .s2_v15_policy_data import ARMS, COMP, GROUPS, design, populations, released
from .s2_v15_policy_model import GRID, linear, ridge_grid, trees
from .s2_v15_risk_reval_contracts import check_host_memory

Q40, GV = LEADERS
M2 = "M2_CONT_REJ"
CASH, MOM, CONST = "PEER:CASH", "PEER:MOMENTUM_24H_12H", "PEER:CONSTANT"
PEERS = (CASH, MOM, CONST)
EXITS = ("X0@12H", "X0@24H", "X3")
ACTIONS = (1, -1, 2, -2, 3, -3)
OUTER = tuple(
    zip(OOS_FOLD_YEARS, OOS_FOLD_STARTS_MS, (*OOS_FOLD_STARTS_MS[1:], DEV_CUTOFF_MS), strict=True)
)
SIGNED = {
    "r1",
    "r4",
    "r12",
    "r24",
    "r48",
    "basis",
    "div4",
    "funding",
    "g_t_ema_slope_4h_atr",
    "g_t_ema_stretch_4h_atr",
    "g_t_ema_slope_1h_atr",
    "g_t_basis_15m_bps",
    "g_t_basis_delta_15m_bps",
    "g_v_perp_spot_ret_diff_15m_bps",
    "m1_breakout_dir_12",
    "m1_breakout_dist_12_atr",
    "m1_channel_pos_12",
    "m1_breakout_dir_24",
    "m1_breakout_dist_24_atr",
    "m2_signed_excursion_atr",
    "m2_excursion_dir",
    "m2_signed_rejection_score",
    *GROUPS["M3"][:13],
    "comp_break",
    "high_m1_breakout_dist_12_atr",
    "high_m2_signed_rejection_score",
    "high_m3_basis_funding_composite_z",
}


def orient(x, names, side):
    """Reflect signed covariates. Swap high/low stretch and its flags on shorts."""
    out = x.copy()
    for j, k in enumerate(names):
        if k in SIGNED:
            out[:, j] *= side
    if "m2_stretch_high_atr" in names:
        hi, lo = (names.index(f"m2_stretch_{k}_atr") for k in ("high", "low"))
        for offset in (0, len(names)):
            a, b = hi + offset, lo + offset
            out[side < 0, a], out[side < 0, b] = x[side < 0, b], x[side < 0, a]
    return np.column_stack((out, side))


def managed(x0, x3, key, n):
    # Negative indexing maps short decisions to the final three columns in reverse.
    return np.column_stack((np.zeros(n), x0[key][:n, [2, 3]], x3[key][:n], x0[key][:n, [7, 6]]))


def choose(score, menu):
    """Menu ordered by simplicity. A direction tie on the winning exit stays flat."""
    actions = np.asarray(menu, dtype=np.int8)
    j = score.argmax(1)
    best = score[np.arange(len(j)), j]
    winner = actions[j]
    tie = ((score == best[:, None]) & (actions == -winner[:, None])).any(1)
    return np.where((best > 0) & ~tie, winner, 0).astype(np.int8)


def q40_sides(t, score, bo):
    """Seed 2022 Q2 from mature Q1 breakouts so the first Q3 validation has training events."""
    result = np.zeros_like(bo)
    audit = []
    bounds = (QUARTERS[0] - 91 * MS_DAY, QUARTERS[0], *OOS_FOLD_STARTS_MS, DEV_CUTOFF_MS)
    for start, end in pairwise(bounds):
        train = (t + PURGE <= start) & (bo != 0) & np.isfinite(score)
        threshold = float(np.quantile(score[train], 0.6))
        use = (t >= start) & (t < end) & (score >= threshold)
        result[use] = bo[use]
        audit.append(
            {
                "boundary": start,
                "last_ms": int(t[train].max()),
                "q60": threshold,
                "n": int(train.sum()),
            }
        )
    return result, audit


def rule_tapes(t, streams, momentum, x0, base, valid):
    oos = calendar(t)
    tapes = {CASH: np.zeros(oos.sum(), np.int8), MOM: momentum[oos]}
    for name, side in streams.items():
        for j, ex in enumerate(EXITS, 1):
            tapes[f"{name}:{ex}"] = side[oos] * j
    folds = {}
    for year, bound, end in OUTER:
        train, test, audit = split(t, bound, end)
        train &= valid
        means = base[train][:, ACTIONS].mean(0)
        const = ACTIONS[int(means.argmax())]
        tapes.setdefault(CONST, np.zeros(oos.sum(), np.int8))[test[oos]] = const
        audit.update(constant=const, means=means.tolist(), x0_selection={})
        for name, side in streams.items():
            h, diag = _select_best_x0_horizon_on_mask(side, train, x0["base_net_r"])
            audit["x0_selection"][name] = {"hours": h, **diag}
            a = tapes.setdefault(f"{name}:X0_TRAIN_SEL", np.zeros(oos.sum(), np.int8))
            a[test[oos]] = side[test] * (h // 12)
        folds[str(year)] = audit
    return tapes, folds


def predictions(train, y, test, menu, hybrid, penalties):
    if hybrid:
        # Independent scalar heads pool both directions on the oriented setup.
        return np.stack([ridge(train, col, test, penalties)[0] for col in y.T], axis=2)
    # Both X3 and 24H have a 24H cap. The action kernel retains distinct residual heads.
    actions = [(int(np.sign(a)), 12 if abs(a) == 1 else 24) for a in menu]
    return np.stack(list(ridge_grid(train, y[:, :, None], test, penalties, actions)))[:, :, :, 0]


def mse(pred, actual, constant):
    return {
        "mse": float(np.mean((pred - actual) ** 2)),
        "constant_mse": float(np.mean((constant - actual) ** 2)),
    }


def calibrate_menu(times, preds, actual, baseline, test_x, train_x, train_y, menu, hybrid):
    losses = np.mean((preds[:-1] - actual) ** 2, axis=(1, 2))
    best = int(losses.argmin())

    def utility(scores):
        act = choose(scores, menu)
        return np.sum((act[:, None] == np.array(menu)) * actual, axis=1)

    lift = block_stats(times, utility(preds[-1]) - utility(preds[best]))
    use_tree = lift["se_7d"] is not None and lift["mean"] > lift["se_7d"]
    if use_tree:
        raw = trees(train_x, train_y[:, :, None], test_x)[:, :, 0]
    else:
        raw = predictions(train_x, train_y, test_x, menu, hybrid, (GRID[best],))[0]
    forward = preds[-1 if use_tree else best]
    info = {
        "family": "tree" if use_tree else "ridge",
        "ridge_lambda": GRID[best],
        "tree_minus_ridge": lift,
        "ridge_mse": losses.tolist(),
        "calibration": [],
        "inner_raw": mse(forward, actual, baseline),
    }
    mean, se = np.empty_like(raw), np.empty_like(raw)
    calibrated = np.empty_like(forward)
    for j in range(len(menu)):
        mean[:, j], se[:, j], fit = calibration(times, forward[:, j], actual[:, j], raw[:, j])
        calibrated[:, j] = fit["intercept"] + fit["slope"] * forward[:, j]
        info["calibration"].append(fit)
    info["inner_calibrated"] = mse(calibrated, actual, baseline)
    return raw, mean, se, calibrated, info


def variants(task, menu, raw, mu, se, inner, gate, setup, info):
    lower = choose(mu - se, menu)
    cal = choose(mu, menu)
    if setup:
        out = {"META_LOWER": lower, "META_CAL": cal}
        if setup == BO and task == "HYB_FILTER_X3":
            q = float(np.quantile(inner[:, 0], 0.6))
            info["topq40_threshold"] = q
            out["META_TOPQ40"] = np.where(mu[:, 0] > q, 3, 0)
    else:
        out = {"lower": lower, "cal": cal, "lower_gate": np.where(gate, lower, 0)}
        if task == "NML_X3":
            out["raw"] = choose(raw, menu)
    return out


def tasks(setup):
    if not setup:
        return {"NML_X3": (3, -3), "NML_JOINT": ACTIONS}
    menus = {"HYB_FILTER_X3": (3,), "HYB_EXIT_CHOICE": (1, 2, 3)}
    if setup == BO:
        menus["HYB_FILTER_X0_24H"] = (2,)
    return menus


def fit(t, features, valid, net, blocked, rhos, arm, setup, side):
    """Fit by setup and feature arm. Share identical single-output tree forecasts."""
    oos = calendar(t)
    population = side != 0
    gate = populations(features)["union"]
    full = (1, 2, 3) if setup else ACTIONS
    targets = side[:, None] * np.array(full)
    index = np.arange(len(t))[:, None]
    reward = net[index, targets]
    busy = blocked[index, targets]
    history = {task: [] for task in tasks(setup)}
    info, tapes = {}, {}
    schedule = [(None, a, b) for a, b in pairwise(QUARTERS)] + list(OUTER)
    for year, start, end in schedule:
        train, test, _ = split(t, start, end, inner=year is None)
        train &= valid & population
        test &= population
        if year is None:
            test &= valid
        if not train.any() or not test.any():
            raise ValueError((arm, setup, start, "empty fit"))
        x, threshold, names = design(features, train, ARMS[arm])
        if setup:
            x = orient(x, names, side)
        rho = rhos[start]["rho"]
        y = reward - rho * busy
        a, b = x[train], x[test]
        if year is None:
            tree = trees(a, y[train, :, None], b)[:, :, 0]
        for task, menu in tasks(setup).items():
            prefix = ":".join(filter(None, (task, setup, arm + "_META" if setup else arm)))
            cols = [full.index(action) for action in menu]
            train_y, actual = y[train][:, cols], y[test][:, cols]
            constant = train_y.mean(0)
            stats = {
                "train_n": len(a),
                "test_n": len(b),
                "vol_median": threshold,
                "train_last_ms": int(t[train].max()),
                "rho": rho,
                "menu": list(menu),
            }
            if year is None:
                pred = predictions(a, train_y, b, menu, bool(setup), GRID)
                pred = np.concatenate((pred, tree[None][:, :, cols]))
                history[task].append(
                    (end, t[test], pred, actual, np.broadcast_to(constant, actual.shape), stats)
                )
                continue
            folds = [item for item in history[task] if item[0] <= start]
            times, preds, observed, reference = [
                np.concatenate([item[j] for item in folds], axis=1 if j == 2 else 0)
                for j in range(1, 5)
            ]
            if np.any(times + PURGE > start):
                raise ValueError("Forward calibration leakage")
            raw, mu, se, inner, log = calibrate_menu(
                times, preds, observed, reference, b, a, train_y, menu, bool(setup)
            )
            decisions = variants(task, menu, raw, mu, se, inner, gate[test], setup, log)
            for name, act in decisions.items():
                tape = tapes.setdefault(f"{prefix}:{name}", np.zeros(oos.sum(), np.int8))
                tape[test[oos]] = act * side[test]
            # Test labels are used exclusively below the decision boundary.
            ok = np.isfinite(actual).all(1)
            intercept, slope = linear(mu[ok], actual[ok])
            stats.update(
                log,
                inner_folds=[f[-1] for f in folds],
                outer={
                    **mse(mu[ok], actual[ok], constant),
                    "n": int(ok.sum()),
                    "slope": slope.tolist(),
                    "intercept": intercept.tolist(),
                    "raw_mse": mse(raw[ok], actual[ok], constant)["mse"],
                },
            )
            info.setdefault(prefix, {})[str(year)] = stats
    return tapes, info


def train_asset(tape, grid, bundle, streams, x0, x3):
    t, close, features = released(grid.asset, 0)
    n = len(t)
    if not np.array_equal(t, grid.time[:n]) or not np.array_equal(close, grid.prior_close[:n]):
        raise ValueError("Unaligned released features")
    mask = calendar(t)
    sides = {key: s[:n] for key, s in streams.items()}
    sides[Q40], audit = q40_sides(t, features[COMP], sides[BO])
    valid = x0["valid"][:n] & x3["valid"][:n]
    momentum = bundle.streams["MOMENTUM_24H"]
    rhos = charges(tape, grid, momentum, paths(grid.asset)[0])
    blocked = managed(x0, x3, "blocked_slots", n)
    returns = [managed(x0, x3, k, n) for k in ("base_net_r", "adverse_net_r")]
    tapes, outer = rule_tapes(t, sides, momentum[:n], x0, returns[0], valid)
    report = {
        "q40": audit,
        "q40_oos_changes": int((sides[Q40][mask] != streams[Q40][:n][mask]).sum()),
        "outer": outer,
        "inner": [split(t, a, b, inner=True)[2] for a, b in pairwise(QUARTERS)],
        "charges": rhos,
        "models": {},
        "adverse_refit": {},
        "valid_mature": int(valid.sum()),
    }
    for setup in ("", BO, Q40, M2):
        for arm in ("H5", "FUSION") if setup else ("H5", "MECH", "FUSION"):
            check_host_memory()
            side = sides[setup] if setup else np.ones(n, np.int8)
            for cost, net in zip(COSTS, returns, strict=True):
                signals, info = fit(t, features, valid, net, blocked, rhos, arm, setup, side)
                if cost == COSTS[0]:
                    tapes.update(signals)
                    report["models"].update(info)
                else:
                    for key, a in signals.items():
                        flip = a != tapes[key]
                        report["adverse_refit"][key] = {
                            "flips": int(flip.sum()),
                            "rate": float(flip.mean()),
                            "population_rate": float(flip[side[mask] != 0].mean()),
                        }
        print(grid.asset, setup or "native", "fits complete", flush=True)
    return tapes, report
