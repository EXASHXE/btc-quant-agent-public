"""Deterministic synthetic fixtures for ML data foundation tests and usage examples."""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .._common import HOUR
from ..data_store import APP_ID, DATA_VERSION, DEV_ONLY, SCHEMA
from ..records import (
    ARCHIVE_FINAL_BAR,
    ARCHIVE_SETTLEMENT_EVENT,
    MODELED_CONSERVATIVE_LAG,
)
from .contracts import FRAME_MS, PartitionKey
from .readers import DataCatalog, InventoryEntry

# Pre-holdout synthetic start: 2025-01-01T00:00:00Z (well inside DEV_ONLY boundary).
DEFAULT_SYNTHETIC_START_MS = 1_735_689_600_000


def _fmt_dec(val: float, places: int = 6) -> str:
    return format(Decimal(f"{val:.{places}f}"), "f")


def make_synthetic_klines_df(
    *,
    n_bars: int = 80,
    frame: str = "1h",
    start_ms: int = DEFAULT_SYNTHETIC_START_MS,
    base_price: float = 50_000.0,
    seed: int = 42,
    basis_bps: float = 0.0,
    include_microstructure: bool = True,
    gap_index: int | None = None,
) -> pd.DataFrame:
    """Generate deterministic OHLCV (+ quote volume, trade count, taker volumes) DataFrame."""
    rng = np.random.default_rng(seed)
    width = FRAME_MS[frame]
    rows: list[dict[str, Any]] = []
    price = base_price

    for idx in range(n_bars):
        if gap_index is not None and idx == gap_index:
            continue
        open_ms = start_ms + idx * width
        close_ms = open_ms + width
        drift = 0.0004 * math.sin(idx / 7.0)
        shock = float(rng.normal(0.0, 0.0045))
        op = price
        cl = max(1.0, op * math.exp(drift + shock))
        wick_up = abs(float(rng.normal(0.002, 0.001)))
        wick_dn = abs(float(rng.normal(0.002, 0.001)))
        hi = max(op, cl) * (1.0 + wick_up)
        lo = min(op, cl) * max(0.01, 1.0 - wick_dn)

        scale = 1.0 + basis_bps / 10_000.0
        row: dict[str, Any] = {
            "open_ms": open_ms,
            "close_ms": close_ms,
            "available_ms": close_ms,
            "open": round(op * scale, 4),
            "high": round(hi * scale, 4),
            "low": round(lo * scale, 4),
            "close": round(cl * scale, 4),
        }
        if include_microstructure:
            vol = round(float(rng.uniform(25.0, 180.0)), 4)
            qvol = round(vol * ((row["open"] + row["close"]) / 2.0), 4)
            tcnt = int(rng.integers(350, 2200))
            buy_share = float(np.clip(0.5 + 8.0 * (cl - op) / max(op, 1.0), 0.2, 0.8))
            tb_vol = round(vol * buy_share, 4)
            tb_qvol = round(qvol * buy_share, 4)
            row.update(
                {
                    "volume": vol,
                    "quote_volume": qvol,
                    "trade_count": tcnt,
                    "taker_buy_volume": tb_vol,
                    "taker_buy_quote_volume": tb_qvol,
                }
            )
        rows.append(row)
        price = cl
    return pd.DataFrame(rows)


def make_synthetic_premium_klines_df(
    *,
    n_bars: int = 80,
    frame: str = "1h",
    start_ms: int = DEFAULT_SYNTHETIC_START_MS,
    seed: int = 77,
) -> pd.DataFrame:
    """Generate deterministic signed premium-index klines (may cross zero / be negative)."""
    rng = np.random.default_rng(seed)
    width = FRAME_MS[frame]
    rows: list[dict[str, Any]] = []
    for idx in range(n_bars):
        open_ms = start_ms + idx * width
        close_ms = open_ms + width
        center = 0.0003 * math.sin(idx / 10.0)
        op = center + float(rng.normal(0.0, 0.0001))
        cl = center + float(rng.normal(0.0, 0.0001))
        hi = max(op, cl) + abs(float(rng.normal(0.00008, 0.00003)))
        lo = min(op, cl) - abs(float(rng.normal(0.00008, 0.00003)))
        rows.append(
            {
                "open_ms": open_ms,
                "close_ms": close_ms,
                "available_ms": close_ms,
                "open": round(op, 8),
                "high": round(hi, 8),
                "low": round(lo, 8),
                "close": round(cl, 8),
            }
        )
    return pd.DataFrame(rows)


def make_synthetic_funding_df(
    *,
    start_ms: int = DEFAULT_SYNTHETIC_START_MS,
    n_8h: int = 12,
    n_4h: int = 8,
    skip_index: int | None = None,
    base_mark_price: float = 50_000.0,
) -> pd.DataFrame:
    """Generate deterministic funding settlements with optional 8h->4h cadence transition and gap.

    Each settlement's ``interval_hours`` declares the elapsed interval ending at that settlement,
    matching Binance Data Vision ``fundingRate`` and ``quant_research.funding.Cadence``.
    """
    rows: list[dict[str, Any]] = []
    schedule: list[int] = [8] * n_8h + [4] * n_4h
    ts = start_ms
    for idx, interval_h in enumerate(schedule):
        if idx > 0:
            ts += interval_h * HOUR
        if skip_index is None or idx != skip_index:
            rate = (
                0.0001 + 0.00005 * math.sin(idx / 3.0)
                if interval_h == 8
                else -0.00005 + 0.00006 * math.cos(idx / 2.5)
            )
            rows.append(
                {
                    "funding_time_ms": ts,
                    "available_ms": ts,
                    "funding_rate": round(rate, 8),
                    "interval_hours": interval_h,
                    "mark_price": round(base_mark_price * (1.0 + 0.001 * idx), 2),
                }
            )
    return pd.DataFrame(rows)


def make_synthetic_oi_metrics_df(
    *,
    n_rows: int = 120,
    start_ms: int = DEFAULT_SYNTHETIC_START_MS,
    frame: str = "1h",
    base_oi: float = 85_000.0,
    base_price: float = 50_000.0,
    include_ls_ratios: bool = True,
    inject_out_of_order: bool = False,
    seed: int = 99,
) -> pd.DataFrame:
    """Generate deterministic OI + same-file Long/Short ratio metrics DataFrame."""
    rng = np.random.default_rng(seed)
    width = FRAME_MS[frame]
    rows: list[dict[str, Any]] = []
    oi = base_oi
    for idx in range(n_rows):
        create_ms = start_ms + idx * width
        oi = max(100.0, oi * (1.0 + float(rng.normal(0.0005, 0.006))))
        px = base_price * (1.0 + 0.0002 * idx)
        row: dict[str, Any] = {
            "create_time": datetime.fromtimestamp(create_ms / 1000.0, tz=UTC).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "sum_open_interest": round(oi, 4),
            "sum_open_interest_value": round(oi * px, 2),
        }
        if include_ls_ratios:
            row.update(
                {
                    "count_toptrader_long_short_ratio": round(1.15 + 0.15 * math.sin(idx / 6.0), 5),
                    "sum_toptrader_long_short_ratio": round(1.05 + 0.20 * math.cos(idx / 8.0), 5),
                    "count_long_short_ratio": round(1.30 + 0.10 * math.sin(idx / 5.0), 5),
                    "sum_taker_long_short_vol_ratio": round(max(0.1, 1.0 + 0.25 * math.sin(idx / 4.0)), 5),
                }
            )
        rows.append(row)
    df = pd.DataFrame(rows)
    if inject_out_of_order and len(df) >= 5:
        # Swap two rows to simulate known Binance metrics archive disorder.
        df.iloc[[2, 4]] = df.iloc[[4, 2]].to_numpy()
    return df


def write_synthetic_dev_sqlite(
    db_path: Path,
    *,
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT"),
    start_ms: int = DEFAULT_SYNTHETIC_START_MS,
    n_1h_bars: int = 96,
) -> Path:
    """Write a valid DEV_ONLY QUANT research SQLite database containing 1h/4h/1d klines, funding, and oi."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path))
    try:
        for stmt in SCHEMA:
            conn.execute(stmt)
        conn.execute(f"PRAGMA application_id={APP_ID}")
        conn.execute(f"PRAGMA user_version={DATA_VERSION}")
        end_ms = start_ms + n_1h_bars * FRAME_MS["1h"]
        meta = {
            "role": DEV_ONLY,
            "start_ms": str(start_ms),
            "end_ms": str(end_ms),
            "split_id": "synthetic_ml_data02_fixture",
            "full_archive_manifest_sha256": "a" * 64,
        }
        conn.executemany("INSERT INTO store_metadata VALUES (?, ?)", meta.items())

        for sym_idx, sym in enumerate(symbols):
            base_px = 50_000.0 if sym == "BTCUSDT" else 3_000.0
            for frame, count in (
                ("1h", n_1h_bars),
                ("4h", max(12, n_1h_bars // 4)),
                ("1d", max(4, n_1h_bars // 24)),
            ):
                kdf = make_synthetic_klines_df(
                    n_bars=count,
                    frame=frame,
                    start_ms=start_ms,
                    base_price=base_px,
                    seed=100 + sym_idx * 10 + len(frame),
                )
                conn.executemany(
                    "INSERT INTO klines VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            sym,
                            frame,
                            int(r.open_ms),
                            int(r.close_ms),
                            int(r.available_ms),
                            _fmt_dec(r.open, 4),
                            _fmt_dec(r.high, 4),
                            _fmt_dec(r.low, 4),
                            _fmt_dec(r.close, 4),
                            _fmt_dec(r.volume, 4),
                            _fmt_dec(r.quote_volume, 4),
                            int(r.trade_count),
                            _fmt_dec(r.taker_buy_volume, 4),
                            _fmt_dec(r.taker_buy_quote_volume, 4),
                            ARCHIVE_FINAL_BAR,
                        )
                        for r in kdf.itertuples(index=False)
                    ],
                )

            fdf = make_synthetic_funding_df(
                start_ms=start_ms, n_8h=max(4, n_1h_bars // 8), n_4h=0, base_mark_price=base_px
            )
            conn.executemany(
                "INSERT INTO funding VALUES (?,?,?,?,?,?,?)",
                [
                    (
                        sym,
                        int(r.funding_time_ms),
                        int(r.available_ms),
                        _fmt_dec(r.funding_rate, 8),
                        _fmt_dec(r.mark_price, 2),
                        int(r.interval_hours),
                        ARCHIVE_SETTLEMENT_EVENT,
                    )
                    for r in fdf.itertuples(index=False)
                ],
            )

            oidf = make_synthetic_oi_metrics_df(
                n_rows=min(48, n_1h_bars),
                start_ms=start_ms,
                frame="1h",
                base_price=base_px,
                include_ls_ratios=False,
                seed=200 + sym_idx,
            )
            lag = FRAME_MS["5m"]
            conn.executemany(
                "INSERT INTO oi VALUES (?,?,?,?,?,?)",
                [
                    (
                        sym,
                        int(
                            datetime.strptime(r.create_time, "%Y-%m-%d %H:%M:%S")
                            .replace(tzinfo=UTC)
                            .timestamp()
                            * 1000
                        ),
                        int(
                            datetime.strptime(r.create_time, "%Y-%m-%d %H:%M:%S")
                            .replace(tzinfo=UTC)
                            .timestamp()
                            * 1000
                        )
                        + lag,
                        _fmt_dec(r.sum_open_interest, 4),
                        _fmt_dec(r.sum_open_interest_value, 2),
                        MODELED_CONSERVATIVE_LAG,
                    )
                    for r in oidf.itertuples(index=False)
                ],
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


@dataclass(frozen=True, slots=True)
class SyntheticBundle:
    """Materialized synthetic multi-backend fixture bundle (SQLite + Hive Parquet + manifest)."""

    root: Path
    sqlite_path: Path
    parquet_root: Path
    manifest_path: Path
    catalog: DataCatalog


def materialize_synthetic_bundle(root: Path, *, n_1h_bars: int = 80) -> SyntheticBundle:
    """Write a complete deterministic synthetic fixture spanning SQLite + Parquet + DATA-01 manifest."""
    root.mkdir(parents=True, exist_ok=True)
    sqlite_path = write_synthetic_dev_sqlite(
        root / "dev_research.sqlite",
        symbols=("BTCUSDT", "ETHUSDT"),
        n_1h_bars=n_1h_bars,
    )
    parquet_root = root / "parquet_lake"
    entries: list[InventoryEntry] = []

    def _write_pq(part: PartitionKey, df: pd.DataFrame) -> Path:
        out_dir = (
            parquet_root
            / f"venue={part.venue}"
            / f"market_type={part.market_type}"
            / f"symbol={part.symbol}"
            / f"dataset={part.dataset}"
            / f"frame={part.frame}"
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / "part-000.parquet"
        pq.write_table(pa.Table.from_pandas(df, preserve_index=False), out_file)
        entries.append(InventoryEntry(partition=part, backend="parquet", locator=str(out_file)))
        return out_file

    for sym_idx, sym in enumerate(("BTCUSDT", "ETHUSDT")):
        base_px = 50_000.0 if sym == "BTCUSDT" else 3_000.0
        seed = 300 + sym_idx * 17
        # Perp & Spot klines (1h + 4h)
        _write_pq(
            PartitionKey("binance", "perp", sym, "klines", "1h"),
            make_synthetic_klines_df(n_bars=n_1h_bars, frame="1h", base_price=base_px, seed=seed),
        )
        _write_pq(
            PartitionKey("binance", "perp", sym, "klines", "4h"),
            make_synthetic_klines_df(
                n_bars=max(20, n_1h_bars // 4), frame="4h", base_price=base_px, seed=seed + 1
            ),
        )
        _write_pq(
            PartitionKey("binance", "spot", sym, "klines", "1h"),
            make_synthetic_klines_df(
                n_bars=n_1h_bars, frame="1h", base_price=base_px, basis_bps=-4.0, seed=seed
            ),
        )
        # Mark / Index / Premium klines (1h)
        _write_pq(
            PartitionKey("binance", "perp", sym, "mark_klines", "1h"),
            make_synthetic_klines_df(
                n_bars=n_1h_bars,
                frame="1h",
                base_price=base_px,
                basis_bps=1.5,
                seed=seed,
                include_microstructure=False,
            ),
        )
        _write_pq(
            PartitionKey("binance", "perp", sym, "index_klines", "1h"),
            make_synthetic_klines_df(
                n_bars=n_1h_bars,
                frame="1h",
                base_price=base_px,
                basis_bps=-1.0,
                seed=seed,
                include_microstructure=False,
            ),
        )
        _write_pq(
            PartitionKey("binance", "perp", sym, "premium_klines", "1h"),
            make_synthetic_premium_klines_df(n_bars=n_1h_bars, frame="1h", seed=seed + 2),
        )
        # Funding (with 8h -> 4h transition)
        _write_pq(
            PartitionKey("binance", "perp", sym, "funding", "settlement"),
            make_synthetic_funding_df(n_8h=6, n_4h=8, base_mark_price=base_px),
        )
        # OI + same-file Long/Short ratios
        _write_pq(
            PartitionKey("binance", "perp", sym, "oi_metrics", "1h"),
            make_synthetic_oi_metrics_df(
                n_rows=n_1h_bars,
                frame="1h",
                base_price=base_px,
                include_ls_ratios=True,
                inject_out_of_order=(sym == "ETHUSDT"),
                seed=seed + 3,
            ),
        )

    catalog = DataCatalog(entries)
    manifest_path = root / "data01_inventory_manifest.json"
    manifest_path.write_text(json.dumps(catalog.to_manifest(), indent=2), encoding="utf-8")
    return SyntheticBundle(
        root=root,
        sqlite_path=sqlite_path,
        parquet_root=parquet_root,
        manifest_path=manifest_path,
        catalog=catalog,
    )
