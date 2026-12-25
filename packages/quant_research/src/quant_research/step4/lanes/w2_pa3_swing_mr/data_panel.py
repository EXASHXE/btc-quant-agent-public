"""Causal Discovery-only data loader & 1h/4h panel builder for FAM-07 / W2-PA3 Swing & Range MR.

Hard physics enforced:
- Exclusively loads tier='discovery' via quant_research.step4.dev_loader (2021-12 warmup,
  2022-01..2024-12 eval). ZERO access to selection/internal_audit/holdout.
- Compute wrapped in compute_gate.tier1_light_slot(requested_workers=2, timeout_s=360.0)
  + pinned_thread_env(1).
- Enforces feature.available_ms <= decision_ms via eval_harness.causal_asof_join on ALL joins.
- Funding uses eval_harness.build_funding_ledger & FundingLedger (joins mark_klines; preserves
  SOL 2h/4h/8h settlement cadence).
- L1 forward returns execute strictly at k+1 open (open_ms >= decision_ms) with exact settled
  funding over (entry_ms, exit_ms].
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import (
    DISCOVERY_END_MS,
    load_dev_dataset,
    load_funding,
    load_open_interest,
)
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    FundingLedger,
    assert_causal_alignment,
    build_funding_ledger,
    causal_asof_join,
)

MAJORS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
FOUR_HOUR_MS: int = 4 * HOUR_MS
EVAL_START_MS: int = int(pd.Timestamp("2022-01-01T00:00:00Z").value // 1_000_000)
BREADTH_PATH: Path = Path(
    "/root/workspace/quant/evidence/PKG-STEP4-COMMON/breadth_24sym_discovery_1h.parquet"
)
L1_HORIZONS_H: tuple[int, ...] = (4, 12, 24, 72, 168)


@dataclass(frozen=True)
class SymbolPanels:
    symbol: str
    bars_1h: pd.DataFrame
    bars_4h: pd.DataFrame
    funding_ledger: FundingLedger


def _resample_ohlcv(df_5m: pd.DataFrame, *, bar_ms: int) -> pd.DataFrame:
    """Causally resample 5m perp klines into fixed bar_ms (1h or 4h) OHLCV bars."""
    df = df_5m.sort_values("open_ms", kind="mergesort").copy()
    df["bar_open_ms"] = (df["open_ms"].to_numpy(dtype="int64") // bar_ms) * bar_ms

    out = (
        df.groupby("bar_open_ms", sort=True)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            quote_volume=("quote_volume", "sum"),
            n_5m=("open_ms", "count"),
            max_constituent_avail_ms=("available_ms", "max"),
        )
        .reset_index()
        .rename(columns={"bar_open_ms": "open_ms"})
    )
    out["open_ms"] = out["open_ms"].astype("int64")
    out["close_ms"] = out["open_ms"] + int(bar_ms)
    out["available_ms"] = np.maximum(
        out["close_ms"].to_numpy(dtype="int64"),
        out["max_constituent_avail_ms"].to_numpy(dtype="int64"),
    )
    assert_causal_alignment(
        out["max_constituent_avail_ms"],
        out["available_ms"],
        label=f"resample_{bar_ms // HOUR_MS}h",
        allow_null_feature=False,
    )
    out["decision_ms"] = out["available_ms"].astype("int64")
    vol = out["volume"].to_numpy(dtype="float64")
    qvol = out["quote_volume"].to_numpy(dtype="float64")
    out["bar_vwap"] = np.divide(
        qvol,
        vol,
        out=out["close"].to_numpy(dtype="float64").copy(),
        where=vol > 0.0,
    )
    return out.drop(columns=["max_constituent_avail_ms"]).reset_index(drop=True)


def load_breadth_discovery_1h(path: Path = BREADTH_PATH) -> pd.DataFrame:
    """Load 24-symbol PIT breadth discovery parquet and verify strict Discovery ceiling."""
    if not path.is_file():
        return pd.DataFrame()
    df = pq.read_table(path).to_pandas()
    df["available_ms"] = pd.to_numeric(df["available_ms"], errors="raise").astype("int64")
    if int(df["available_ms"].max()) > DISCOVERY_END_MS:
        raise PermissionError(
            f"Breadth file exceeds DISCOVERY_END_MS: {int(df['available_ms'].max())}"
        )
    df = (
        df.sort_values("available_ms", kind="mergesort")
        .drop_duplicates(subset=["available_ms"], keep="last")
        .reset_index(drop=True)
    )
    return df


def _attach_oi_and_funding_and_breadth(
    bars: pd.DataFrame,
    oi_5m: pd.DataFrame,
    funding_df: pd.DataFrame,
    breadth_1h: pd.DataFrame,
    *,
    bar_hours: int,
) -> pd.DataFrame:
    """Causally join OI metrics, settled funding features, and 24-sym PIT breadth onto bars."""
    out = bars.copy()

    # 1. OI metrics (conservative +5m available_ms from dev_loader)
    if not oi_5m.empty:
        oi_cols = [
            c
            for c in (
                "sum_open_interest",
                "sum_open_interest_value",
                "sum_toptrader_long_short_ratio",
                "sum_taker_long_short_vol_ratio",
            )
            if c in oi_5m.columns
        ]
        out = causal_asof_join(
            out,
            oi_5m[["available_ms", *oi_cols]],
            decision_col="decision_ms",
            feature_avail_col="available_ms",
            feature_cols=oi_cols,
            tolerance_ms=2 * HOUR_MS,
            feature_avail_out_col="oi_available_ms",
            suffix="_oi",
            label=f"oi_{bar_hours}h",
            allow_null_feature=True,
        ).drop(columns=["available_ms_oi"], errors="ignore")
    else:
        for c in (
            "sum_open_interest",
            "sum_open_interest_value",
            "sum_toptrader_long_short_ratio",
            "sum_taker_long_short_vol_ratio",
        ):
            out[c] = np.nan

    # 2. Settled funding features (causal as-of join on funding_time_ms <= decision_ms)
    if not funding_df.empty:
        f = funding_df.sort_values("funding_time_ms", kind="mergesort").copy()
        f["available_ms"] = f["funding_time_ms"].astype("int64")
        iv = pd.to_numeric(f["interval_hours"], errors="coerce").fillna(8.0).clip(lower=1.0)
        f["fr_hourly"] = pd.to_numeric(f["funding_rate"], errors="coerce") / iv
        f["fr_cum_24h"] = f["funding_rate"].rolling(3, min_periods=1).sum()
        # Time-aware causal cumulative funding over trailing 24h / 72h / 720h
        ft_arr = f["funding_time_ms"].to_numpy(dtype="int64")
        fr_arr = f["funding_rate"].to_numpy(dtype="float64")
        csum = np.concatenate(([0.0], np.cumsum(np.nan_to_num(fr_arr, nan=0.0))))
        for win_h in (24, 72, 168):
            lo_idx = np.searchsorted(ft_arr, ft_arr - win_h * HOUR_MS, side="right")
            hi_idx = np.arange(1, len(ft_arr) + 1)
            f[f"fr_sum_{win_h}h"] = csum[hi_idx] - csum[lo_idx]
        # Causal 30d rolling z-score of 24h settled funding (for exhaustion conditioning)
        s24 = f["fr_sum_24h"]
        # Use 90 settlements (~30d at 8h) or min 20
        f["fr_sum_24h_z30d"] = (
            s24 - s24.rolling(90, min_periods=20).mean()
        ) / s24.rolling(90, min_periods=20).std().replace(0.0, np.nan)

        f_cols = [
            "funding_rate",
            "interval_hours",
            "fr_hourly",
            "fr_sum_24h",
            "fr_sum_72h",
            "fr_sum_168h",
            "fr_sum_24h_z30d",
        ]
        out = causal_asof_join(
            out,
            f[["available_ms", *f_cols]],
            decision_col="decision_ms",
            feature_avail_col="available_ms",
            feature_cols=f_cols,
            tolerance_ms=12 * HOUR_MS,
            feature_avail_out_col="funding_available_ms",
            suffix="_fund",
            label=f"funding_{bar_hours}h",
            allow_null_feature=True,
        ).drop(columns=["available_ms_fund"], errors="ignore")
    else:
        for c in (
            "funding_rate",
            "interval_hours",
            "fr_hourly",
            "fr_sum_24h",
            "fr_sum_72h",
            "fr_sum_168h",
            "fr_sum_24h_z30d",
        ):
            out[c] = np.nan

    # 3. 24-symbol PIT breadth (strict causal join on breadth.available_ms <= decision_ms)
    if not breadth_1h.empty:
        b_cols = [
            "n_tradable",
            "pct_pos_ret_4h",
            "pct_pos_ret_24h",
            "pct_pos_ret_72h",
            "median_ret_24h",
            "ret_dispersion_24h",
            "median_funding_rate",
            "pct_extreme_pos_funding",
            "pct_extreme_neg_funding",
            "median_oi_chg_24h",
            "pct_oi_expanding_24h",
            "median_perp_spot_cvd_diff_24h",
        ]
        keep_b = [c for c in b_cols if c in breadth_1h.columns]
        rename_map = {c: f"brd_{c}" for c in keep_b}
        b_sub = breadth_1h[["available_ms", *keep_b]].rename(columns=rename_map)
        out = causal_asof_join(
            out,
            b_sub,
            decision_col="decision_ms",
            feature_avail_col="available_ms",
            feature_cols=list(rename_map.values()),
            tolerance_ms=2 * HOUR_MS,
            feature_avail_out_col="breadth_available_ms",
            suffix="_brd",
            label=f"breadth_{bar_hours}h",
            allow_null_feature=True,
        ).drop(columns=["available_ms_brd"], errors="ignore")

    return out


def attach_forward_returns(
    bars: pd.DataFrame,
    ledger: FundingLedger,
    *,
    bar_hours: int,
    horizons_h: tuple[int, ...] = L1_HORIZONS_H,
) -> pd.DataFrame:
    """Attach strictly causal k+1 open -> k+1+H open forward price + funding returns for L1 scan."""
    out = bars.copy()
    open_ms = out["open_ms"].to_numpy(dtype="int64")
    dec_ms = out["decision_ms"].to_numpy(dtype="int64")
    opens = out["open"].to_numpy(dtype="float64")
    n = len(out)

    # Entry index for decision at bar k is k+1 (verify open_ms[k+1] >= decision_ms[k])
    entry_idx = np.arange(n, dtype="int64") + 1
    valid_entry = entry_idx < n
    entry_ms = np.zeros(n, dtype="int64")
    entry_px = np.full(n, np.nan, dtype="float64")
    entry_ms[valid_entry] = open_ms[entry_idx[valid_entry]]
    entry_px[valid_entry] = opens[entry_idx[valid_entry]]
    if np.any(valid_entry):
        assert np.all(entry_ms[valid_entry] >= dec_ms[valid_entry]), (
            "L1 forward return entry_ms < decision_ms!"
        )
    out["l1_entry_ms"] = entry_ms

    for h in horizons_h:
        if h % bar_hours != 0:
            continue
        step = h // bar_hours
        exit_idx = entry_idx + step
        valid = valid_entry & (exit_idx < n)
        price_ret_long = np.full(n, np.nan, dtype="float64")
        fund_ret_long = np.full(n, np.nan, dtype="float64")
        gross_ret_long = np.full(n, np.nan, dtype="float64")

        for k in np.flatnonzero(valid):
            ei = int(entry_idx[k])
            xi = int(exit_idx[k])
            e_ms = int(open_ms[ei])
            x_ms = int(open_ms[xi])
            # Guard against missing bar gaps distorting horizon
            if abs((x_ms - e_ms) - h * HOUR_MS) > bar_hours * HOUR_MS:
                continue
            ep = float(opens[ei])
            xp = float(opens[xi])
            if ep <= 0.0 or not np.isfinite(ep) or not np.isfinite(xp):
                continue
            pr = (xp - ep) / ep
            fr, _, _ = ledger.cashflow(side=1, entry_ms=e_ms, exit_ms=x_ms, entry_price=ep)
            price_ret_long[k] = pr
            fund_ret_long[k] = fr
            gross_ret_long[k] = pr + fr

        out[f"fwd_price_{h}h"] = price_ret_long
        out[f"fwd_fund_{h}h"] = fund_ret_long
        out[f"fwd_gross_{h}h"] = gross_ret_long
    return out


def load_all_major_panels(
    *,
    tier: Literal["discovery"] = "discovery",
    include_l1_forward: bool = True,
) -> dict[str, SymbolPanels]:
    """Load BTC/ETH/SOL causal 1h and 4h Discovery panels + FundingLedgers under compute gate."""
    if tier != "discovery":
        raise PermissionError(f"W2-PA3 strictly restricted to tier='discovery', got {tier!r}")

    breadth_1h = load_breadth_discovery_1h()
    panels: dict[str, SymbolPanels] = {}

    with (
        pinned_thread_env(1),
        tier1_light_slot(requested_workers=2, timeout_s=360.0),
    ):
        for sym in MAJORS:
            perp_5m = load_dev_dataset(
                sym,
                "klines",
                market_type="perp",
                frame="5m",
                tier="discovery",
                columns=["open_ms", "open", "high", "low", "close", "volume", "quote_volume"],
            )
            mark_5m = load_dev_dataset(
                sym,
                "mark_klines",
                market_type="perp",
                frame="5m",
                tier="discovery",
                columns=["open_ms", "close"],
            )
            funding_raw = load_funding(sym, tier="discovery")
            oi_5m = load_open_interest(
                sym,
                tier="discovery",
                columns=[
                    "create_time_ms",
                    "sum_open_interest",
                    "sum_open_interest_value",
                    "sum_toptrader_long_short_ratio",
                    "sum_taker_long_short_vol_ratio",
                ],
            )

            ledger_df = build_funding_ledger(
                funding_raw,
                mark_5m,
                max_mark_stale_ms=600_000,
                strict_mark_match=False,
            )
            ledger = FundingLedger(ledger_df)

            b1h = _resample_ohlcv(perp_5m, bar_ms=HOUR_MS)
            b4h = _resample_ohlcv(perp_5m, bar_ms=FOUR_HOUR_MS)

            b1h = _attach_oi_and_funding_and_breadth(
                b1h, oi_5m, ledger_df, breadth_1h, bar_hours=1
            )
            b4h = _attach_oi_and_funding_and_breadth(
                b4h, oi_5m, ledger_df, breadth_1h, bar_hours=4
            )

            if include_l1_forward:
                b1h = attach_forward_returns(b1h, ledger, bar_hours=1)
                b4h = attach_forward_returns(b4h, ledger, bar_hours=4)

            panels[sym] = SymbolPanels(
                symbol=sym,
                bars_1h=b1h,
                bars_4h=b4h,
                funding_ledger=ledger,
            )

    return panels
