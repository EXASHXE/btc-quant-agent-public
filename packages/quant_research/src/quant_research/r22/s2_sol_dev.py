"""Proposed single-use DEV entry point. Requires independent issuance. No default run."""

import json
import sys
from dataclasses import asdict
from pathlib import Path

import pyarrow.parquet as pq

from .._common import D
from .s2_sol import ARMS, BASE, CAPITAL, FAMILY, PATHS, STRESS, WINDOW, Bar, Price, run
from .s2_sol_data import END, PIN, STEP, partitions, preflight, require

BEGIN = 1704067200000
GRANT = "R22-S2-E-SOL-DEV-01"


def source(paths, cols):
    for path in paths:
        if path.parent.name >= "period=2024-01":
            yield from pq.read_table(
                path, columns=cols, partitioning=None, filters=[(cols[0], "<", END)]
            ).to_pylist()


def calendar(files):
    cols = ["close_ms", "available_ms", "low", "high", "close"]
    funding = source(files["funding"], ["funding_time_ms", "funding_rate"])
    coupon = next(funding, None)
    streams = [
        source(files[k], cols + (["volume"] if k == "perp" else []))
        for k in ("perp", "spot", "mark")
    ]
    for t in range(BEGIN + STEP, END, STEP):
        rows = [next(stream) for stream in streams]
        require(all(row["close_ms"] == t for row in rows))
        marks = [Price(*(D(str(row[k])) for k in ("low", "high", "close"))) for row in rows]
        event = None
        if coupon and coupon["funding_time_ms"] == BEGIN:
            coupon = next(funding, None)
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
            ),
            t == END - STEP,
        )
    require(not coupon or coupon["funding_time_ms"] > END - STEP)


def study(bars):
    # Cash always survives and enumerates every independent structural origin.
    origins = [r for r in run(bars, "CASH", PATHS[0]).log if r[1] == "probe"]
    for name, cost in (("base", BASE), ("stress", STRESS)):
        for path in PATHS:
            for arm in ARMS:
                account = run(bars, arm, path, cost)
                yield ["account", name, path, arm, asdict(account)]
                del account
                for t, _, direction, failed, confirmed in origins:
                    index = (t - bars[0][0].end) // STEP
                    episode = run(
                        (bars[i] for i in range(index - WINDOW, len(bars))), arm, path, cost, only=t
                    )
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
    if len(sys.argv) != 2:
        raise SystemExit("NOT ISSUED. Requires Owner grant file.")
    grant = Path(sys.argv[1])
    require(
        grant.name == GRANT + ".json"
        and json.loads(grant.read_text())
        == {"issued": True, "grant": GRANT, "family": FAMILY, "inventory": PIN}
    )
    with grant.with_suffix(".jsonl").open("x") as out:
        files = partitions()
        audit = preflight(files)
        for key in ("perp", "mark", "spot", "index"):
            require(all(t < BEGIN for t in audit[key]["missing_open_ms"]))
        print(json.dumps([GRANT, FAMILY, audit]), file=out, flush=True)
        for row in study(list(calendar(files))):
            print(json.dumps(row, default=str, separators=(",", ":")), file=out)
        print(json.dumps(["complete", GRANT]), file=out)


if __name__ == "__main__":
    main()
