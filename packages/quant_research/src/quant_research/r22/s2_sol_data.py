"""DATA-03 SOL clock-only preflight. No economic columns projected."""

import hashlib
import json
from pathlib import Path

import pyarrow.parquet as pq

from .market import DEV_CUTOFF_MS as END
from .market import DEV_START_MS as START

STEP = 300_000
ROOT = Path("/root/workspace/quant/data/active/hybrid_ml/v1")
PIN = "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe"
SOURCES = {
    ("perp", "klines"): "perp",
    ("spot", "klines"): "spot",
    ("perp", "mark_klines"): "mark",
    ("perp", "index_klines"): "index",
    ("perp", "funding"): "funding",
}


def require(ok):
    if not ok:
        raise ValueError("Unsupported DATA-03 clock or pin")


def partitions():
    raw = (ROOT / "manifests/inventory_v1.json").read_bytes()
    require(hashlib.sha256(raw).hexdigest() == PIN)
    files = {}
    for entry in json.loads(raw)["entries"]:
        p = entry["partition"]
        name = SOURCES.get((p["market_type"], p["dataset"]))
        if (
            not name
            or p["symbol"] != "SOLUSDT"
            or p["frame"] != ("settlement" if name == "funding" else "5m")
        ):
            continue
        require(entry["time_unit"] == "ms" and name not in files and len(entry["locator"]) == 53)
        files[name] = []
        for loc in sorted(entry["locator"], key=lambda loc: Path(loc).parent.name):
            path = Path(loc)
            require(
                path.resolve().is_relative_to(ROOT.resolve())
                and "period=2021-12" <= path.parent.name < "period=2026-05"
            )
            with path.open("rb") as f:
                require(
                    hashlib.file_digest(f, "sha256").hexdigest()
                    == entry["metadata"]["locator_sha256s"][loc]
                )
            files[name].append(path)
    require(set(files) == set(SOURCES.values()))
    return files


def cadence(rows):
    prior = None
    changes = []
    late = 0
    for t, available, h in rows:
        require(START <= t == available < END and h in (2, 4, 8) and t % 3600000 <= 31)
        if prior:
            require(any(abs(t - prior[0] - n * 3600000) <= 31 for n in (h, prior[1])))
        if not prior or prior[1] != h:
            changes.append([t, h])
        prior = t, h
        late += int(bool(t % 3600000))
    return changes, late


def preflight(files):
    result = {"inventory": PIN}
    for name, paths in files.items():
        funding = name == "funding"
        cols = (
            ["funding_time_ms", "available_ms", "interval_hours"]
            if funding
            else ["open_ms", "close_ms", "available_ms"]
        )

        def clocks(paths=paths, cols=cols):
            for path in paths:
                table = pq.ParquetFile(path).read(columns=cols)
                yield from zip(*(c.to_pylist() for c in table.columns), strict=True)

        if funding:
            rows = list(clocks())
            changes, late = cadence(rows)
            require(len(rows) == 4911 and late == 2108 and [h for _, h in changes] == [8, 4, 2, 8])
            result[name] = {"count": len(rows), "changes": changes, "late": late}
            continue
        cursor = START
        max_lag = 0
        gaps = []
        for t, c, a in clocks():
            require(cursor <= t < END and t % STEP == 0 and c == t + STEP and a >= c)
            if c == END:
                continue
            max_lag = max(max_lag, a - c)
            gaps.extend(range(cursor, t, STEP))
            cursor = c
        gaps.extend(range(cursor, END - STEP, STEP))
        require(len(gaps) == {"perp": 0, "spot": 16, "mark": 5, "index": 4}[name])
        result[name] = {
            "max_lag_ms": max_lag,
            "count": (END - START) // STEP - 1 - len(gaps),
            "missing_open_ms": gaps,
        }
    return result


if __name__ == "__main__":
    print(json.dumps(preflight(partitions()), indent=2))
