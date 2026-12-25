"""Bounded DATA-03 projection and per-asset H6 caches. Run under the wave-D lock."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import numpy as np
import pandas as pd

from .market import DEV_CUTOFF_MS as END
from .market import DEV_START_MS as START
from .market import project_data03_stream

ROOT = Path("/root/workspace/quant/evidence/PKG-R22-S2-H6-DEV-20261216")
INVENTORY = Path("/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json")
ASSETS = ("ETHUSDT", "BTCUSDT", "SOLUSDT")
BAR = 300_000
HOUR = 12 * BAR
CLOCK = 4 * HOUR
HORIZONS = (4, 12, 24, 48)
RESOLUTION = max(HORIZONS) * HOUR + 2 * BAR
OUTAGE = 24  # Allow two hours for a zero-volume terminal outage.
PURGE = RESOLUTION + OUTAGE * BAR
OHLC = ("open", "high", "low", "close")


def january(year):
    return int(datetime(year, 1, 1, tzinfo=UTC).timestamp()) * 1000


def cache_path(asset, kind, params):
    if asset not in ASSETS:
        raise ValueError(asset)
    key = sha256(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return ROOT / "cache" / asset / f"{kind}-{key}.npz"


def cached(path, build):
    if not path.exists():
        data = build()
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp.npz")
        np.savez(temp, **data)
        temp.replace(path)
        return data
    with np.load(path, allow_pickle=False) as file:
        return dict(file)


def project(asset, source):
    times = np.arange(START, END - BAR, BAR)
    data = {"time": times}
    for prefix, market, dataset, columns in (
        ("", "perp", "klines", (*OHLC, "volume", "quote_volume", "trade_count")),
        ("s_", "spot", "klines", OHLC),
        ("m_", "perp", "mark_klines", OHLC),
        ("f_", "perp", "funding", ("funding_rate", "interval_hours")),
    ):
        funding = dataset == "funding"
        parts = []
        for year in range(2021, 2027):
            frame = project_data03_stream(
                INVENTORY,
                symbol=asset,
                dataset=dataset,
                market_type=market,
                frame="settlement" if funding else "5m",
                columns=columns,
                start_ms=max(START, january(year)),
                end_ms=min(END, january(year + 1)),
                expected_manifest_sha256=source,
            ).data
            if market == "spot":  # Mask late prints conservatively, never backfill.
                frame = frame.loc[frame.available_ms == frame.event_time_ms]
            if (frame.available_ms != frame.event_time_ms).any():
                raise ValueError("Projection expects archive final availability")
            index = "funding_time_ms" if funding else "open_ms"
            parts.append(frame.set_index(index)[list(columns)])
        frame = pd.concat(parts, verify_integrity=True).astype(float)
        if not np.isfinite(frame.to_numpy()).all():
            raise ValueError("Invalid source numeric")
        if funding:
            data["ft"] = frame.index.to_numpy(dtype=np.int64)
            if not (np.diff(data["ft"]) > 0).all() or (frame.interval_hours <= 0).any():
                raise ValueError("Invalid settlement schedule")
        else:
            if (
                (frame[list(OHLC)] <= 0).any().any()
                or (frame.high < frame[["open", "close", "low"]].max(axis=1)).any()
                or (frame.low > frame[["open", "close"]].min(axis=1)).any()
            ):
                raise ValueError("Invalid candle")
            frame = frame.reindex(times)
        for name in columns:
            data[prefix + name] = frame[name].to_numpy(dtype=float)
    return data


def load_tape(asset):
    source = sha256(INVENTORY.read_bytes()).hexdigest()
    path = cache_path(asset, "tape", [source, START, END, BAR, "final-v1"])
    tape = cached(path, lambda: project(asset, source))
    if np.any(np.diff(tape["ft"]) > 8 * HOUR + 60_000):
        raise ValueError("Unexplained funding gap")
    return tape, path


def diagnostics(tape):
    ft = tape["ft"]
    delta = np.diff(ft) / HOUR
    return {
        "missing_bars": {k: int(np.isnan(tape[k]).sum()) for k in ("open", "s_open", "m_open")},
        "settlements": len(ft),
        "off_grid": int((ft % BAR != 0).sum()),
        "interval_hours": pd.Series(tape["f_interval_hours"]).value_counts().to_dict(),
        "actual_hours_rounded": pd.Series(delta.round()).value_counts().to_dict(),
        "largest_hours": float(delta.max()),
    }


if __name__ == "__main__":
    for symbol in ASSETS:
        print(symbol, diagnostics(load_tape(symbol)[0]), flush=True)
