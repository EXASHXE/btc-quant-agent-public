"""Proposed single-use DEV entry point. Requires independent issuance. No default run."""

import sys
from collections import deque
from itertools import chain, tee

import pyarrow.parquet as pq

from .._common import D
from .s2_sol import ARMS, BASE, CAPITAL, PATHS, STRESS, WINDOW, Bar, Price, run
from .s2_sol_data import END, PIN, STEP, require

BEGIN = 1704067200000
GRANT = "R22-S2-E-SOL-DEV-01"


def source(paths, cols):
    for path in paths:
        require("period=2021-12" <= path.parent.name < "period=2026-05")
        if path.parent.name >= "period=2024-01":
            yield from pq.read_table(
                path,
                columns=cols,
                partitioning=None,
                filters=[(cols[0], ">", BEGIN), (cols[0], "<", END)],
            ).to_pylist()


def calendar(files):
    cols = ["close_ms", "available_ms", "low", "high", "close"]
    # The account starts flat. Each completed UTC bar settles (open, close].
    terminal = (END - 1) // STEP * STEP
    funding = (
        row
        for row in source(files["funding"], ["funding_time_ms", "funding_rate"])
        if BEGIN < row["funding_time_ms"] <= terminal
    )
    coupon = next(funding, None)
    streams = [
        source(files[k], cols + (["volume"] if k == "perp" else []))
        for k in ("perp", "spot", "mark")
    ]
    for t in range((BEGIN // STEP + 1) * STEP, END, STEP):
        rows = [next(stream) for stream in streams]
        require(all(row["close_ms"] == t for row in rows))
        marks = [Price(*(D(str(row[k])) for k in ("low", "high", "close"))) for row in rows]
        event = None
        if coupon and coupon["funding_time_ms"] <= t:
            event = (coupon["funding_time_ms"], D(str(coupon["funding_rate"])))
            coupon = next(funding, None)
        yield (
            Bar(
                t,
                *marks,
                D(str(rows[0]["volume"])),
                max(r["available_ms"] for r in rows),
                coupon=event,
                source=f"DATA03:{PIN}:SOLUSDT:5m:{t}",
            ),
            t == terminal,
        )
    require(coupon is None)


def study(bars):
    """Reopen bounded monthly projections, keeping only the current flat window in memory."""
    read = bars if callable(bars) else lambda: iter(bars)
    origins = (r for r in run(read(), "CASH", PATHS[0]).log if r[1] == "probe")
    probes = tuple(origins)
    for name, cost in (("base", BASE), ("stress", STRESS)):
        for path in PATHS:
            for arm in ARMS:
                account = run(read(), arm, path, cost)
                yield ["account", name, path, arm, vars(account)]
                del account
                stream = iter(read())
                history = deque(maxlen=WINDOW + 1)
                for t, _, direction, failed, confirmed in probes:
                    while not history or history[-1][0].end < t:
                        history.append(next(stream))
                    require(history[-1][0].end == t and len(history) == WINDOW + 1)
                    stream, future = tee(stream)
                    episode = run(chain(history, future), arm, path, cost, only=t)
                    del future
                    yield [
                        "flat",
                        name,
                        path,
                        arm,
                        t,
                        direction,
                        failed,
                        confirmed,
                        episode.cash - CAPITAL,
                        episode.occupied_ms,
                        episode.log,
                    ]


def main():
    if len(sys.argv) != 1:
        raise SystemExit("Use the integrated Owner grant entrypoint")
    from .s2_integrated import launch

    launch("E")


if __name__ == "__main__":
    main()
