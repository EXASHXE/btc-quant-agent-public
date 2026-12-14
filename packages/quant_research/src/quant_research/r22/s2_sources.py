"""Offline partition qualification. Only schema, byte seals and UTC clocks are read here."""

import hashlib
import json
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

from .._common import HOUR, MINUTE, ResearchError
from . import market
from .s2_learned_inputs import FEATURES, INVENTORY, PINS, STORE, Catalog
from .s2_sol_data import cadence

ROOT = Path("/root/workspace/quant/data/active")
START, END = market.DEV_START_MS, market.DEV_CUTOFF_MS
STEP = 5 * MINUTE
AB = ("ETHUSDT", "BTCUSDT")
CORE = (*AB, "SOLUSDT")


def check(ok, name):
    if not ok:
        raise ResearchError(f"Invalid DEV input: {name}")


def inspect_clock(files, dataset, width, required):
    funding = dataset == "funding"
    oi = dataset == "oi_metrics"
    features = dataset == "features"
    cols = (
        ["funding_time_ms", "available_ms", "interval_hours"]
        if funding
        else ["create_time_ms", "available_ms"]
        if oi
        else ["open_ms", "close_ms", "available_ms"]
    )
    cursor = START + (width if features else 0)
    gaps, schedule = [], []
    count = max_delay = 0
    for path, sha in files:
        with path.open("rb") as f:
            check(hashlib.file_digest(f, "sha256").hexdigest() == sha, path)
        parquet = pq.ParquetFile(path)
        check(set(cols + required) <= set(parquet.schema_arrow.names), path)
        for batch in parquet.iter_batches(batch_size=8192, columns=cols, use_threads=False):
            values = {k: batch.column(k).to_numpy() for k in cols}
            if funding:
                schedule.extend(zip(*(values[k].tolist() for k in cols), strict=True))
                continue
            opened, available = values[cols[0]], values["available_ms"]
            event = opened if oi else values["close_ms"]
            key = available if features else opened
            check(np.all((opened >= START) & (opened < END) & (available >= event)), path)
            if not oi:
                check(np.all(event == opened + width), path)
            if features:
                check(np.all(event == available), path)
            key = key[(event < END) & (available < END)]
            if not len(key):
                continue
            delta = np.diff(key, prepend=cursor - width)
            check(np.all((delta > 0) & (key % width == 0)), path)
            for i in np.flatnonzero(delta > width):
                gaps.append([int(key[i] - delta[i] + width), int(key[i])])
            max_delay = max(max_delay, int((available - event).max()))
            cursor = int(key[-1]) + width
            count += len(key)
    if funding:
        changes, late = cadence(schedule)
        check(
            schedule and schedule[0][0] - START <= 31 and END - schedule[-1][0] <= 8 * HOUR, dataset
        )
        return {
            "count": len(schedule),
            "changes": changes,
            "late": late,
            "clocks": [t for t, _, _ in schedule],
        }
    stop = END if features else END - width
    if cursor < stop:
        gaps.append([cursor, stop])
    check(count > 0, dataset)
    return {"count": count, "max_delay_ms": max_delay, "gaps": gaps}


def qualify(lane, assets, root=ROOT):
    """Pin each selected file before any subsequent economic projection."""
    catalog = Catalog(root)
    report = {"pins": PINS, "files": {}, "coverage": {}}
    for asset in assets:
        frame = "1m" if lane == "B" else "5m"
        bar = ["open", "high", "low", "close"]
        series = [
            ("perp", "klines", frame, bar + ["volume"] + (["quote_volume"] if lane == "A" else [])),
            ("perp", "mark_klines", frame, bar),
            ("spot", "klines", frame, bar + ["volume", "quote_volume"]),
            ("perp", "funding", "settlement", ["funding_rate"]),
        ]
        if lane in ("B", "D"):
            series.append(("perp", "oi_metrics", "5m", ["sum_open_interest"]))
        if lane == "B":
            series.append(("perp", "features", "1h", list(FEATURES)))
        if lane == "E":
            series.append(("perp", "index_klines", "5m", []))
        for market_type, ds, fr, required in series:
            key = f"{asset}/{market_type}/{ds}/{fr}"
            if ds == "features":
                parts = json.loads((root / STORE).read_bytes())["partitions"]
                files = []
                for p in parts:
                    if (p["venue"], p["market_type"], p["symbol"], p["frame"]) != (
                        "binance",
                        "perp",
                        asset,
                        fr,
                    ):
                        continue
                    check(START <= p["period_start_ms"] < p["period_end_ms"] <= END, key)
                    files.append(
                        (
                            market.validate_partition_path(
                                catalog.store / p["relative_path"], allowed_root=root
                            ),
                            p["sha256"],
                        )
                    )
                files.sort()
            else:
                paths, _, entry = market.resolve_data03_partitions(
                    catalog.inventory,
                    symbol=asset,
                    dataset=ds,
                    frame=fr,
                    market_type=market_type,
                    start_ms=START,
                    end_ms=END,
                    expected_manifest_sha256=PINS[INVENTORY],
                )
                check(entry["time_unit"] == "ms", key)
                files = [
                    (
                        market.validate_partition_path(p, allowed_root=root),
                        entry["metadata"]["locator_sha256s"][str(p)],
                    )
                    for p in sorted(paths, key=lambda p: p.parent.name)
                ]
            if ds != "features":
                check(
                    all("period=2021-12" <= p.parent.name < "period=2026-05" for p, _ in files), key
                )
            report["files"].update({str(p): sha for p, sha in files})
            info = inspect_clock(files, ds, {"1m": MINUTE, "1h": HOUR}.get(fr, STEP), required)
            report["coverage"][key] = info
            if ds == "funding":
                if asset == "SOLUSDT":
                    check(
                        len(info["clocks"]) == 4911
                        and [x[1] for x in info["changes"]] == [8, 4, 2, 8],
                        key,
                    )
                else:
                    check(
                        all(
                            0 <= t - s <= 31
                            for t, s in zip(
                                info["clocks"], range(START, END, 8 * HOUR), strict=True
                            )
                        )
                        and all(h == 8 for _, h in info["changes"]),
                        key,
                    )
            elif market_type == "perp" and ds in ("klines", "mark_klines"):
                check(info["max_delay_ms"] == 0, key)
                if ds == "klines":
                    check(not info["gaps"], key)
    return report
