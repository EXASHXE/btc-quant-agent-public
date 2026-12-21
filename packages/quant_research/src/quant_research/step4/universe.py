"""Causal point-in-time tradable universe mask for the Step 4 24-symbol DEV universe."""

from __future__ import annotations

from collections.abc import Sequence

import pandas as pd

from .dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError

CORE_4_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "LINKUSDT", "SOLUSDT")
PIT_BACKFILL_20_SYMBOLS: tuple[str, ...] = (
    "AAVEUSDT", "ADAUSDT", "APTUSDT", "ARBUSDT", "ATOMUSDT",
    "AVAXUSDT", "BCHUSDT", "BNBUSDT", "DOGEUSDT", "DOTUSDT",
    "ETCUSDT", "FILUSDT", "FTMUSDT", "LTCUSDT", "MATICUSDT",
    "NEARUSDT", "OPUSDT", "SUIUSDT", "UNIUSDT", "XRPUSDT",
)
DEV_24_SYMBOLS: tuple[str, ...] = tuple(sorted(CORE_4_SYMBOLS + PIT_BACKFILL_20_SYMBOLS))
SELECTION_ONLY_SYMBOLS: tuple[str, ...] = ("HYPEUSDT",)


def _normalize_frame(
    df: pd.DataFrame, *, ts_col: str, offset_ms: int, decision_ms: int | None
) -> pd.DataFrame:
    out = df.copy()
    if "available_ms" not in out.columns:
        out["available_ms"] = out[ts_col] + offset_ms
    out = out.loc[out["available_ms"] <= DEV_CUTOFF_MS]
    if decision_ms is not None:
        out = out.loc[out["available_ms"] <= int(decision_ms)]
    return out.sort_values("available_ms").drop_duplicates("available_ms", keep="last").reset_index(drop=True)


def _causal_staleness(
    eval_ms: pd.Series, ref_df: pd.DataFrame, *, ts_col: str, offset_ms: int,
    value_col: str, max_stale_ms: int, decision_ms: int | None,
) -> pd.Series:
    if ref_df.empty:
        return pd.Series(True, index=eval_ms.index)
    ref = _normalize_frame(ref_df, ts_col=ts_col, offset_ms=offset_ms, decision_ms=decision_ms)
    ref = ref.loc[pd.to_numeric(ref[value_col], errors="coerce").notna(), ["available_ms"]].copy()
    if ref.empty:
        return pd.Series(True, index=eval_ms.index)
    ref["ref_avail_ms"] = ref["available_ms"]
    left = pd.DataFrame({"available_ms": eval_ms.astype("int64")}).sort_values("available_ms")
    merged = pd.merge_asof(left, ref[["available_ms", "ref_avail_ms"]], on="available_ms", direction="backward")
    age = merged["available_ms"] - merged["ref_avail_ms"]
    stale = age.isna() | (age > max_stale_ms)
    return stale.set_axis(left.index).reindex(eval_ms.index)


def build_pit_tradable_mask(
    perp_df: pd.DataFrame,
    *,
    oi_df: pd.DataFrame | None = None,
    spot_df: pd.DataFrame | None = None,
    eval_ms: Sequence[int] | pd.Series | None = None,
    lookback_bars: int = 288,
    min_active_frac: float = 0.5,
    min_frozen_bars: int = 2,
    max_bar_stale_ms: int = 3_600_000,
    max_oi_stale_ms: int = 3_600_000,
    max_spot_stale_ms: int = 3_600_000,
    decision_ms: int | None = None,
) -> pd.DataFrame:
    """Return causal PIT tradability (available_ms, tradable, reason) with zero future peeking."""
    if decision_ms is not None and int(decision_ms) > DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(f"decision_ms={decision_ms} > DEV_CUTOFF_MS={DEV_CUTOFF_MS}")
    if lookback_bars < 1:
        raise ValueError("lookback_bars must be >= 1")

    perp = _normalize_frame(perp_df, ts_col="open_ms", offset_ms=300_000, decision_ms=decision_ms) if not perp_df.empty else pd.DataFrame(columns=["available_ms", "volume", "high", "low", "close"])
    if eval_ms is None:
        grid = perp["available_ms"].astype("int64")
    else:
        grid = pd.Series(list(eval_ms), dtype="int64")
        grid = grid.loc[grid <= DEV_CUTOFF_MS]
        if decision_ms is not None:
            grid = grid.loc[grid <= int(decision_ms)]
        grid = grid.sort_values().drop_duplicates().reset_index(drop=True)

    if grid.empty:
        return pd.DataFrame(columns=["available_ms", "tradable", "reason"])

    if perp.empty:
        return pd.DataFrame({"available_ms": grid, "tradable": False, "reason": "pre_listing"})

    vol = pd.to_numeric(perp["volume"], errors="coerce").fillna(0.0)
    hi = pd.to_numeric(perp["high"], errors="coerce")
    lo = pd.to_numeric(perp["low"], errors="coerce")
    active_vol = (vol > 0.0).astype("float64")
    roll_active = active_vol.rolling(lookback_bars, min_periods=1).mean()
    roll_hi = hi.rolling(lookback_bars, min_periods=1).max()
    roll_lo = lo.rolling(lookback_bars, min_periods=1).min()
    bar_count = vol.rolling(lookback_bars, min_periods=1).count()

    perp_flags = pd.DataFrame(
        {
            "available_ms": perp["available_ms"].astype("int64"),
            "perp_avail_ms": perp["available_ms"].astype("int64"),
            "zero_vol_stale": roll_active < min_active_frac,
            "frozen_tail": (bar_count >= min_frozen_bars) & (roll_hi <= roll_lo),
        }
    )
    aligned = pd.merge_asof(
        pd.DataFrame({"available_ms": grid}),
        perp_flags,
        on="available_ms",
        direction="backward",
    )
    pre_listing = aligned["perp_avail_ms"].isna()
    bar_gap_stale = (~pre_listing) & ((aligned["available_ms"] - aligned["perp_avail_ms"]) > max_bar_stale_ms)
    zero_vol = aligned["zero_vol_stale"].fillna(False).astype(bool) | bar_gap_stale
    frozen = aligned["frozen_tail"].fillna(False).astype(bool)

    missing_oi = (
        _causal_staleness(
            grid, oi_df, ts_col="create_time_ms", offset_ms=300_000,
            value_col="sum_open_interest", max_stale_ms=max_oi_stale_ms, decision_ms=decision_ms,
        )
        if oi_df is not None
        else pd.Series(False, index=grid.index)
    )
    spot_stale = (
        _causal_staleness(
            grid, spot_df, ts_col="open_ms", offset_ms=300_000,
            value_col="volume", max_stale_ms=max_spot_stale_ms, decision_ms=decision_ms,
        )
        if spot_df is not None
        else pd.Series(False, index=grid.index)
    )

    reason = pd.Series("active", index=grid.index, dtype="object")
    reason.loc[spot_stale] = "missing_spot"
    reason.loc[missing_oi] = "missing_oi"
    reason.loc[frozen] = "frozen_tail"
    reason.loc[zero_vol] = "zero_vol_stale"
    reason.loc[pre_listing] = "pre_listing"
    return pd.DataFrame({"available_ms": grid, "tradable": reason == "active", "reason": reason})
