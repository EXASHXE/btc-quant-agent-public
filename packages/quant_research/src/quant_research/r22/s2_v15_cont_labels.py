"""Q4 hard-stop forks. Policy state is independent of both forks' future settlement."""

import json
from decimal import Decimal

import numpy as np

from .._common import exact
from .s2_v15_cont_contracts import (
    AGES,
    BO,
    HORIZONS,
    OUT,
    PURGE,
    SIDES,
    begin,
    destinations,
    load_inputs,
    paths,
    resources,
)
from .s2_v15_exec_contracts import DEV_CUTOFF_MS, MS_1H, MS_5M
from .s2_v15_exec_kernel import price_x0_shared_48h, size_v15_entry
from .s2_v15_exec_tape import to_dec
from .s2_v15_risk_reval_contracts import check_host_memory

FEATURES = (
    "age",
    *(f"age_{h}" for h in AGES),
    "open_R",
    "open_sign",
    "age_open_R",
    "to_stop",
    "from_vwap",
    "to_channel",
    "since_signal",
    "last_4h",
    "last_1h",
    "rv4_atr",
    "signed_mark_basis",
    "channel_missing",
    "basis_missing",
)


@exact
def checkpoint(tape, grid, row, age, entry, execution):
    """Use only settled entry fields and completed prices through the checkpoint."""
    i = int(grid.bar_idx[row])
    k = i + age * 12 - 1
    close_ms = int(tape.time[k]) + MS_5M
    if (
        age not in AGES
        or close_ms != int(grid.time[row]) + age * MS_1H
        or close_ms >= DEV_CUTOFF_MS
    ):
        raise ValueError("Invalid checkpoint")
    side = entry.side
    vwap = entry.entry_vwap
    if vwap is None or entry.first_fill_ms is None or entry.first_fill_ms > close_ms:
        raise ValueError("Unfilled entry")
    q = entry.filled_qty * Decimal(side)
    px, fee = execution.quote(vwap, side)
    cost = entry.filled_qty * (abs(px - vwap) + fee)
    lo, hi = np.searchsorted(tape.ft, [entry.first_fill_ms, close_ms], side="right")
    funding = Decimal(0)
    for j in range(lo, hi):
        kf = (int(tape.ft[j]) - tape.first_open_ms) // MS_5M - 1
        funding -= q * tape.mark_price(kf, "close", allow_perp_proxy=True) * to_dec(tape.f_rate[j])
    mark = tape.mark_price(k, "close", allow_perp_proxy=True)
    open_r = float((q * (mark - vwap) + funding - cost) / entry.budget)
    atr = grid.atr_4h[row]
    c = tape.close[k]
    channel = (grid.ch12_high_dec if side == 1 else grid.ch12_low_dec)[row]
    basis = side * (tape.m_close[k] - c) / atr if tape.mark_valid[k] else np.nan
    rv = np.linalg.norm(np.diff(tape.close[k - 48 : k + 1])) / atr
    a = age / 20
    return (
        a,
        *(float(h == age) for h in AGES),
        open_r,
        np.sign(open_r),
        a * open_r,
        side * (c - float(entry.stop)) / atr,
        side * (c - float(vwap)) / atr,
        side * (float(channel) - c) / atr if channel is not None else np.nan,
        side * (c - grid.prior_close[row]) / atr,
        side * (c - tape.close[k - 48]) / atr,
        side * (c - tape.close[k - 12]) / atr,
        rv,
        basis,
        float(channel is None),
        float(not tape.mark_valid[k]),
    )


def live_at(tape, entry, age):
    """Test the prefix of a contiguous 24H shadow, independent of final exit reason.

    Slot k is booked at close k before the decision. Once flat the episode
    terminates, so no later event can add a missed slot. A triggered stop
    awaiting capacity can still occupy a slot but admits no discretionary exit.
    """
    if entry.first_fill_ms is None or entry.blocked_slots < age // 4:
        return False
    start = tape.bar_index_for_open(entry.first_fill_ms)
    end = tape.bar_index_for_open(entry.decision_ms) + 12 * age
    if start >= end:
        return False
    prices = tape.low if entry.side == 1 else tape.high
    crossed = entry.side * (prices[start:end] - float(entry.stop)) <= 0
    return not np.any(crossed & (tape.volume[start:end] > 0))


def fork(e, h):
    if (
        not e.filled
        or e.stopped
        or e.exit_reason != "TIME"
        or e.unsupported_reason is not None
        or h.unsupported_reason is not None
    ):
        return np.nan, np.nan
    return float(h.net_r - e.net_r), h.blocked_slots - e.blocked_slots


def ticket(tape, grid, r, side, path):
    i = int(grid.bar_idx[r])
    stop, qty, _, rejection = size_v15_entry(
        asset=tape.asset,
        decision_ms=int(grid.time[r]),
        perp_close=grid.prior_close_dec[r],
        mark_close=tape.mark_price(i - 1, "close", allow_perp_proxy=False),
        atr_4h=grid.atr_4h_dec[r],
        side=side,
        nav=path.config.initial_cash,
        path=path,
    )
    return None if rejection else (stop, qty)


def build_shadow(asset):
    start = begin()
    tape, grid, _bundle, streams, _ = load_inputs(asset)
    costs = paths(asset)
    pairs = destinations(grid, streams)
    shape = (grid.n_clocks, 2, len(AGES))
    x = np.full((*shape, len(FEATURES)), np.nan)
    net = np.full((2, grid.n_clocks, 2, len(HORIZONS)), np.nan)
    delta = np.full((2, *shape, 2), np.nan)
    for r in np.flatnonzero(grid.time + PURGE < DEV_CUTOFF_MS).tolist():
        if r % 1000 == 0:
            check_host_memory()
        for j, side in enumerate(SIDES):
            if asset == "SOLUSDT" and streams[BO][r] != side and (r, side) not in pairs:
                continue
            fixed = ticket(tape, grid, r, side, costs[0])
            for b, path in enumerate(costs):
                episodes = price_x0_shared_48h(
                    tape,
                    bar_idx=int(grid.bar_idx[r]),
                    side=side,
                    atr_4h=grid.atr_4h_dec[r],
                    path=path,
                    horizons=HORIZONS,
                    ticket_override=fixed,
                )
                for a, h in enumerate(HORIZONS):
                    e = episodes[h]
                    if e.unsupported_reason is None:
                        net[b, r, j, a] = float(e.net_r)
                    if h == 24:
                        continue
                    delta[b, r, j, a] = fork(e, episodes[h + 4])
                    # A stop during exit latency may invalidate a label. It must
                    # never suppress a prediction that was live at decision time.
                    if b == 0 and live_at(tape, episodes[24], h):
                        x[r, j, a] = checkpoint(tape, grid, r, h, episodes[24], path.execution)
    stats = resources(start)
    np.savez_compressed(
        OUT / f"shadow_{asset}.npz",
        time=grid.time,
        features=x,
        net=net,
        delta=delta,
        stats=json.dumps(stats),
    )
    print(asset, "shadow", stats, flush=True)
