"""Single-slot chronological NAV. Decimal cash changes only via lifecycle postings."""

from __future__ import annotations

import numpy as np
import pandas as pd

from .._common import exact
from .s2_h6_data import BAR, END, HOUR, january
from .s2_h6_model import YEARS
from .s2_h6_paths import ACTIONS, INITIAL, RISK, plan, shared


def trace(tape, p, path):
    """Marks up to exit in LOW_THEN_HIGH order; no extrema from after a stop."""
    first, last = path[0], path[-1]
    start = p.index + 1
    stop = start + (last.time_ms - first.time_ms) // BAR
    count = (stop - start) * 3
    if (
        last.phase == "PROTECTIVE"
        and last.time_ms % BAR == 0
        and last.source.startswith(("low-", "high-"))
    ):
        count -= 2 if first.delta > 0 else 1
    marks = np.column_stack(
        [
            np.where(
                np.isfinite(tape["m_" + k][start:stop]),
                tape["m_" + k][start:stop],
                tape[k][start:stop],
            )
            for k in ("low", "high", "close")
        ]
    ).ravel()[:count]
    times = np.repeat(tape["time"][start:stop] + BAR, 3)[:count]
    nav = float(first.cash) + float(first.delta) * marks
    # Coupons on grid follow bar extremes; off-grid ones precede the enclosing close.
    for post in path[1:-1]:
        nav[times > post.time_ms] += float(post.funding)
    ts = np.array([a.time_ms for a in path])
    values = np.array([float(a.nav) for a in path])
    insert = times.searchsorted(ts, side="right")
    return np.insert(times, insert, ts), np.insert(nav, insert, values)


def drawdown(t, nav):
    high = np.maximum.accumulate(nav)
    dd = 1 - nav / high
    k = int(dd.argmax())
    peak = int(np.flatnonzero(nav[: k + 1] == high[k])[-1])
    after = np.flatnonzero(nav[k:] >= high[k])
    return {
        "max_dd": float(dd[k]),
        "peak_ms": int(t[peak]),
        "trough_ms": int(t[k]),
        "recovery_days_from_trough": float((t[k + after[0]] - t[k]) / HOUR / 24)
        if len(after)
        else None,
        "underwater_days": float((t[k + after[0] if len(after) else -1] - t[peak]) / HOUR / 24),
    }


def summarize(nav_t, nav, ledger, signals, t, lo, hi):
    # The last fully closed mark at midnight belongs to the carried position.
    left, right = nav_t.searchsorted([lo, hi], side="right")
    equity = np.r_[nav[left - 1], nav[left:right], nav[right - 1]]
    times = np.r_[lo, nav_t[left:right], hi]
    mask = (t >= lo) & (t < hi)
    entries = ledger[(ledger.origin >= lo) & (ledger.origin < hi)]
    exited = ledger[(ledger.exit >= lo) & (ledger.exit < hi)]
    held = (ledger.exit.clip(upper=hi) - ledger.entry.clip(lower=lo)).clip(lower=0) / HOUR
    fee = sum(
        ledger.loc[(ledger[col] >= lo) & (ledger[col] < hi), col + "_fee"].sum()
        for col in ("entry", "exit")
    )
    impact = sum(
        ledger.loc[(ledger[col] >= lo) & (ledger[col] < hi), col + "_impact"].sum()
        for col in ("entry", "exit")
    )
    turnover = sum(
        ledger.loc[(ledger[col] >= lo) & (ledger[col] < hi), col + "_turnover"].sum()
        for col in ("entry", "exit")
    )
    net = equity[-1] - equity[0]
    wins = exited.net[exited.net > 0]
    return {
        "start_nav": float(equity[0]),
        "end_nav": float(equity[-1]),
        "net_usdt": float(net),
        "return": float(net / equity[0]),
        **drawdown(times, equity),
        "intended": int((signals[mask] != 0).sum()),
        "filled": len(entries),
        "hours": float(held.sum()),
        "occupancy": float(held.sum() * HOUR / (hi - lo)),
        "initial_margin_days": float((held * ledger.margin).sum() / 24),
        "fee": float(fee),
        "impact": float(impact),
        "turnover": float(turnover),
        "break_even_combined_bps": float((net + fee + impact) * 1e4 / turnover)
        if turnover
        else None,
        "cost_multiple_to_zero": float(1 + net / (fee + impact)) if fee + impact else None,
        "top5_share_positive": float(wins.nlargest(5).sum() / wins.sum()) if len(wins) else None,
        "net_ex_top5_closed_usdt": float(net - wins.nlargest(5).sum()),
        "worst_trade_usdt": float(exited.net.min()) if len(exited) else None,
        "carried_in": int(((ledger.entry < lo) & (ledger.exit >= lo)).sum()),
        "gap_proxy_trades": int(entries.gap.sum()),
    }


COLUMNS = [
    "origin",
    "entry",
    "exit",
    "net",
    "margin",
    "gap",
    "entry_fee",
    "entry_impact",
    "entry_turnover",
    "exit_fee",
    "exit_impact",
    "exit_turnover",
]


@exact
def account(asset, tape, feat, signals, cost, expected):
    t = feat["time"]
    cash, busy = INITIAL, 0
    times, values = [np.array([january(2023) - 1])], [np.array([float(cash)])]
    rows = []
    funding = []
    status = np.zeros(len(t), np.int8)  # 0 flat, 1 filled, 2 displaced, 3 no fill
    execution = cost.to_lifecycle_execution()
    for r in np.flatnonzero(signals):
        if t[r] < busy:
            status[r] = 2
            continue
        side, h = ACTIONS[signals[r]]
        i = int(feat["i"][r])
        p = plan(asset, tape, i, side, feat["x"][r, 5])
        (path,) = shared(p, tape, execution, (h,), cash)
        if not path:
            status[r] = 3
            continue
        first, last = path[0], path[-1]
        net = last.cash - cash
        if abs(float(net / RISK) - expected[r, signals[r]]) > 1e-10:
            raise ValueError("Account and isolated plan disagree")
        status[r] = 1
        cash, busy = last.cash, last.time_ms
        ts, vs = trace(tape, p, path)
        times.append(ts)
        values.append(vs)
        funding.extend((a.time_ms, float(a.funding)) for a in path if a.phase == "FUNDING")
        gap = np.isnan(tape["m_close"][i : i + 1 + (busy - p.origin) // BAR]).any()
        row = [
            p.origin,
            first.time_ms,
            busy,
            float(net),
            float(abs(first.delta) * first.price) * 0.1,
            int(gap),
        ]
        for a in (first, last):
            row.extend(
                [
                    float(a.fee),
                    float(abs(a.price - a.reference) * abs(a.delta)),
                    float(a.reference * abs(a.delta)),
                ]
            )
        rows.append(row)
    ledger = pd.DataFrame(rows, columns=COLUMNS, dtype=float)
    nav_t, nav = np.concatenate(times), np.concatenate(values)
    if np.any(np.diff(nav_t) < 0) or nav_t[-1] >= END or nav[-1] != float(cash):
        raise ValueError("Nonchronological or unresolved account")
    results = {}
    for year in (*YEARS, None):
        lo, hi = (january(year), min(END, january(year + 1))) if year else (january(2023), END)
        metrics = summarize(nav_t, nav, ledger, signals, t, lo, hi)
        subset = status[(t >= lo) & (t < hi)]
        metrics.update(
            displaced=int((subset == 2).sum()),
            nonfill=int((subset == 3).sum()),
            funding=float(sum(value for ts, value in funding if lo <= ts < hi)),
        )
        results[str(year or "ALL")] = metrics
    return results, status, ledger.to_numpy()
