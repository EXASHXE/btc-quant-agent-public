"""L1 diagnostics and L2 small-account preview, never an execution certificate."""

import numpy as np

from ...step4.universe import hard_ceiling_for_symbol
from ...step4.workbench.composable import weights
from ..sdk.market_rules import APPROX_FILTER_SPECS
from .capital import CAPITAL_ROLES, DEFAULT_CAPITALS


def exposure_guard(times, target, fillable, ceiling=None, limit=504 * 3600000):
    """A missed flat never advances or restarts the exposure clock."""
    held = 0.0
    opened = None
    for i, t in enumerate(times):
        if ceiling is not None and t > ceiling and (held or target[i]):
            return "unresolved_delisting"
        desired = target[i]
        if held and t - opened >= limit and (desired * held > 0 or not fillable[i]):
            return "expired_without_flat"
        if fillable[i]:
            if desired * held <= 0:
                opened = t if desired else None
            held = desired
    return "terminal_residual" if held else None


def screen(panel, strategy, stage, capital=1000, cost=10, *, capitals=DEFAULT_CAPITALS):
    targets = weights(strategy, panel.decision)
    syms = list(panel.decision)
    ts = panel.decision_ms
    if set(targets) - set(syms) or len(ts) < 2 or capital <= 0:
        raise ValueError("invalid screen")
    w = np.stack([targets.get(s, np.zeros(len(ts))) for s in syms]).astype(float)
    if w.shape != (len(syms), len(ts)) or not np.isfinite(w).all():
        raise ValueError("invalid target vector")
    px = np.stack([panel.execution[s]["next_5m_open"] for s in syms])
    vol = np.stack([panel.execution[s]["next_5m_vol"] for s in syms])
    fill = np.isfinite(px) & (px > 0) & np.isfinite(vol) & (vol > 0)
    ok = fill[:, :-1] & fill[:, 1:]
    r = np.divide(px[:, 1:], px[:, :-1], where=ok, out=np.ones_like(px[:, 1:])) - 1
    if stage == "L1_vector":
        x = w[:, :-1][ok]
        y = r[ok]
        return {
            "ic": float(np.corrcoef(x, y)[0, 1]) if len(x) > 1 and x.std() and y.std() else None,
            "observations": len(x),
            "conditional_payoff": {
                str(k): float(y[np.sign(x) == k].mean()) if (np.sign(x) == k).any() else None
                for k in (-1, 0, 1)
            },
        }
    if stage != "L2_shift_left":
        raise ValueError(stage)
    # Predeclare a terminal order at the last scheduled executable open.
    w[:, ts + 600000 >= panel.window[1]] = 0
    w[:, -1] = 0
    failures = {}
    for i, s in enumerate(syms):
        ceiling = hard_ceiling_for_symbol(s)
        active = w[i] != 0
        # Forward-fill the last executable target. A missed flat cannot reset
        # the clock. Keep the scalar guard for expiry and delisting precedence.
        index = np.arange(len(ts))
        last = np.maximum.accumulate(np.where(fill[i], index, -1))
        direction = np.where(last >= 0, np.sign(w[i, last]), 0)
        reset = (direction == 0) | (direction != np.roll(direction, 1))
        age = ts - ts[np.maximum.accumulate(np.where(reset, index, 0))]
        if (age >= 504 * 3600000).any() or direction[-1] or ceiling is not None:
            reason = exposure_guard(ts + 300000, w[i], fill[i], ceiling)
            if reason:
                failures[s] = reason
        if (active[:-1] & ~ok[i]).any():
            failures.setdefault(s, "missing_fill_or_mark")
    funding = np.stack([panel.execution[s]["funding"] for s in syms])
    gross = float((w[:, :-1] * (r - funding[:, :-1])).sum())
    turnover = float(np.abs(np.diff(w, axis=1, prepend=0.0)).sum())
    step, _, _, _, minimum = np.asarray([APPROX_FILTER_SPECS[s] for s in syms], float).T[:, :, None]
    previews = {}
    for cap in capitals:
        value = np.abs(w) * cap
        lots = np.floor(np.divide(value, px * step, out=np.zeros_like(px), where=fill))
        rounded = lots * step * np.where(fill, px, 0.0)
        active = value > 0
        skip = active & (rounded < minimum)
        previews[f"{cap:g}"] = {
            "role": CAPITAL_ROLES.get(cap, "custom"),
            "step_distortion": float((value - rounded).sum() / max(value.sum(), 1e-12)),
            "min_notional_skip_rate": float(skip.sum() / max(int(active.sum()), 1)),
            "mean_active_legs": float((active & ~skip).sum(axis=0).mean()),
        }
    return {
        "valid": not failures,
        "failures": failures,
        "executability": previews,
        "turnover": turnover,
        "net": None if failures else gross - turnover * cost / 1e4,
        "cost_headroom_bp": {
            str(bp): 1e4 * gross / turnover - bp if turnover and not failures else None
            for bp in (10, 15, 20)
        },
    }
