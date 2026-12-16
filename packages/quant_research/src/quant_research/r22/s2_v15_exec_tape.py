"""Read-only 5m DEV tape loader, exact Decimal 4H ATR(14) & channel builder, and synthetic tape fixtures.

Guarantees:
  - Strictly read-only access to DATA-03 Parquet and Round-1 H6 tape caches (never mutates Round-1 dirs).
  - Verifies DATA-03 inventory SHA-256 and strict DEV cutoff (< 2026-05-01T00:00:00Z).
  - Computes exact Decimal 4H OHLC, Wilder ATR_4H(14), and 12-bar 4H channel high/low on BOTH
    the regular 0h UTC grid (00/04/08/12/16/20 UTC) and the 2h-shifted grid (02/06/10/14/18/22 UTC),
    matching ``s2_mech_features`` to zero Decimal discrepancy on the 0h grid.
  - Precomputes non-anticipative per-bar capacity budgets (10% of prior completed 5m bar volume
    floored to asset lot, 0 on zero-volume exchange halt bars and bar 0).
"""

from __future__ import annotations

import hashlib
import json
from collections import namedtuple
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .._common import ZERO, D, ResearchError, exact
from ..records import LookaheadError
from .market import project_data03_stream
from .replay_adapter import quantize_lot_down
from .s2_h5_features import _wilder_atr_series
from .s2_v15_exec_contracts import (
    DATA03_INVENTORY_SHA256,
    DATA03_MANIFEST_PATH,
    DEV_CUTOFF_MS,
    DEV_START_MS,
    EVAL_START_MS,
    MECH_BASE_TERMS,
    MS_1H,
    MS_4H,
    MS_5M,
    READONLY_H6_EVIDENCE_DIR,
    SUPPORTED_ASSETS,
    V15_DEFAULT_CAPACITY_FRACTION,
)

_OHLC = ("open", "high", "low", "close")
_AtrBar = namedtuple("_AtrBar", ["high", "low", "close"])


@exact
def to_dec(val: float | int | Decimal) -> Decimal:
    """Convert numeric tape value cleanly to exact Decimal."""
    if isinstance(val, Decimal):
        return val
    return D(str(float(val)))


def _january_ms(year: int) -> int:
    return int(datetime(year, 1, 1, tzinfo=UTC).timestamp()) * 1000


def _readonly_h6_tape_path(asset: str, inventory_sha256: str) -> Path:
    params = [inventory_sha256, DEV_START_MS, DEV_CUTOFF_MS, MS_5M, "final-v1"]
    key = hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return READONLY_H6_EVIDENCE_DIR / "cache" / asset / f"tape-{key}.npz"


@dataclass(frozen=True)
class Tape5m:
    """Compact in-memory 5m market tape for one asset with precomputed mark-gap & capacity helpers."""

    asset: str
    time: np.ndarray  # int64[M], bar open_ms strictly increasing by MS_5M
    open: np.ndarray  # float64[M]
    high: np.ndarray  # float64[M]
    low: np.ndarray  # float64[M]
    close: np.ndarray  # float64[M]
    volume: np.ndarray  # float64[M]
    m_open: np.ndarray  # float64[M] (NaN on missing mark bar)
    m_high: np.ndarray  # float64[M]
    m_low: np.ndarray  # float64[M]
    m_close: np.ndarray  # float64[M]
    ft: np.ndarray  # int64[F], funding settlement timestamps (ms)
    f_rate: np.ndarray  # float64[F]
    f_interval_hours: np.ndarray  # float64[F]
    mark_valid: np.ndarray  # bool[M], True iff all 4 mark OHLC are finite
    mark_missing_prefix: np.ndarray  # int64[M+1], prefix count of missing-mark bars
    worst_long: np.ndarray  # float64[M], min(m_low_or_low, low) for O(1) maintenance bounds
    worst_short: np.ndarray  # float64[M], max(m_high_or_high, high) for O(1) maintenance bounds
    quality: str = "CERTIFIED_DEV_SCENARIO"
    source_tag: str = "DATA03-5m"

    def __post_init__(self) -> None:
        m = len(self.time)
        if m < 2:
            raise ResearchError("Tape5m requires at least 2 bars")
        if int(self.time[-1]) + MS_5M >= DEV_CUTOFF_MS:
            raise LookaheadError(
                f"Tape5m final bar close ({int(self.time[-1]) + MS_5M}) reaches Holdout cutoff"
            )
        if not np.all(np.diff(self.time) == MS_5M):
            raise ResearchError("Tape5m requires contiguous 5m open_ms grid")
        if not np.isfinite(self.open).all() or not np.isfinite(self.close).all():
            raise ResearchError("Tape5m requires finite perp prices")
        if len(self.ft) > 1 and not np.all(np.diff(self.ft) > 0):
            raise ResearchError("Funding timestamps must be strictly increasing")
        if len(self.ft) and int(self.ft[-1]) >= DEV_CUTOFF_MS:
            raise LookaheadError("Funding timestamp reaches Holdout cutoff")

    @property
    def n_bars(self) -> int:
        return int(len(self.time))

    @property
    def first_open_ms(self) -> int:
        return int(self.time[0])

    @property
    def last_close_ms(self) -> int:
        return int(self.time[-1]) + MS_5M

    def bar_index_for_open(self, open_ms: int) -> int:
        """Exact 5m bar index k with ``time[k] == open_ms``."""
        offset = open_ms - int(self.time[0])
        if offset < 0 or offset % MS_5M != 0:
            raise ResearchError(f"Timestamp {open_ms} not aligned to 5m tape grid")
        idx = offset // MS_5M
        if idx >= len(self.time) or int(self.time[idx]) != open_ms:
            raise ResearchError(f"Timestamp {open_ms} out of tape bounds")
        return int(idx)

    def has_mark_gap_bars(self, start_bar: int, end_bar_incl: int) -> bool:
        """O(1) check whether ANY 5m bar in ``[start_bar, end_bar_incl]`` lacks valid mark OHLC."""
        lo = max(0, start_bar)
        hi = min(len(self.time) - 1, end_bar_incl)
        if hi < lo:
            return False
        return bool(self.mark_missing_prefix[hi + 1] - self.mark_missing_prefix[lo] > 0)

    def mark_gap_windows(self) -> tuple[tuple[int, int], ...]:
        """Contiguous missing-mark time intervals ``(open_ms, close_ms)``."""
        bad = np.flatnonzero(~self.mark_valid)
        if not len(bad):
            return ()
        splits = np.where(np.diff(bad) > 1)[0] + 1
        spans = np.split(bad, splits)
        return tuple((int(self.time[int(s[0])]), int(self.time[int(s[-1])]) + MS_5M) for s in spans)

    @exact
    def bar_capacity(
        self,
        k: int,
        *,
        lot: Decimal,
        capacity_fraction: Decimal = V15_DEFAULT_CAPACITY_FRACTION,
    ) -> Decimal:
        """Strictly causal shared capacity budget for bar ``k`` in coins.

        Uses ONLY prior completed bar ``k - 1`` volume (zero current-bar volume magnitude
        lookahead; bar 0 has 0 capacity; halted zero-volume bars ``volume[k] <= 0`` are
        untradable and have 0 capacity).
        """
        if k <= 0 or k >= len(self.time):
            return ZERO
        if self.volume[k] <= 0.0:
            return ZERO
        prev_vol = self.volume[k - 1]
        if prev_vol <= 0.0 or not np.isfinite(prev_vol):
            return ZERO
        return quantize_lot_down(to_dec(prev_vol) * capacity_fraction, lot)

    @exact
    def mark_price(self, k: int, field: str, *, allow_perp_proxy: bool) -> Decimal | None:
        """Return exact Decimal mark price, or optional flagged perp proxy on missing mark."""
        arr = getattr(self, "m_" + field)
        val = arr[k]
        if np.isfinite(val):
            return to_dec(val)
        if allow_perp_proxy:
            return to_dec(getattr(self, field)[k])
        return None


def make_tape_from_dict(
    asset: str,
    raw: dict[str, np.ndarray],
    *,
    quality: str = "CERTIFIED_DEV_SCENARIO",
    source_tag: str = "DATA03-5m",
) -> Tape5m:
    """Wrap raw NumPy dict arrays into a validated ``Tape5m``."""
    m_open = np.asarray(raw["m_open"], dtype=np.float64)
    m_high = np.asarray(raw["m_high"], dtype=np.float64)
    m_low = np.asarray(raw["m_low"], dtype=np.float64)
    m_close = np.asarray(raw["m_close"], dtype=np.float64)
    mark_valid = (
        np.isfinite(m_open) & np.isfinite(m_high) & np.isfinite(m_low) & np.isfinite(m_close)
    )
    prefix = np.zeros(len(mark_valid) + 1, dtype=np.int64)
    prefix[1:] = np.cumsum(~mark_valid, dtype=np.int64)
    p_low = np.asarray(raw["low"], dtype=np.float64)
    p_high = np.asarray(raw["high"], dtype=np.float64)
    worst_long = np.minimum(np.where(mark_valid, m_low, p_low), p_low)
    worst_short = np.maximum(np.where(mark_valid, m_high, p_high), p_high)
    return Tape5m(
        asset=asset,
        time=np.asarray(raw["time"], dtype=np.int64),
        open=np.asarray(raw["open"], dtype=np.float64),
        high=p_high,
        low=p_low,
        close=np.asarray(raw["close"], dtype=np.float64),
        volume=np.asarray(raw["volume"], dtype=np.float64),
        m_open=m_open,
        m_high=m_high,
        m_low=m_low,
        m_close=m_close,
        ft=np.asarray(raw["ft"], dtype=np.int64),
        f_rate=np.asarray(raw["f_funding_rate"], dtype=np.float64),
        f_interval_hours=np.asarray(raw["f_interval_hours"], dtype=np.float64),
        mark_valid=mark_valid,
        mark_missing_prefix=prefix,
        worst_long=worst_long,
        worst_short=worst_short,
        quality=quality,
        source_tag=source_tag,
    )


def project_dev_tape_from_data03(
    asset: str,
    *,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
) -> Tape5m:
    """Cold-project 5m perp, mark, and funding tape directly from DATA-03 Parquet."""
    if asset not in SUPPORTED_ASSETS:
        raise ResearchError(f"Unsupported asset: {asset!r}")
    actual_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if actual_sha != expected_manifest_sha256:
        raise ResearchError(
            f"DATA-03 inventory SHA mismatch: {actual_sha} != {expected_manifest_sha256}"
        )
    times = np.arange(DEV_START_MS, DEV_CUTOFF_MS - MS_5M, MS_5M, dtype=np.int64)
    raw: dict[str, np.ndarray] = {"time": times}
    for prefix, market_type, dataset, columns in (
        ("", "perp", "klines", (*_OHLC, "volume")),
        ("m_", "perp", "mark_klines", _OHLC),
        ("f_", "perp", "funding", ("funding_rate", "interval_hours")),
    ):
        is_funding = dataset == "funding"
        parts = []
        for year in range(2021, 2027):
            lo = max(DEV_START_MS, _january_ms(year))
            hi = min(DEV_CUTOFF_MS, _january_ms(year + 1))
            if lo >= hi:
                continue
            df = project_data03_stream(
                manifest_path,
                symbol=asset,
                dataset=dataset,
                market_type=market_type,
                frame="settlement" if is_funding else "5m",
                columns=columns,
                start_ms=lo,
                end_ms=hi,
                expected_manifest_sha256=expected_manifest_sha256,
            ).data
            if (df.available_ms != df.event_time_ms).any():
                raise ResearchError("Projection expects archive final availability")
            index_col = "funding_time_ms" if is_funding else "open_ms"
            parts.append(df.set_index(index_col)[list(columns)])
        frame = pd.concat(parts, verify_integrity=True).astype(float)
        if not np.isfinite(frame.to_numpy()).all():
            raise ResearchError("Non-finite numeric observation in DATA-03")
        if is_funding:
            raw["ft"] = frame.index.to_numpy(dtype=np.int64)
            if not (np.diff(raw["ft"]) > 0).all() or (frame["interval_hours"] <= 0).any():
                raise ResearchError("Invalid funding schedule")
        else:
            if (
                (frame[list(_OHLC)] <= 0).any().any()
                or (frame["high"] < frame[["open", "close", "low"]].max(axis=1)).any()
                or (frame["low"] > frame[["open", "close"]].min(axis=1)).any()
            ):
                raise ResearchError("Invalid candle OHLC ordering")
            frame = frame.reindex(times)
        for col in columns:
            raw[prefix + col] = frame[col].to_numpy(dtype=np.float64)
    return make_tape_from_dict(
        asset,
        raw,
        quality="CERTIFIED_DEV_SCENARIO",
        source_tag=f"DATA03:{expected_manifest_sha256[:12]}",
    )


def load_dev_tape(
    asset: str,
    *,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    allow_readonly_h6_cache: bool = True,
) -> tuple[Tape5m, str]:
    """Load validated DEV 5m tape strictly read-only (never writes into Round-1 directories)."""
    if asset not in SUPPORTED_ASSETS:
        raise ResearchError(f"Unsupported asset: {asset!r}")
    actual_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if actual_sha != expected_manifest_sha256:
        raise ResearchError(
            f"DATA-03 inventory SHA mismatch: {actual_sha} != {expected_manifest_sha256}"
        )
    if allow_readonly_h6_cache:
        h6_cache = _readonly_h6_tape_path(asset, actual_sha)
        if h6_cache.is_file():
            with np.load(h6_cache, allow_pickle=False) as fh:
                raw = {k: fh[k] for k in fh.files}
            tape = make_tape_from_dict(
                asset,
                raw,
                quality="CERTIFIED_DEV_SCENARIO",
                source_tag=f"H6-CACHE:{h6_cache.name}",
            )
            return tape, str(h6_cache)
    tape = project_dev_tape_from_data03(
        asset,
        manifest_path=manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    return tape, f"DATA03:{manifest_path}"


@dataclass(frozen=True)
class ClockGrid4H:
    """Strictly causal 4H decision clock grid with exact Decimal closes, ATR_4H(14), and 12-bar channels."""

    asset: str
    shift_hours: int
    time: np.ndarray  # int64[N], scheduled 4H decision clocks (UTC ms)
    bar_idx: np.ndarray  # int64[N], index i on Tape5m where tape.time[i] == time[row] (signal bar is i - 1)
    prior_close_dec: tuple[Decimal, ...]
    atr_4h_dec: tuple[Decimal | None, ...]
    ch12_high_dec: tuple[Decimal | None, ...]  # max high of last 12 completed 4H bars incl. signal bar
    ch12_low_dec: tuple[Decimal | None, ...]  # min low of last 12 completed 4H bars incl. signal bar
    prior_close: np.ndarray  # float64[N]
    atr_4h: np.ndarray  # float64[N] (NaN if warm-up)

    @property
    def n_clocks(self) -> int:
        return int(len(self.time))


@exact
def build_clock_grid_4h(
    tape: Tape5m,
    *,
    shift_hours: int = 0,
    eval_start_ms: int = EVAL_START_MS,
    eval_end_ms: int = DEV_CUTOFF_MS,
    atr_period: int = 14,
    channel_bars: int = 12,
) -> ClockGrid4H:
    """Aggregate 5m perp bars to causal 4H bars on ``shift_hours`` UTC grid and compute exact Decimal ATR & 12-bar channel.

    On ``shift_hours=0``, 4H bars close at 00/04/08/12/16/20 UTC and match ``s2_mech_features``
    ``perp_close`` and Wilder ``atr_4h`` to zero Decimal discrepancy across all 9,486 DEV clocks.
    On ``shift_hours=2``, 4H bars close at 02/06/10/14/18/22 UTC from the exact same 5m tape.
    """
    if shift_hours not in (0, 2):
        raise ResearchError(f"Unsupported shift_hours: {shift_hours!r}; expected 0 or 2")
    shift_ms = shift_hours * MS_1H
    bars_per_4h = MS_4H // MS_5M  # 48

    # Align first full 4H bucket start >= tape.time[0] congruent to shift_ms (mod MS_4H)
    t0 = int(tape.time[0])
    rem = (t0 - shift_ms) % MS_4H
    start_bar = 0 if rem == 0 else (MS_4H - rem) // MS_5M
    n_4h = (tape.n_bars - start_bar) // bars_per_4h
    if n_4h < atr_period + 2:
        raise ResearchError("Tape too short for 4H ATR warm-up")

    end_slice = start_bar + n_4h * bars_per_4h
    h_blk = tape.high[start_bar:end_slice].reshape(n_4h, bars_per_4h).max(axis=1)
    l_blk = tape.low[start_bar:end_slice].reshape(n_4h, bars_per_4h).min(axis=1)
    c_blk = tape.close[start_bar:end_slice].reshape(n_4h, bars_per_4h)[:, -1]
    close_ms_arr = tape.time[start_bar:end_slice].reshape(n_4h, bars_per_4h)[:, -1] + MS_5M

    # Exact Decimal 4H bars and Wilder ATR(14) matching s2_h5_features / s2_mech_features
    bars_dec: list[_AtrBar] = [
        _AtrBar(to_dec(h_blk[k]), to_dec(l_blk[k]), to_dec(c_blk[k])) for k in range(n_4h)
    ]
    atr_series = _wilder_atr_series(bars_dec, atr_period)
    # atr_series[j] corresponds to bars_dec[atr_period + j]
    atr_full: list[Decimal | None] = [None] * atr_period + list(atr_series)

    # Rolling 12-bar 4H high/low INCLUDING the signal bar (index k covers k-11 .. k)
    ch_hi_full: list[Decimal | None] = [None] * n_4h
    ch_lo_full: list[Decimal | None] = [None] * n_4h
    for k in range(channel_bars - 1, n_4h):
        win_sl = slice(k - channel_bars + 1, k + 1)
        ch_hi_full[k] = to_dec(float(h_blk[win_sl].max()))
        ch_lo_full[k] = to_dec(float(l_blk[win_sl].min()))

    # Filter to scheduled clocks in [eval_start_ms, eval_end_ms) that exist on tape
    sel_times: list[int] = []
    sel_bar_idx: list[int] = []
    sel_close_dec: list[Decimal] = []
    sel_atr_dec: list[Decimal | None] = []
    sel_ch_hi: list[Decimal | None] = []
    sel_ch_lo: list[Decimal | None] = []
    sel_close_f: list[float] = []
    sel_atr_f: list[float] = []

    for k in range(n_4h):
        dec_ms = int(close_ms_arr[k])
        if dec_ms < eval_start_ms or dec_ms >= eval_end_ms:
            continue
        # Signal bar is k; next 5m bar opens at dec_ms -> tape index i
        i = start_bar + (k + 1) * bars_per_4h
        if i >= tape.n_bars or int(tape.time[i]) != dec_ms:
            continue
        sel_times.append(dec_ms)
        sel_bar_idx.append(int(i))
        sel_close_dec.append(bars_dec[k].close)
        atr_k = atr_full[k]
        atr_pos = atr_k if (atr_k is not None and atr_k > ZERO) else None
        sel_atr_dec.append(atr_pos)
        sel_ch_hi.append(ch_hi_full[k])
        sel_ch_lo.append(ch_lo_full[k])
        sel_close_f.append(float(c_blk[k]))
        sel_atr_f.append(float(atr_pos) if atr_pos is not None else float("nan"))

    return ClockGrid4H(
        asset=tape.asset,
        shift_hours=shift_hours,
        time=np.asarray(sel_times, dtype=np.int64),
        bar_idx=np.asarray(sel_bar_idx, dtype=np.int64),
        prior_close_dec=tuple(sel_close_dec),
        atr_4h_dec=tuple(sel_atr_dec),
        ch12_high_dec=tuple(sel_ch_hi),
        ch12_low_dec=tuple(sel_ch_lo),
        prior_close=np.asarray(sel_close_f, dtype=np.float64),
        atr_4h=np.asarray(sel_atr_f, dtype=np.float64),
    )


def make_synthetic_tape(
    asset: str = "ETHUSDT",
    *,
    n_bars: int = 1200,
    start_ms: int = 1_672_531_200_000 - 16 * MS_4H,  # 16 4H bars warm-up before 2023-01-01
    base_price: float = 1000.0,
    volume: float = 1000.0,
    funding_times: tuple[int, ...] = (),
    funding_rates: tuple[float, ...] = (),
) -> dict[str, Any]:
    """Build mutable synthetic 5m tape dict for unit tests (pass to ``make_tape_from_dict``)."""
    t = start_ms + np.arange(n_bars, dtype=np.int64) * MS_5M
    raw: dict[str, Any] = {
        "time": t,
        "open": np.full(n_bars, base_price, dtype=np.float64),
        "high": np.full(n_bars, base_price + 2.0, dtype=np.float64),
        "low": np.full(n_bars, base_price - 2.0, dtype=np.float64),
        "close": np.full(n_bars, base_price, dtype=np.float64),
        "volume": np.full(n_bars, volume, dtype=np.float64),
        "m_open": np.full(n_bars, base_price, dtype=np.float64),
        "m_high": np.full(n_bars, base_price + 2.0, dtype=np.float64),
        "m_low": np.full(n_bars, base_price - 2.0, dtype=np.float64),
        "m_close": np.full(n_bars, base_price, dtype=np.float64),
        "ft": np.asarray(funding_times, dtype=np.int64),
        "f_funding_rate": np.asarray(funding_rates, dtype=np.float64),
        "f_interval_hours": np.full(len(funding_times), 8.0, dtype=np.float64),
    }
    return raw


__all__ = [
    "ClockGrid4H",
    "Tape5m",
    "build_clock_grid_4h",
    "load_dev_tape",
    "make_synthetic_tape",
    "make_tape_from_dict",
    "project_dev_tape_from_data03",
    "to_dec",
]
