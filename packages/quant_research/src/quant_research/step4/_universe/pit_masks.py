"""Causal PIT tradable mask and V2 venue/feature readiness status table builders."""

from __future__ import annotations

from collections.abc import Sequence

import pandas as pd

from ..dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError
from .venue_registry import (
    HARD_LAST_ACTIVE_SLOT_OPEN_MS,
    VenueStatusRegistry,
    assert_dev_24_symbol,
    is_after_hard_ceiling,
)


def _normalize_frame(
    df: pd.DataFrame, *, ts_col: str, offset_ms: int, decision_ms: int | None
) -> pd.DataFrame:
    out = df.copy()
    if "available_ms" not in out.columns:
        out["available_ms"] = out[ts_col] + offset_ms
    out = out.loc[out["available_ms"] < DEV_CUTOFF_MS]
    if decision_ms is not None:
        out = out.loc[out["available_ms"] <= int(decision_ms)]
    return (
        out.sort_values("available_ms")
        .drop_duplicates("available_ms", keep="last")
        .reset_index(drop=True)
    )


def _causal_staleness(
    eval_ms: pd.Series,
    ref_df: pd.DataFrame,
    *,
    ts_col: str,
    offset_ms: int,
    value_col: str,
    max_stale_ms: int,
    decision_ms: int | None,
) -> pd.Series:
    if ref_df.empty:
        return pd.Series(True, index=eval_ms.index)
    ref = _normalize_frame(ref_df, ts_col=ts_col, offset_ms=offset_ms, decision_ms=decision_ms)
    ref = ref.loc[pd.to_numeric(ref[value_col], errors="coerce").notna(), ["available_ms"]].copy()
    if ref.empty:
        return pd.Series(True, index=eval_ms.index)
    ref["ref_avail_ms"] = ref["available_ms"]
    left = pd.DataFrame({"available_ms": eval_ms.astype("int64")}).sort_values("available_ms")
    merged = pd.merge_asof(
        left, ref[["available_ms", "ref_avail_ms"]], on="available_ms", direction="backward"
    )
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
    symbol: str | None = None,
) -> pd.DataFrame:
    """Return causal PIT tradability (available_ms, tradable, reason) with zero future peeking."""
    if decision_ms is not None and int(decision_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS} (strict < W required)"
        )
    if lookback_bars < 1:
        raise ValueError("lookback_bars must be >= 1")
    if symbol is not None:
        assert_dev_24_symbol(symbol)

    perp = (
        _normalize_frame(perp_df, ts_col="open_ms", offset_ms=300_000, decision_ms=decision_ms)
        if not perp_df.empty
        else pd.DataFrame(columns=["available_ms", "open_ms", "volume", "high", "low", "close"])
    )
    if eval_ms is None:
        grid = perp["available_ms"].astype("int64")
    else:
        grid = pd.Series(list(eval_ms), dtype="int64")
        grid = grid.loc[grid < DEV_CUTOFF_MS]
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
            "perp_open_ms": pd.to_numeric(perp["open_ms"], errors="coerce").astype("int64")
            if "open_ms" in perp.columns
            else (perp["available_ms"].astype("int64") - 300_000),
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
    bar_gap_stale = (~pre_listing) & (
        (aligned["available_ms"] - aligned["perp_avail_ms"]) > max_bar_stale_ms
    )
    zero_vol = aligned["zero_vol_stale"].fillna(False).astype(bool) | bar_gap_stale
    frozen = aligned["frozen_tail"].fillna(False).astype(bool)

    missing_oi = (
        _causal_staleness(
            grid,
            oi_df,
            ts_col="create_time_ms",
            offset_ms=300_000,
            value_col="sum_open_interest",
            max_stale_ms=max_oi_stale_ms,
            decision_ms=decision_ms,
        )
        if oi_df is not None
        else pd.Series(False, index=grid.index)
    )
    spot_stale = (
        _causal_staleness(
            grid,
            spot_df,
            ts_col="open_ms",
            offset_ms=300_000,
            value_col="volume",
            max_stale_ms=max_spot_stale_ms,
            decision_ms=decision_ms,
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
    if symbol is not None and symbol in HARD_LAST_ACTIVE_SLOT_OPEN_MS:
        ceil_open = HARD_LAST_ACTIVE_SLOT_OPEN_MS[symbol]
        # Any bar whose open_ms > hard ceiling (i.e. available_ms > ceil_open + 300_000) is vetoed.
        past_ceil = grid > (ceil_open + 300_000)
        reason.loc[past_ceil] = "hard_last_active_ceiling_veto"

    return pd.DataFrame({"available_ms": grid, "tradable": reason == "active", "reason": reason})


def build_pit_venue_and_feature_status_v2(
    symbol: str,
    perp_df: pd.DataFrame,
    *,
    oi_df: pd.DataFrame | None = None,
    spot_df: pd.DataFrame | None = None,
    mark_df: pd.DataFrame | None = None,
    venue_registry: VenueStatusRegistry | None = None,
    eval_ms: Sequence[int] | pd.Series | None = None,
    lookback_bars: int = 288,
    min_active_frac: float = 0.5,
    min_frozen_bars: int = 2,
    max_bar_stale_ms: int = 3_600_000,
    max_oi_stale_ms: int = 3_600_000,
    max_spot_stale_ms: int = 3_600_000,
    max_mark_stale_ms: int = 300_000,
    decision_ms: int | None = None,
) -> pd.DataFrame:
    """V2 status table strictly separating PIT venue tradability from optional feature readiness."""
    sym = assert_dev_24_symbol(symbol)
    if decision_ms is not None and int(decision_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
        )
    # Fail closed if raw inputs violate strict < W.
    for name, frame_df in (
        ("perp_df", perp_df),
        ("oi_df", oi_df),
        ("spot_df", spot_df),
        ("mark_df", mark_df),
    ):
        if frame_df is not None and not frame_df.empty and "available_ms" in frame_df.columns:
            max_av = int(pd.to_numeric(frame_df["available_ms"], errors="raise").max())
            if max_av >= DEV_CUTOFF_MS:
                raise HoldoutBoundaryError(
                    f"{name} contains available_ms={max_av} >= W={DEV_CUTOFF_MS}"
                )

    venue_only = build_pit_tradable_mask(
        perp_df,
        oi_df=None,
        spot_df=None,
        eval_ms=eval_ms,
        lookback_bars=lookback_bars,
        min_active_frac=min_active_frac,
        min_frozen_bars=min_frozen_bars,
        max_bar_stale_ms=max_bar_stale_ms,
        decision_ms=decision_ms,
        symbol=sym,
    )
    if venue_only.empty:
        return pd.DataFrame(
            columns=[
                "available_ms",
                "venue_tradable",
                "venue_reason",
                "hard_ceiling_vetoed",
                "oi_ready",
                "spot_ready",
                "mark_ready",
                "full_feature_ready",
            ]
        )

    grid = venue_only["available_ms"]
    venue_tradable = venue_only["tradable"].copy()
    venue_reason = venue_only["reason"].copy()
    hard_veto = venue_reason == "hard_last_active_ceiling_veto"

    if venue_registry is not None:
        reg_ok: list[bool] = []
        reg_reasons: list[str] = []
        reg_vetoes: list[bool] = []
        for ts_val in grid.tolist():
            snap = venue_registry.status_at(sym, int(ts_val), asof_ms=int(ts_val), check_ceiling=False)
            # Also apply ceiling against the bar open (ts_val - 300_000 for 5m close)
            ceil_v = is_after_hard_ceiling(sym, int(ts_val) - 300_000)
            ok = snap.venue_tradable and not ceil_v
            reg_ok.append(ok)
            reg_vetoes.append(ceil_v or snap.hard_ceiling_vetoed)
            reg_reasons.append("hard_last_active_ceiling_veto" if ceil_v else snap.reason)
        reg_ok_s = pd.Series(reg_ok, index=grid.index)
        reg_veto_s = pd.Series(reg_vetoes, index=grid.index)
        reg_reason_s = pd.Series(reg_reasons, index=grid.index, dtype="object")
        override_mask = ~reg_ok_s
        venue_tradable = venue_tradable & reg_ok_s
        hard_veto = hard_veto | reg_veto_s
        venue_reason = venue_reason.where(~override_mask, reg_reason_s)

    oi_ready = (
        ~_causal_staleness(
            grid,
            oi_df,
            ts_col="create_time_ms",
            offset_ms=300_000,
            value_col="sum_open_interest",
            max_stale_ms=max_oi_stale_ms,
            decision_ms=decision_ms,
        )
        if oi_df is not None
        else pd.Series(False, index=grid.index)
    )
    spot_ready = (
        ~_causal_staleness(
            grid,
            spot_df,
            ts_col="open_ms",
            offset_ms=300_000,
            value_col="volume",
            max_stale_ms=max_spot_stale_ms,
            decision_ms=decision_ms,
        )
        if spot_df is not None
        else pd.Series(False, index=grid.index)
    )
    mark_ready = (
        ~_causal_staleness(
            grid,
            mark_df,
            ts_col="open_ms",
            offset_ms=300_000,
            value_col="close",
            max_stale_ms=max_mark_stale_ms,
            decision_ms=decision_ms,
        )
        if mark_df is not None
        else pd.Series(False, index=grid.index)
    )

    full_feature_ready = venue_tradable & (oi_ready if oi_df is not None else True) & (
        spot_ready if spot_df is not None else True
    ) & (mark_ready if mark_df is not None else True)

    return pd.DataFrame(
        {
            "available_ms": grid,
            "venue_tradable": venue_tradable.astype(bool),
            "venue_reason": venue_reason,
            "hard_ceiling_vetoed": hard_veto.astype(bool),
            "oi_ready": oi_ready.astype(bool),
            "spot_ready": spot_ready.astype(bool),
            "mark_ready": mark_ready.astype(bool),
            "full_feature_ready": full_feature_ready.astype(bool),
        }
    )
