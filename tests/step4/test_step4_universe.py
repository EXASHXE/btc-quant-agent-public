"""Unit tests for Step 4 causal 24-symbol PIT tradable universe mask."""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

_PKG_SRC = str(Path(__file__).resolve().parents[2] / "packages" / "quant_research" / "src")
if _PKG_SRC not in sys.path:
    sys.path.insert(0, _PKG_SRC)

from quant_research.step4 import (
    CORE_4_SYMBOLS,
    DEV_24_SYMBOLS,
    DEV_CUTOFF_MS,
    PIT_BACKFILL_20_SYMBOLS,
    SELECTION_ONLY_SYMBOLS,
    HoldoutBoundaryError,
    build_pit_tradable_mask,
)


def _bars(start_ms: int, n: int, *, step_ms: int = 300_000, vol: float = 10.0, frozen: bool = False) -> pd.DataFrame:
    opens = [start_ms + i * step_ms for i in range(n)]
    prices = [100.0] * n if frozen else [100.0 + i * 0.1 for i in range(n)]
    highs = prices if frozen else [p + 0.2 for p in prices]
    lows = prices if frozen else [p - 0.2 for p in prices]
    return pd.DataFrame({"open_ms": opens, "high": highs, "low": lows, "close": prices, "volume": [vol] * n})


def test_universe_symbol_constants_disjoint_and_complete() -> None:
    assert len(CORE_4_SYMBOLS) == 4
    assert len(PIT_BACKFILL_20_SYMBOLS) == 20
    assert len(DEV_24_SYMBOLS) == 24
    assert set(CORE_4_SYMBOLS).isdisjoint(PIT_BACKFILL_20_SYMBOLS)
    assert set(SELECTION_ONLY_SYMBOLS).isdisjoint(DEV_24_SYMBOLS)
    assert SELECTION_ONLY_SYMBOLS == ("HYPEUSDT",)


def test_pre_listing_exclusion_mid_history_symbols() -> None:
    t0 = 1672531200000  # 2023-01-01T00:00:00Z
    listing_ms = t0 + 3 * 300_000
    perp = _bars(listing_ms, 3)
    grid = [t0 + (i + 1) * 300_000 for i in range(6)]
    mask = build_pit_tradable_mask(perp, eval_ms=grid, lookback_bars=2, min_active_frac=0.5)
    assert mask["tradable"].tolist() == [False, False, False, True, True, True]
    assert mask["reason"].tolist()[:3] == ["pre_listing", "pre_listing", "pre_listing"]
    assert mask["reason"].tolist()[3:] == ["active", "active", "active"]


def test_delisted_stale_tail_and_frozen_detection() -> None:
    t0 = 1725408000000  # 2024-09-04T00:00:00Z (MATIC-like)
    active = _bars(t0, 4, vol=100.0, frozen=False)
    dead_zero = _bars(t0 + 4 * 300_000, 4, vol=0.0, frozen=True)
    perp = pd.concat([active, dead_zero], ignore_index=True)

    mask = build_pit_tradable_mask(perp, lookback_bars=3, min_active_frac=0.5)
    assert mask["tradable"].iloc[:4].all()
    assert not mask["tradable"].iloc[-1]
    assert mask["reason"].iloc[-1] == "zero_vol_stale"

    # Non-zero volume but completely frozen OHLC range -> frozen_tail
    frozen_only = _bars(t0 + 4 * 300_000, 4, vol=5.0, frozen=True)
    perp_frozen = pd.concat([active, frozen_only], ignore_index=True)
    mask_f = build_pit_tradable_mask(perp_frozen, lookback_bars=3, min_active_frac=0.5, min_frozen_bars=2)
    assert mask_f["reason"].iloc[-1] == "frozen_tail"
    assert not mask_f["tradable"].iloc[-1]


def test_missing_oi_and_strict_causality() -> None:
    t0 = 1736121600000  # 2025-01-06T00:00:00Z (FTM-like OI drop)
    perp = _bars(t0, 6, vol=50.0, frozen=False)
    oi = pd.DataFrame({"create_time_ms": [t0, t0 + 300_000], "sum_open_interest": [1000.0, 995.0]})
    mask = build_pit_tradable_mask(perp, oi_df=oi, lookback_bars=2, max_oi_stale_ms=600_000)
    assert mask["tradable"].tolist() == [True, True, True, True, False, False]
    assert mask["reason"].tolist()[4:] == ["missing_oi", "missing_oi"]

    # Strict decision_ms blocks future rows and DEV_CUTOFF_MS+1 raises HoldoutBoundaryError
    dec = t0 + 2 * 300_000
    clipped = build_pit_tradable_mask(perp, oi_df=oi, decision_ms=dec)
    assert int(clipped["available_ms"].max()) <= dec
    with pytest.raises(HoldoutBoundaryError):
        build_pit_tradable_mask(perp, decision_ms=DEV_CUTOFF_MS + 1)
