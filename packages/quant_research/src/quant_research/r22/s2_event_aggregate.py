"""R22 S2-C derived 1s event summaries, bar reconciliation, and selective pilot readers.

Strictly non-outcome, pre-cutoff DEV ([2021-12-01, 2026-05-01) UTC) market-event
aggregation and reconciliation utilities. Produces descriptive 1-second transaction
summaries (volume, quote volume, OHLC, VWAP, trade/agg counts, aggressor-side splits)
with zero strategy labels, forward returns, P&L, or quote/book reconstructions.

Archive timestamps represent exchange matching event times as recorded in historical
archives; exchange broadcast/publication and receiver receipt latencies are NOT observed.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .._common import DAY, ResearchError, timestamp
from ..ml_data.contracts import FRAME_MS, normalize_frame, normalize_market_type, normalize_symbol
from .market import (
    DEV_CUTOFF_MS,
    DEV_START_MS,
    enforce_dev_window,
    project_data03_stream,
    validate_partition_path,
)

SECOND_MS: int = 1_000
SECOND_US: int = 1_000_000

_FORBIDDEN_OUTCOME_SUBSTRINGS = (
    "forward_",
    "future_",
    "target_",
    "label",
    "pnl",
    "net_r",
    "outcome",
    "return",
    "ret_",
    "policy_",
    "signal_",
    "alpha_",
    "sharpe",
)

AGG_1S_COLUMNS: tuple[str, ...] = (
    "bucket_open_ms",
    "bucket_close_ms",
    "first_event_time_us",
    "last_event_time_us",
    "first_agg_trade_id",
    "last_agg_trade_id",
    "agg_event_count",
    "trade_count",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "vwap",
    "taker_buy_agg_count",
    "taker_sell_agg_count",
    "taker_buy_trade_count",
    "taker_sell_trade_count",
    "taker_buy_volume",
    "taker_sell_volume",
    "taker_buy_quote_volume",
    "taker_sell_quote_volume",
    "signed_volume",
    "signed_quote_volume",
    "max_single_agg_qty",
    "max_single_agg_quote",
)

AGG_1S_SCHEMA: pa.Schema = pa.schema(
    [
        pa.field("bucket_open_ms", pa.int64(), nullable=False),
        pa.field("bucket_close_ms", pa.int64(), nullable=False),
        pa.field("first_event_time_us", pa.int64(), nullable=False),
        pa.field("last_event_time_us", pa.int64(), nullable=False),
        pa.field("first_agg_trade_id", pa.int64(), nullable=False),
        pa.field("last_agg_trade_id", pa.int64(), nullable=False),
        pa.field("agg_event_count", pa.int64(), nullable=False),
        pa.field("trade_count", pa.int64(), nullable=False),
        pa.field("open", pa.float64(), nullable=False),
        pa.field("high", pa.float64(), nullable=False),
        pa.field("low", pa.float64(), nullable=False),
        pa.field("close", pa.float64(), nullable=False),
        pa.field("volume", pa.float64(), nullable=False),
        pa.field("quote_volume", pa.float64(), nullable=False),
        pa.field("vwap", pa.float64(), nullable=True),
        pa.field("taker_buy_agg_count", pa.int64(), nullable=False),
        pa.field("taker_sell_agg_count", pa.int64(), nullable=False),
        pa.field("taker_buy_trade_count", pa.int64(), nullable=False),
        pa.field("taker_sell_trade_count", pa.int64(), nullable=False),
        pa.field("taker_buy_volume", pa.float64(), nullable=False),
        pa.field("taker_sell_volume", pa.float64(), nullable=False),
        pa.field("taker_buy_quote_volume", pa.float64(), nullable=False),
        pa.field("taker_sell_quote_volume", pa.float64(), nullable=False),
        pa.field("signed_volume", pa.float64(), nullable=False),
        pa.field("signed_quote_volume", pa.float64(), nullable=False),
        pa.field("max_single_agg_qty", pa.float64(), nullable=False),
        pa.field("max_single_agg_quote", pa.float64(), nullable=False),
    ]
)

_PARTIAL_SEQ_COLUMNS = ("_first_seq", "_last_seq")


def validate_non_outcome_columns(columns: Sequence[str] | None) -> None:
    """Reject strategy outcome, return, label, or policy columns fail-closed."""
    if not columns:
        return
    for col in columns:
        low = str(col).strip().casefold()
        if any(tok in low for tok in _FORBIDDEN_OUTCOME_SUBSTRINGS):
            raise ResearchError(
                f"Forbidden outcome/return/label column {col!r} in S2-C event data pilot"
            )


def _empty_1s_frame(*, include_seq: bool = False) -> pd.DataFrame:
    cols: dict[str, pd.Series] = {}
    for field in AGG_1S_SCHEMA:
        dtype = "int64" if pa.types.is_integer(field.type) else "float64"
        cols[field.name] = pd.Series(dtype=dtype)
    if include_seq:
        cols["_first_seq"] = pd.Series(dtype="int64")
        cols["_last_seq"] = pd.Series(dtype="int64")
    return pd.DataFrame(cols)


def aggregate_events_to_1s(
    events: pd.DataFrame,
    *,
    seq_offset: int = 0,
    include_seq: bool = False,
) -> pd.DataFrame:
    """Aggregate normalized aggTrade events into active-only half-open UTC 1s summaries.

    Time semantics:
      - Bucket is ``[bucket_open_ms, bucket_close_ms)`` where
        ``bucket_open_ms = (event_time_us // 1_000_000) * 1_000`` and
        ``bucket_close_ms = bucket_open_ms + 1_000``.
      - Inactive seconds (zero trades) are omitted (sparse active-seconds grid; never
        forward-filled).
      - ``open`` / ``close`` follow input archive sequence order (``seq``), not arbitrary
        hash order.

    Side / aggressor semantics (Binance convention):
      - ``is_buyer_maker == False`` (``aggressor_side == +1``) -> buyer-initiated (taker buy).
      - ``is_buyer_maker == True`` (``aggressor_side == -1``) -> seller-initiated (taker sell).
    """
    validate_non_outcome_columns(list(events.columns))
    if events.empty:
        return _empty_1s_frame(include_seq=include_seq)

    required = {
        "agg_trade_id",
        "first_trade_id",
        "last_trade_id",
        "event_time_us",
        "price",
        "quantity",
        "is_buyer_maker",
    }
    missing = sorted(required - set(events.columns))
    if missing:
        raise ResearchError(f"Missing required event columns for 1s aggregation: {missing}")

    n = len(events)
    event_time_us = events["event_time_us"].to_numpy(dtype="int64", copy=False)
    bucket_open_ms = (event_time_us // SECOND_US) * SECOND_MS
    agg_id = events["agg_trade_id"].to_numpy(dtype="int64", copy=False)
    first_tid = events["first_trade_id"].to_numpy(dtype="int64", copy=False)
    last_tid = events["last_trade_id"].to_numpy(dtype="int64", copy=False)
    trade_cnt = last_tid - first_tid + 1
    if (trade_cnt < 1).any():
        raise ResearchError("Invalid trade ID span: last_trade_id < first_trade_id")

    price = events["price"].to_numpy(dtype="float64", copy=False)
    qty = events["quantity"].to_numpy(dtype="float64", copy=False)
    quote_qty = price * qty
    is_buyer_maker = events["is_buyer_maker"].to_numpy(dtype=bool, copy=False)
    is_taker_buy = ~is_buyer_maker

    buy_agg = is_taker_buy.astype("int64")
    sell_agg = is_buyer_maker.astype("int64")
    buy_trades = np.where(is_taker_buy, trade_cnt, 0)
    sell_trades = np.where(is_buyer_maker, trade_cnt, 0)
    buy_vol = np.where(is_taker_buy, qty, 0.0)
    sell_vol = np.where(is_buyer_maker, qty, 0.0)
    buy_quote = np.where(is_taker_buy, quote_qty, 0.0)
    sell_quote = np.where(is_buyer_maker, quote_qty, 0.0)
    seq = np.arange(seq_offset, seq_offset + n, dtype="int64")

    work = pd.DataFrame(
        {
            "bucket_open_ms": bucket_open_ms,
            "event_time_us": event_time_us,
            "agg_trade_id": agg_id,
            "trade_count": trade_cnt,
            "price": price,
            "quantity": qty,
            "quote_qty": quote_qty,
            "buy_agg": buy_agg,
            "sell_agg": sell_agg,
            "buy_trades": buy_trades,
            "sell_trades": sell_trades,
            "buy_vol": buy_vol,
            "sell_vol": sell_vol,
            "buy_quote": buy_quote,
            "sell_quote": sell_quote,
            "seq": seq,
        }
    )

    grp = work.groupby("bucket_open_ms", sort=True)
    agg = grp.agg(
        first_event_time_us=("event_time_us", "first"),
        last_event_time_us=("event_time_us", "last"),
        first_agg_trade_id=("agg_trade_id", "first"),
        last_agg_trade_id=("agg_trade_id", "last"),
        agg_event_count=("agg_trade_id", "size"),
        trade_count=("trade_count", "sum"),
        open=("price", "first"),
        high=("price", "max"),
        low=("price", "min"),
        close=("price", "last"),
        volume=("quantity", "sum"),
        quote_volume=("quote_qty", "sum"),
        taker_buy_agg_count=("buy_agg", "sum"),
        taker_sell_agg_count=("sell_agg", "sum"),
        taker_buy_trade_count=("buy_trades", "sum"),
        taker_sell_trade_count=("sell_trades", "sum"),
        taker_buy_volume=("buy_vol", "sum"),
        taker_sell_volume=("sell_vol", "sum"),
        taker_buy_quote_volume=("buy_quote", "sum"),
        taker_sell_quote_volume=("sell_quote", "sum"),
        max_single_agg_qty=("quantity", "max"),
        max_single_agg_quote=("quote_qty", "max"),
        _first_seq=("seq", "first"),
        _last_seq=("seq", "last"),
    ).reset_index()

    agg["bucket_close_ms"] = agg["bucket_open_ms"] + SECOND_MS
    vol_arr = agg["volume"].to_numpy(dtype="float64", copy=False)
    qvol_arr = agg["quote_volume"].to_numpy(dtype="float64", copy=False)
    agg["vwap"] = np.where(vol_arr > 0.0, qvol_arr / np.where(vol_arr > 0.0, vol_arr, 1.0), np.nan)
    agg["signed_volume"] = agg["taker_buy_volume"] - agg["taker_sell_volume"]
    agg["signed_quote_volume"] = agg["taker_buy_quote_volume"] - agg["taker_sell_quote_volume"]

    out_cols = list(AGG_1S_COLUMNS) + (list(_PARTIAL_SEQ_COLUMNS) if include_seq else [])
    return agg[out_cols].reset_index(drop=True)


def merge_1s_partials(partials: Sequence[pd.DataFrame]) -> pd.DataFrame:
    """Merge chunk-level 1s partial DataFrames into exact full-day 1s summaries.

    Preserves exact archive-order ``open``/``close``/``first_*``/``last_*`` even when a
    1-second bucket spans chunk boundaries or has minor timestamp regression.
    """
    non_empty = [df for df in partials if not df.empty]
    if not non_empty:
        return _empty_1s_frame(include_seq=False)

    if len(non_empty) == 1:
        df = non_empty[0].sort_values("bucket_open_ms", kind="mergesort").reset_index(drop=True)
        return df[list(AGG_1S_COLUMNS)].copy()

    combined = pd.concat(non_empty, ignore_index=True)
    has_seq = "_first_seq" in combined.columns and "_last_seq" in combined.columns

    # Fast path if no bucket_open_ms appears in multiple partials.
    if not combined["bucket_open_ms"].duplicated().any():
        df = combined.sort_values("bucket_open_ms", kind="mergesort").reset_index(drop=True)
        return df[list(AGG_1S_COLUMNS)].copy()

    if has_seq:
        first_sorted = combined.sort_values(
            ["bucket_open_ms", "_first_seq"], kind="mergesort"
        ).drop_duplicates(subset=["bucket_open_ms"], keep="first")
        last_sorted = combined.sort_values(
            ["bucket_open_ms", "_last_seq"], kind="mergesort"
        ).drop_duplicates(subset=["bucket_open_ms"], keep="last")
    else:
        first_sorted = combined.sort_values(
            ["bucket_open_ms", "first_agg_trade_id"], kind="mergesort"
        ).drop_duplicates(subset=["bucket_open_ms"], keep="first")
        last_sorted = combined.sort_values(
            ["bucket_open_ms", "last_agg_trade_id"], kind="mergesort"
        ).drop_duplicates(subset=["bucket_open_ms"], keep="last")

    grp = combined.groupby("bucket_open_ms", sort=True)
    merged = grp.agg(
        agg_event_count=("agg_event_count", "sum"),
        trade_count=("trade_count", "sum"),
        high=("high", "max"),
        low=("low", "min"),
        volume=("volume", "sum"),
        quote_volume=("quote_volume", "sum"),
        taker_buy_agg_count=("taker_buy_agg_count", "sum"),
        taker_sell_agg_count=("taker_sell_agg_count", "sum"),
        taker_buy_trade_count=("taker_buy_trade_count", "sum"),
        taker_sell_trade_count=("taker_sell_trade_count", "sum"),
        taker_buy_volume=("taker_buy_volume", "sum"),
        taker_sell_volume=("taker_sell_volume", "sum"),
        taker_buy_quote_volume=("taker_buy_quote_volume", "sum"),
        taker_sell_quote_volume=("taker_sell_quote_volume", "sum"),
        max_single_agg_qty=("max_single_agg_qty", "max"),
        max_single_agg_quote=("max_single_agg_quote", "max"),
    ).reset_index()

    first_sorted = first_sorted.sort_values("bucket_open_ms", kind="mergesort").reset_index(
        drop=True
    )
    last_sorted = last_sorted.sort_values("bucket_open_ms", kind="mergesort").reset_index(drop=True)

    merged["bucket_close_ms"] = merged["bucket_open_ms"] + SECOND_MS
    merged["first_event_time_us"] = first_sorted["first_event_time_us"].to_numpy(dtype="int64")
    merged["first_agg_trade_id"] = first_sorted["first_agg_trade_id"].to_numpy(dtype="int64")
    merged["open"] = first_sorted["open"].to_numpy(dtype="float64")
    merged["last_event_time_us"] = last_sorted["last_event_time_us"].to_numpy(dtype="int64")
    merged["last_agg_trade_id"] = last_sorted["last_agg_trade_id"].to_numpy(dtype="int64")
    merged["close"] = last_sorted["close"].to_numpy(dtype="float64")

    vol_arr = merged["volume"].to_numpy(dtype="float64", copy=False)
    qvol_arr = merged["quote_volume"].to_numpy(dtype="float64", copy=False)
    merged["vwap"] = np.where(
        vol_arr > 0.0, qvol_arr / np.where(vol_arr > 0.0, vol_arr, 1.0), np.nan
    )
    merged["signed_volume"] = merged["taker_buy_volume"] - merged["taker_sell_volume"]
    merged["signed_quote_volume"] = (
        merged["taker_buy_quote_volume"] - merged["taker_sell_quote_volume"]
    )
    return merged[list(AGG_1S_COLUMNS)].reset_index(drop=True)


def rollup_1s_to_bars(df_1s: pd.DataFrame, *, frame: str = "5m") -> pd.DataFrame:
    """Roll up active-only 1s summaries to canonical half-open bars (1m, 5m, 15m, 1h, 1d)."""
    norm_frame = normalize_frame(frame)
    width_ms = FRAME_MS.get(norm_frame)
    if width_ms is None:
        raise ResearchError(f"Unsupported rollup frame: {frame!r}")

    out_cols = [
        "open_ms",
        "close_ms",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "trade_count",
        "taker_buy_volume",
        "taker_sell_volume",
        "taker_buy_quote_volume",
        "taker_sell_quote_volume",
        "agg_event_count",
        "active_seconds",
    ]
    if df_1s.empty:
        return pd.DataFrame({c: pd.Series(dtype="float64") for c in out_cols})

    need_cols = [
        "bucket_open_ms",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "trade_count",
        "taker_buy_volume",
        "taker_sell_volume",
        "taker_buy_quote_volume",
        "taker_sell_quote_volume",
        "agg_event_count",
    ]
    sub = df_1s[need_cols]
    if not sub["bucket_open_ms"].is_monotonic_increasing:
        sub = sub.sort_values("bucket_open_ms", kind="mergesort")
    open_ms_key = (sub["bucket_open_ms"].to_numpy(dtype="int64", copy=False) // width_ms) * width_ms
    grp = sub.groupby(open_ms_key, sort=True)
    bars = grp.agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        quote_volume=("quote_volume", "sum"),
        trade_count=("trade_count", "sum"),
        taker_buy_volume=("taker_buy_volume", "sum"),
        taker_sell_volume=("taker_sell_volume", "sum"),
        taker_buy_quote_volume=("taker_buy_quote_volume", "sum"),
        taker_sell_quote_volume=("taker_sell_quote_volume", "sum"),
        agg_event_count=("agg_event_count", "sum"),
        active_seconds=("bucket_open_ms", "size"),
    ).reset_index()
    bars = bars.rename(columns={"index": "open_ms", "level_0": "open_ms"})
    if "open_ms" not in bars.columns:
        bars = bars.rename(columns={bars.columns[0]: "open_ms"})
    bars["close_ms"] = bars["open_ms"] + width_ms
    return bars[out_cols].reset_index(drop=True)


@dataclass(frozen=True, slots=True)
class BarReconciliationSummary:
    """Reproducible comparison between rolled-up aggTrades 1s summaries and pinned klines."""

    symbol: str
    market_type: str
    frame: str
    start_ms: int
    end_ms: int
    kline_bar_count: int
    agg_bar_count: int
    matched_bar_count: int
    only_in_klines_count: int
    only_in_agg_count: int
    kline_total_volume: float
    agg_total_volume: float
    total_volume_rel_diff: float
    kline_total_quote_volume: float
    agg_total_quote_volume: float
    total_quote_volume_rel_diff: float
    kline_total_taker_buy_volume: float
    agg_total_taker_buy_volume: float
    total_taker_buy_volume_rel_diff: float
    kline_total_taker_buy_quote_volume: float
    agg_total_taker_buy_quote_volume: float
    total_taker_buy_quote_volume_rel_diff: float
    kline_total_trade_count: int
    agg_total_trade_count: int
    total_trade_count_diff: int
    total_trade_count_rel_diff: float
    max_bar_volume_rel_diff: float
    p99_bar_volume_rel_diff: float
    max_bar_taker_buy_vol_rel_diff: float
    max_bar_trade_count_abs_diff: int
    exact_trade_count_bar_match_pct: float
    max_ohlc_abs_diff: float
    ohlc_exact_match_bar_pct: float
    top_discrepancy_examples: tuple[Mapping[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "market_type": self.market_type,
            "frame": self.frame,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "kline_bar_count": self.kline_bar_count,
            "agg_bar_count": self.agg_bar_count,
            "matched_bar_count": self.matched_bar_count,
            "only_in_klines_count": self.only_in_klines_count,
            "only_in_agg_count": self.only_in_agg_count,
            "kline_total_volume": round(self.kline_total_volume, 8),
            "agg_total_volume": round(self.agg_total_volume, 8),
            "total_volume_rel_diff": self.total_volume_rel_diff,
            "kline_total_quote_volume": round(self.kline_total_quote_volume, 6),
            "agg_total_quote_volume": round(self.agg_total_quote_volume, 6),
            "total_quote_volume_rel_diff": self.total_quote_volume_rel_diff,
            "kline_total_taker_buy_volume": round(self.kline_total_taker_buy_volume, 8),
            "agg_total_taker_buy_volume": round(self.agg_total_taker_buy_volume, 8),
            "total_taker_buy_volume_rel_diff": self.total_taker_buy_volume_rel_diff,
            "kline_total_taker_buy_quote_volume": round(self.kline_total_taker_buy_quote_volume, 6),
            "agg_total_taker_buy_quote_volume": round(self.agg_total_taker_buy_quote_volume, 6),
            "total_taker_buy_quote_volume_rel_diff": self.total_taker_buy_quote_volume_rel_diff,
            "kline_total_trade_count": self.kline_total_trade_count,
            "agg_total_trade_count": self.agg_total_trade_count,
            "total_trade_count_diff": self.total_trade_count_diff,
            "total_trade_count_rel_diff": self.total_trade_count_rel_diff,
            "max_bar_volume_rel_diff": self.max_bar_volume_rel_diff,
            "p99_bar_volume_rel_diff": self.p99_bar_volume_rel_diff,
            "max_bar_taker_buy_vol_rel_diff": self.max_bar_taker_buy_vol_rel_diff,
            "max_bar_trade_count_abs_diff": self.max_bar_trade_count_abs_diff,
            "exact_trade_count_bar_match_pct": round(self.exact_trade_count_bar_match_pct, 4),
            "max_ohlc_abs_diff": self.max_ohlc_abs_diff,
            "ohlc_exact_match_bar_pct": round(self.ohlc_exact_match_bar_pct, 4),
            "top_discrepancy_examples": [dict(x) for x in self.top_discrepancy_examples],
        }


def _safe_rel_diff(a: float, b: float) -> float:
    denom = max(abs(b), abs(a))
    if denom == 0.0:
        return 0.0
    return float(abs(a - b) / denom)


def _ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def reconcile_bars(
    agg_bars: pd.DataFrame,
    kline_bars: pd.DataFrame,
    *,
    symbol: str,
    market_type: str,
    frame: str,
    start_ms: int,
    end_ms: int,
    top_n_examples: int = 10,
) -> BarReconciliationSummary:
    """Reconcile aggTrades-derived bars against reference klines on matched open_ms."""
    sym = normalize_symbol(symbol)
    mkt = normalize_market_type(market_type)
    norm_frame = normalize_frame(frame)

    k_df = kline_bars.copy()
    a_df = agg_bars.copy()
    if not k_df.empty:
        k_df["open_ms"] = k_df["open_ms"].astype("int64")
    if not a_df.empty:
        a_df["open_ms"] = a_df["open_ms"].astype("int64")

    k_set = set(k_df["open_ms"].tolist()) if not k_df.empty else set()
    a_set = set(a_df["open_ms"].tolist()) if not a_df.empty else set()
    only_k = k_set - a_set
    only_a = a_set - k_set

    joined = pd.merge(
        k_df,
        a_df,
        on="open_ms",
        how="inner",
        suffixes=("_k", "_a"),
    ).sort_values("open_ms", kind="mergesort")

    k_vol_tot = float(k_df["volume"].sum()) if not k_df.empty else 0.0
    a_vol_tot = float(a_df["volume"].sum()) if not a_df.empty else 0.0
    k_qvol_tot = float(k_df["quote_volume"].sum()) if not k_df.empty else 0.0
    a_qvol_tot = float(a_df["quote_volume"].sum()) if not a_df.empty else 0.0
    k_tbv_tot = float(k_df["taker_buy_volume"].sum()) if not k_df.empty else 0.0
    a_tbv_tot = float(a_df["taker_buy_volume"].sum()) if not a_df.empty else 0.0
    k_tbqv_tot = float(k_df["taker_buy_quote_volume"].sum()) if not k_df.empty else 0.0
    a_tbqv_tot = float(a_df["taker_buy_quote_volume"].sum()) if not a_df.empty else 0.0
    k_tc_tot = int(k_df["trade_count"].sum()) if not k_df.empty else 0
    a_tc_tot = int(a_df["trade_count"].sum()) if not a_df.empty else 0

    if joined.empty:
        return BarReconciliationSummary(
            symbol=sym,
            market_type=mkt,
            frame=norm_frame,
            start_ms=start_ms,
            end_ms=end_ms,
            kline_bar_count=len(k_df),
            agg_bar_count=len(a_df),
            matched_bar_count=0,
            only_in_klines_count=len(only_k),
            only_in_agg_count=len(only_a),
            kline_total_volume=k_vol_tot,
            agg_total_volume=a_vol_tot,
            total_volume_rel_diff=_safe_rel_diff(a_vol_tot, k_vol_tot),
            kline_total_quote_volume=k_qvol_tot,
            agg_total_quote_volume=a_qvol_tot,
            total_quote_volume_rel_diff=_safe_rel_diff(a_qvol_tot, k_qvol_tot),
            kline_total_taker_buy_volume=k_tbv_tot,
            agg_total_taker_buy_volume=a_tbv_tot,
            total_taker_buy_volume_rel_diff=_safe_rel_diff(a_tbv_tot, k_tbv_tot),
            kline_total_taker_buy_quote_volume=k_tbqv_tot,
            agg_total_taker_buy_quote_volume=a_tbqv_tot,
            total_taker_buy_quote_volume_rel_diff=_safe_rel_diff(a_tbqv_tot, k_tbqv_tot),
            kline_total_trade_count=k_tc_tot,
            agg_total_trade_count=a_tc_tot,
            total_trade_count_diff=a_tc_tot - k_tc_tot,
            total_trade_count_rel_diff=_safe_rel_diff(float(a_tc_tot), float(k_tc_tot)),
            max_bar_volume_rel_diff=0.0,
            p99_bar_volume_rel_diff=0.0,
            max_bar_taker_buy_vol_rel_diff=0.0,
            max_bar_trade_count_abs_diff=0,
            exact_trade_count_bar_match_pct=0.0,
            max_ohlc_abs_diff=0.0,
            ohlc_exact_match_bar_pct=0.0,
            top_discrepancy_examples=(),
        )

    vol_k = joined["volume_k"].to_numpy(dtype="float64", copy=False)
    vol_a = joined["volume_a"].to_numpy(dtype="float64", copy=False)
    vol_denom = np.maximum(np.abs(vol_k), np.abs(vol_a))
    vol_rel = np.where(
        vol_denom > 0.0, np.abs(vol_a - vol_k) / np.where(vol_denom > 0.0, vol_denom, 1.0), 0.0
    )

    tbv_k = joined["taker_buy_volume_k"].to_numpy(dtype="float64", copy=False)
    tbv_a = joined["taker_buy_volume_a"].to_numpy(dtype="float64", copy=False)
    tbv_denom = np.maximum(np.abs(tbv_k), np.abs(tbv_a))
    tbv_rel = np.where(
        tbv_denom > 0.0, np.abs(tbv_a - tbv_k) / np.where(tbv_denom > 0.0, tbv_denom, 1.0), 0.0
    )

    tc_k = joined["trade_count_k"].to_numpy(dtype="int64", copy=False)
    tc_a = joined["trade_count_a"].to_numpy(dtype="int64", copy=False)
    tc_diff = tc_a - tc_k
    tc_abs = np.abs(tc_diff)

    ohlc_diffs = np.column_stack(
        [
            np.abs(
                joined[f"{c}_a"].to_numpy(dtype="float64")
                - joined[f"{c}_k"].to_numpy(dtype="float64")
            )
            for c in ("open", "high", "low", "close")
        ]
    )
    bar_ohlc_max = ohlc_diffs.max(axis=1)
    ohlc_exact_pct = float((bar_ohlc_max <= 1e-9).mean() * 100.0)
    tc_exact_pct = float((tc_abs == 0).mean() * 100.0)

    # Identify top discrepancy examples by absolute trade_count diff then volume rel diff.
    nonzero_mask = (tc_abs > 0) | (vol_rel > 1e-9) | (bar_ohlc_max > 1e-9)
    examples: list[dict[str, Any]] = []
    if nonzero_mask.any() and top_n_examples > 0:
        cand_idx = np.flatnonzero(nonzero_mask)
        order = sorted(
            cand_idx.tolist(),
            key=lambda i: (float(vol_rel[i]), int(tc_abs[i]), float(bar_ohlc_max[i])),
            reverse=True,
        )[:top_n_examples]
        open_ms_arr = joined["open_ms"].to_numpy(dtype="int64", copy=False)
        for i in order:
            examples.append(
                {
                    "open_ms": int(open_ms_arr[i]),
                    "open_utc": _ms_to_iso(int(open_ms_arr[i])),
                    "kline_volume": round(float(vol_k[i]), 8),
                    "agg_volume": round(float(vol_a[i]), 8),
                    "volume_rel_diff": float(vol_rel[i]),
                    "kline_trade_count": int(tc_k[i]),
                    "agg_trade_count": int(tc_a[i]),
                    "trade_count_diff": int(tc_diff[i]),
                    "max_ohlc_abs_diff": round(float(bar_ohlc_max[i]), 8),
                }
            )

    return BarReconciliationSummary(
        symbol=sym,
        market_type=mkt,
        frame=norm_frame,
        start_ms=start_ms,
        end_ms=end_ms,
        kline_bar_count=len(k_df),
        agg_bar_count=len(a_df),
        matched_bar_count=len(joined),
        only_in_klines_count=len(only_k),
        only_in_agg_count=len(only_a),
        kline_total_volume=k_vol_tot,
        agg_total_volume=a_vol_tot,
        total_volume_rel_diff=_safe_rel_diff(a_vol_tot, k_vol_tot),
        kline_total_quote_volume=k_qvol_tot,
        agg_total_quote_volume=a_qvol_tot,
        total_quote_volume_rel_diff=_safe_rel_diff(a_qvol_tot, k_qvol_tot),
        kline_total_taker_buy_volume=k_tbv_tot,
        agg_total_taker_buy_volume=a_tbv_tot,
        total_taker_buy_volume_rel_diff=_safe_rel_diff(a_tbv_tot, k_tbv_tot),
        kline_total_taker_buy_quote_volume=k_tbqv_tot,
        agg_total_taker_buy_quote_volume=a_tbqv_tot,
        total_taker_buy_quote_volume_rel_diff=_safe_rel_diff(a_tbqv_tot, k_tbqv_tot),
        kline_total_trade_count=k_tc_tot,
        agg_total_trade_count=a_tc_tot,
        total_trade_count_diff=a_tc_tot - k_tc_tot,
        total_trade_count_rel_diff=_safe_rel_diff(float(a_tc_tot), float(k_tc_tot)),
        max_bar_volume_rel_diff=float(vol_rel.max()),
        p99_bar_volume_rel_diff=float(np.quantile(vol_rel, 0.99)),
        max_bar_taker_buy_vol_rel_diff=float(tbv_rel.max()),
        max_bar_trade_count_abs_diff=int(tc_abs.max()),
        exact_trade_count_bar_match_pct=tc_exact_pct,
        max_ohlc_abs_diff=float(bar_ohlc_max.max()),
        ohlc_exact_match_bar_pct=ohlc_exact_pct,
        top_discrepancy_examples=tuple(examples),
    )


def reconcile_1s_against_data03_klines(
    df_1s: pd.DataFrame,
    *,
    inventory_manifest: Path | str,
    symbol: str,
    market_type: str,
    frame: str = "5m",
    start_ms: int,
    end_ms: int,
    expected_manifest_sha256: str | None = None,
    top_n_examples: int = 10,
) -> BarReconciliationSummary:
    """Reconcile derived 1s summaries against pinned DATA-03 klines over [start_ms, end_ms)."""
    s, e = enforce_dev_window(start_ms, end_ms)
    norm_frame = normalize_frame(frame)
    width_ms = FRAME_MS[norm_frame]
    # Note: project_data03_stream filters on available_ms (close_ms) in [s, e).
    # For bars with open_ms in [s, e), their close_ms spans [s + width_ms, e + width_ms),
    # capped strictly at DEV_CUTOFF_MS.
    proj_end = min(e + width_ms, DEV_CUTOFF_MS)
    k_stream = project_data03_stream(
        inventory_manifest,
        symbol=symbol,
        dataset="klines",
        frame=norm_frame,
        market_type=market_type,
        start_ms=s,
        end_ms=proj_end,
        columns=(
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
            "trade_count",
            "taker_buy_volume",
            "taker_buy_quote_volume",
            "taker_sell_volume",
            "taker_sell_quote_volume",
        ),
        expected_manifest_sha256=expected_manifest_sha256,
    )
    k_df = k_stream.data
    if not k_df.empty:
        k_df = k_df.loc[(k_df["open_ms"] >= s) & (k_df["open_ms"] < e)].reset_index(drop=True)

    agg_bars = rollup_1s_to_bars(df_1s, frame=norm_frame)
    if not agg_bars.empty:
        agg_bars = agg_bars.loc[(agg_bars["open_ms"] >= s) & (agg_bars["open_ms"] < e)].reset_index(
            drop=True
        )

    return reconcile_bars(
        agg_bars,
        k_df,
        symbol=symbol,
        market_type=market_type,
        frame=norm_frame,
        start_ms=s,
        end_ms=e,
        top_n_examples=top_n_examples,
    )


@dataclass(frozen=True, slots=True)
class ReadTelemetry:
    """Measured selective-read resource and pruning telemetry over daily Parquet partitions."""

    kind: str
    start_ms: int
    end_ms: int
    columns_requested: tuple[str, ...] | None
    files_opened: int
    touched_file_bytes: int
    row_groups_total: int
    row_groups_read: int
    rows_returned: int
    wall_s: float
    cpu_s: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "columns_requested": list(self.columns_requested) if self.columns_requested else None,
            "files_opened": self.files_opened,
            "touched_file_bytes": self.touched_file_bytes,
            "row_groups_total": self.row_groups_total,
            "row_groups_read": self.row_groups_read,
            "rows_returned": self.rows_returned,
            "wall_s": round(self.wall_s, 6),
            "cpu_s": round(self.cpu_s, 6),
        }


def _iter_day_dates(start_ms: int, end_ms: int) -> list[str]:
    day_lo = start_ms // DAY
    day_hi = (end_ms - 1) // DAY
    return [
        datetime.fromtimestamp(d * (DAY // 1000), tz=UTC).strftime("%Y-%m-%d")
        for d in range(day_lo, day_hi + 1)
    ]


def _read_daily_partitioned(
    output_root: Path | str,
    *,
    kind: str,
    time_col: str,
    symbol: str,
    market_type: str,
    start_ms: int,
    end_ms: int,
    columns: Sequence[str] | None = None,
    enforce_dev: bool = True,
    dev_start_ms: int = DEV_START_MS,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> tuple[pd.DataFrame, ReadTelemetry]:
    if enforce_dev:
        s, e = enforce_dev_window(start_ms, end_ms, dev_start_ms=dev_start_ms, cutoff_ms=cutoff_ms)
    else:
        s, e = timestamp(start_ms), timestamp(end_ms)
        if s >= e:
            raise ResearchError(f"Invalid read window: start_ms ({s}) >= end_ms ({e})")

    validate_non_outcome_columns(columns)
    root = validate_partition_path(output_root, cutoff_ms=cutoff_ms)
    sym = normalize_symbol(symbol)
    mkt = normalize_market_type(market_type)

    base_dir = root / kind / f"market={mkt}" / f"symbol={sym}"
    dates = _iter_day_dates(s, e)
    req_cols = tuple(columns) if columns is not None else None
    read_cols: list[str] | None = None
    if req_cols is not None:
        read_cols = list(dict.fromkeys([*req_cols, time_col]))

    t_wall0 = time.monotonic()
    t_cpu0 = time.process_time()
    frames: list[pd.DataFrame] = []
    files_opened = 0
    touched_bytes = 0
    rg_total = 0
    rg_read = 0

    for d_str in dates:
        p = base_dir / f"date={d_str}" / "part-000.parquet"
        if not p.is_file():
            continue
        validate_partition_path(p, allowed_root=root, cutoff_ms=cutoff_ms)
        files_opened += 1
        touched_bytes += p.stat().st_size
        pf = pq.ParquetFile(p)
        meta = pf.metadata
        num_rg = meta.num_row_groups
        rg_total += num_rg

        # Locate time_col index for row-group min/max pruning.
        col_idx: int | None = None
        schema_names = pf.schema_arrow.names
        if time_col in schema_names:
            col_idx = schema_names.index(time_col)

        selected_rgs: list[int] = []
        for rg_i in range(num_rg):
            if col_idx is not None:
                stats = meta.row_group(rg_i).column(col_idx).statistics
                if (
                    stats is not None
                    and stats.has_min_max
                    and (int(stats.max) < s or int(stats.min) >= e)
                ):
                    continue
            selected_rgs.append(rg_i)

        if not selected_rgs:
            continue
        rg_read += len(selected_rgs)
        tbl = pf.read_row_groups(selected_rgs, columns=read_cols, use_threads=False)
        df = tbl.to_pandas()
        mask = (df[time_col] >= s) & (df[time_col] < e)
        if not mask.all():
            df = df.loc[mask]
        if req_cols is not None:
            df = df[list(req_cols)]
        if not df.empty:
            frames.append(df)

    result = (
        pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=req_cols or ())
    )
    wall_s = time.monotonic() - t_wall0
    cpu_s = time.process_time() - t_cpu0
    telemetry = ReadTelemetry(
        kind=kind,
        start_ms=s,
        end_ms=e,
        columns_requested=req_cols,
        files_opened=files_opened,
        touched_file_bytes=touched_bytes,
        row_groups_total=rg_total,
        row_groups_read=rg_read,
        rows_returned=len(result),
        wall_s=wall_s,
        cpu_s=cpu_s,
    )
    return result, telemetry


def read_pilot_events(
    output_root: Path | str,
    *,
    symbol: str,
    market_type: str,
    start_ms: int,
    end_ms: int,
    columns: Sequence[str] | None = None,
    enforce_dev: bool = True,
    dev_start_ms: int = DEV_START_MS,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> tuple[pd.DataFrame, ReadTelemetry]:
    """Selectively read daily partitioned pilot event Parquet with row-group pruning."""
    return _read_daily_partitioned(
        output_root,
        kind="events",
        time_col="event_time_ms",
        symbol=symbol,
        market_type=market_type,
        start_ms=start_ms,
        end_ms=end_ms,
        columns=columns,
        enforce_dev=enforce_dev,
        dev_start_ms=dev_start_ms,
        cutoff_ms=cutoff_ms,
    )


def read_pilot_1s(
    output_root: Path | str,
    *,
    symbol: str,
    market_type: str,
    start_ms: int,
    end_ms: int,
    columns: Sequence[str] | None = None,
    enforce_dev: bool = True,
    dev_start_ms: int = DEV_START_MS,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> tuple[pd.DataFrame, ReadTelemetry]:
    """Selectively read daily partitioned derived 1s Parquet with row-group pruning."""
    return _read_daily_partitioned(
        output_root,
        kind="agg_1s",
        time_col="bucket_open_ms",
        symbol=symbol,
        market_type=market_type,
        start_ms=start_ms,
        end_ms=end_ms,
        columns=columns,
        enforce_dev=enforce_dev,
        dev_start_ms=dev_start_ms,
        cutoff_ms=cutoff_ms,
    )


def analyze_funding_window_ordering(
    output_root: Path | str,
    *,
    symbol: str,
    funding_times_ms: Sequence[int],
    market_type: str = "perp",
    enforce_dev: bool = True,
) -> dict[str, Any]:
    """Non-outcome sequencing diagnostic around off-grid funding timestamps.

    Measures how many aggTrade events fall strictly before, at the exact millisecond of,
    or strictly after each funding settlement within its minute-0 ``[HH:00:00, HH:01:00)``
    window. Clearly separates observed millisecond ordering from unresolved same-ms
    or unobserved exchange-broadcast latency collisions.
    """
    total_settlements = 0
    off_grid_settlements = 0
    settlements_with_before_events = 0
    settlements_with_same_ms_events = 0
    settlements_with_after_events = 0
    total_same_ms_events = 0
    total_minute0_events = 0
    max_offset_ms = 0

    for ft_ms in funding_times_ms:
        ft = int(ft_ms)
        minute_open = (ft // 60_000) * 60_000
        minute_close = minute_open + 60_000
        offset = ft - minute_open
        max_offset_ms = max(max_offset_ms, offset)
        total_settlements += 1
        if offset > 0:
            off_grid_settlements += 1
        ev_df, _ = read_pilot_events(
            output_root,
            symbol=symbol,
            market_type=market_type,
            start_ms=minute_open,
            end_ms=minute_close,
            columns=("event_time_ms",),
            enforce_dev=enforce_dev,
        )
        if ev_df.empty:
            continue
        ts = ev_df["event_time_ms"].to_numpy(dtype="int64", copy=False)
        total_minute0_events += len(ts)
        n_before = int((ts < ft).sum())
        n_same = int((ts == ft).sum())
        n_after = int((ts > ft).sum())
        if n_before > 0:
            settlements_with_before_events += 1
        if n_same > 0:
            settlements_with_same_ms_events += 1
            total_same_ms_events += n_same
        if n_after > 0:
            settlements_with_after_events += 1

    same_ms_share = (
        round(total_same_ms_events / total_minute0_events, 6) if total_minute0_events > 0 else 0.0
    )
    return {
        "symbol": normalize_symbol(symbol),
        "market_type": normalize_market_type(market_type),
        "total_settlements_checked": total_settlements,
        "off_grid_settlements": off_grid_settlements,
        "max_funding_offset_ms": max_offset_ms,
        "settlements_with_events_strictly_before": settlements_with_before_events,
        "settlements_with_events_at_exact_same_ms": settlements_with_same_ms_events,
        "settlements_with_events_strictly_after": settlements_with_after_events,
        "total_minute0_events": total_minute0_events,
        "total_exact_same_ms_events": total_same_ms_events,
        "exact_same_ms_event_share": same_ms_share,
        "ordering_caveat": (
            "Observed archive event_time_ms narrows minute-0 sequencing relative to 1m bars, "
            "but exact-ms ties and unobserved exchange broadcast/receipt latencies remain "
            "unresolved and still require two-path sensitivity when protective triggers collide."
        ),
    }
