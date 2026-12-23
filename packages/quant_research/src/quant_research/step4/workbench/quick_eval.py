"""Fixed-capital, next executable open L2 diagnostics. Never a promotion veto."""

import numpy as np
import pandas as pd

DEFAULT_CAPITALS = (500.0, 1000.0)
DEFAULT_COSTS = (10.0, 15.0, 20.0)
DEFAULT_FUNDING = (1.0, 2.0)


def vector(values):
    a = np.atleast_1d(np.asarray(values, float))
    if not len(a) or not np.isfinite(a).all() or (a < 0).any():
        raise ValueError("invalid scenario")
    return a


def evaluate_weights(
    panel,
    weights,
    capitals=DEFAULT_CAPITALS,
    *,
    window=None,
    cost_bps=DEFAULT_COSTS,
    adverse_funding_mults=DEFAULT_FUNDING,
    comparator=None,
    filters=None,
    subperiods=None,
):
    symbols = list(panel.decision)
    if set(weights) - set(symbols):
        raise ValueError("unexpected symbol")
    start, end = window or panel.window
    if not panel.window[0] <= start < end <= panel.window[1]:
        raise ValueError("window outside panel")
    if any(np.shape(a) != panel.decision_ms.shape for a in weights.values()):
        raise ValueError("unaligned weights")
    mask = (panel.decision_ms >= start) & (panel.decision_ms < end)
    t = panel.decision_ms[mask]
    if len(t) < 2:
        raise ValueError("need at least two timestamps")
    w = np.stack([weights.get(s, np.zeros(len(mask))) for s in symbols]).astype(float)[:, mask]
    if not np.isfinite(w).all():
        raise ValueError("nonfinite weights")
    costs = vector(cost_bps)
    mults = vector(adverse_funding_mults)
    prices = np.stack([panel.execution[s]["next_5m_open"] for s in symbols])[:, mask]
    funding = np.stack([panel.execution[s]["funding"] for s in symbols])[:, mask]
    ok = np.isfinite(prices) & (prices > 0) & (t + 300000 < end)
    valid = ok & np.roll(ok, -1, axis=1)
    valid[:, -1] = False
    missing = int(np.count_nonzero((w != 0) & ~valid))
    w[~valid] = 0
    r = np.divide(np.roll(prices, -1, axis=1), prices, out=np.ones_like(prices), where=valid) - 1
    gross = w * r
    flow = -w * funding
    change = np.abs(np.diff(w, axis=1, prepend=0.0))
    turnover = change.sum()

    def net(bp, mult):
        return gross + flow + np.minimum(flow, 0) * (mult - 1) - change * bp / 10000

    base = net(costs[0], mults[0])
    pnl = base.sum(axis=0)
    eq = np.r_[1, 1 + pnl.cumsum()]
    dd = float((1 - eq / np.maximum.accumulate(eq)).max())
    dates = pd.to_datetime(t, unit="ms", utc=True)
    daily = pd.Series(pnl, index=dates).groupby(dates.floor("D")).sum()
    prev = np.roll(w, 1, axis=1)
    prev[:, 0] = 0

    def attribution(sign):
        part = np.maximum(sign * w, 0)
        return float(
            (
                np.where(sign * w > 0, base + change * costs[0] / 10000, 0)
                - np.abs(part - np.maximum(sign * prev, 0)) * costs[0] / 10000
            ).sum()
        )

    periods = np.array(
        [
            f"{y}" if y < 2025 else f"{y}H{1 + (m > 6)}" if y == 2025 else f"{y}Q{1 + (m - 1) // 3}"
            for y, m in zip(dates.year, dates.month, strict=True)
        ]
    )
    scenarios = {}
    for capital in vector(capitals):
        if capital <= 0:
            raise ValueError("positive capital required")
        rules = [
            (filters or {}).get(s, (100.0, 0.001) if s == "BTCUSDT" else (5.0, 0.001))
            for s in symbols
        ]
        minimum, step = np.array(rules).T[:, :, None]
        value = np.abs(w) * capital
        rounded = (
            np.floor(np.divide(value, prices * step, out=np.zeros_like(value), where=ok))
            * step
            * np.where(ok, prices, 0.0)
        )
        active = value > 0
        scenarios[str(float(capital))] = {
            "tag": "APPROXIMATE_SCENARIO",
            "skip_rate": float((active & (rounded < minimum)).sum() / max(1, active.sum())),
            "rounding_distortion": float((value - rounded).sum() / max(value.sum(), 1e-16)),
            "peak_legs": int(active.sum(axis=0).max()),
            "btc_feasible": bool((rounded[symbols.index("BTCUSDT")] >= 100).any())
            if "BTCUSDT" in symbols
            else None,
            "gross_move_to_20bp": float(np.abs(gross).sum() / (turnover * 0.002))
            if turnover
            else None,
        }
    result = {
        "net_return": float(pnl.sum()),
        "max_drawdown": dd,
        "ret_dd": float(pnl.sum() / dd) if dd else None,
        "daily_sharpe": float(daily.mean() / daily.std() * np.sqrt(365))
        if daily.std() > 0
        else None,
        "turnover": float(turnover),
        "time_in_market": float((w != 0).any(axis=0).mean()),
        "break_even_bps": float((gross + flow).sum() * 10000 / turnover) if turnover else None,
        "stress": {f"{bp:g}bp/{m:g}x": float(net(bp, m).sum()) for bp in costs for m in mults},
        "by_symbol": dict(zip(symbols, base.sum(axis=1).tolist(), strict=True)),
        "by_period": {k.item(): float(pnl[periods == k].sum()) for k in np.unique(periods)},
        "by_side": {"long": attribution(1), "short": attribution(-1)},
        "capitals": scenarios,
        "unpriced_targets": missing,
    }
    if subperiods is not None:
        result["by_period"] = {
            name: float(pnl[(t >= a) & (t < b)].sum()) for name, (a, b) in subperiods.items()
        }
    if comparator is not None:
        result["comparator_delta_return"] = result["net_return"] - comparator
    return result
