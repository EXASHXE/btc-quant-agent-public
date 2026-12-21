"""Tier-agnostic, causal, deterministic L3 policy for FAM-11 / L3-C2-MAJORS-PA-VOL.

Design guarantees:
- Standalone Majors Price-Action & Volatility policy (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`).
- ZERO `oi_metrics`, ZERO spot-CVD, ZERO zero-fee-promo dependencies.
- 100% tier-agnostic: accepts perp OHLCV (5m or 1h), mark/funding DataFrames (or FundingLedger),
  and causal 24-symbol PIT breadth DataFrame (`available_ms`, `pct_pos_ret_24h`, `pct_pos_ret_72h`).
  After freeze, Selection (2025) and Internal Audit (2026-01..04) invoke the exact same code.
- Strictly causal: every feature at bar k uses ONLY bars <= k (`available_ms <= decision_ms`);
  all fills occur at bar k+1 open (`open_ms >= decision_ms`) via `l3_simulator`.
- Strictly <= 3 concurrent legs, <= 21d (504h) hard hold cap, realistic 500 USDT Binance
  USD-M lot/min-notional feasibility (`BTC $100/0.001`, `ETH $20/0.001`, `SOL $5/0.01`),
  and <= 3.0x max gross leverage.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd
from quant_research.step4.lanes.common.eval_harness import (
    DEFAULT_COST_BP_PER_SIDE,
    HOUR_MS,
    MAX_HOLD_MS,
    FundingLedger,
    build_funding_ledger,
    causal_asof_join,
)
from quant_research.step4.lanes.common.l3_simulator import (
    BINANCE_USDM_FILTERS,
    DEFAULT_ACCOUNT_EQUITY_USDT,
    IntrabarOrder,
    L3SimulationResult,
    SymbolFilter,
    TieBreakMode,
    simulate_l3_portfolio,
)

SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
BREADTH_REQUIRED_COLS: tuple[str, ...] = ("pct_pos_ret_24h", "pct_pos_ret_72h")
EPS: float = 1e-12
_GK_COEFF_HL: float = 0.5
_GK_COEFF_CO: float = 2.0 * math.log(2.0) - 1.0
_SQRT_24: float = math.sqrt(24.0)

PolicyMode = Literal["t12_only", "t11_t12_netted", "ref_closed_q40_donchian"]


@dataclass(frozen=True, slots=True)
class C2PolicyConfig:
    """Immutable, freeze-ready configuration for C2 Majors PA/Vol L3 policy."""

    trial_id: str
    name: str
    mode: PolicyMode
    symbols: tuple[str, ...] = SYMBOLS
    weight_t11: float = 0.0
    weight_t12: float = 1.0
    t11_hold_bars: int = 336  # 14d <= 21d cap
    t12_hold_bars: int = 72  # 3d <= 21d cap
    max_hold_bars: int = 504  # 21d hard cap
    account_equity_usdt: float = DEFAULT_ACCOUNT_EQUITY_USDT
    target_daily_vol_pct: float = 0.012  # 1.2% daily vol per full-weight leg
    vol_lookback_bars: int = 168  # 7d causal trailing vol
    vol_floor_pct: float = 0.002
    max_leg_leverage: float = 1.0
    max_gross_leverage: float = 3.0
    max_margin_leverage: float = 5.0
    max_concurrent_legs: int = 3
    stop_loss_atr_mult: float | None = None
    trailing_stop_atr_mult: float | None = None
    stop_loss_min_pct: float = 0.04
    stop_loss_max_pct: float = 0.25
    trailing_stop_min_pct: float = 0.05
    trailing_stop_max_pct: float = 0.30
    enable_right_tail_extension: bool = False
    extension_max_hold_bars: int = 168  # 7d right-tail extension cap (<= 21d)
    extension_min_profit_atr: float = 0.5

    def validate(self) -> None:
        if self.max_concurrent_legs < 1 or self.max_concurrent_legs > 3:
            raise ValueError(f"max_concurrent_legs must be in [1, 3], got {self.max_concurrent_legs}")
        if self.max_hold_bars * HOUR_MS > MAX_HOLD_MS:
            raise ValueError(f"max_hold_bars={self.max_hold_bars} exceeds 21d (504h) hard cap")
        if self.t11_hold_bars > self.max_hold_bars or self.t12_hold_bars > self.max_hold_bars:
            raise ValueError("Sleeve hold_bars cannot exceed max_hold_bars")
        if self.extension_max_hold_bars > self.max_hold_bars:
            raise ValueError("extension_max_hold_bars cannot exceed max_hold_bars")
        if self.max_gross_leverage > 3.0 + 1e-12:
            raise ValueError(f"max_gross_leverage={self.max_gross_leverage} exceeds 3.0x cap")
        if self.account_equity_usdt <= 0.0 or self.target_daily_vol_pct <= 0.0:
            raise ValueError("account_equity_usdt and target_daily_vol_pct must be > 0")


# Pre-registered L3 Trial Configs (T23, T24; T25 configured on stronger of T23/T24).
CONFIG_T23 = C2PolicyConfig(
    trial_id="T23",
    name="T12_BREADTH_VOL_EXP_L3_VOL_PARITY",
    mode="t12_only",
    weight_t11=0.0,
    weight_t12=1.0,
    t12_hold_bars=72,
    target_daily_vol_pct=0.012,
    max_leg_leverage=1.0,
    max_gross_leverage=3.0,
    max_concurrent_legs=3,
)

CONFIG_T24 = C2PolicyConfig(
    trial_id="T24",
    name="T11_T12_NETTED_50_50_L3_VOL_PARITY",
    mode="t11_t12_netted",
    weight_t11=0.5,
    weight_t12=0.5,
    t11_hold_bars=336,
    t12_hold_bars=72,
    target_daily_vol_pct=0.012,
    max_leg_leverage=1.0,
    max_gross_leverage=3.0,
    max_concurrent_legs=3,
)

# Reference closed Q40+Donchian baseline strictly for structural distinctness check (NOT a trial).
CONFIG_REF_CLOSED_Q40_DONCHIAN = C2PolicyConfig(
    trial_id="REF_CLOSED",
    name="REF_CLOSED_Q40_DONCHIAN_L3_VOL_PARITY",
    mode="ref_closed_q40_donchian",
    weight_t11=0.0,
    weight_t12=0.0,
    t11_hold_bars=336,
    target_daily_vol_pct=0.012,
    max_leg_leverage=1.0,
    max_gross_leverage=3.0,
    max_concurrent_legs=3,
)


def make_t25_payoff_config(base: C2PolicyConfig) -> C2PolicyConfig:
    """Construct pre-registered T25 payoff upgrade on top of the stronger of T23/T24.

    Payoff engineering:
    - Protective causal Daily-ATR stop-loss: `3.5 * Daily_ATR` (clipped to [4%, 25%]).
    - Causal right-tail trailing stop: `4.0 * Daily_ATR` (clipped to [5%, 30%]).
    - Causal right-tail extension on T12 legs: extends winners beyond 72h up to 168h (<=21d)
      ONLY while causally in profit >= 0.5 * Daily_ATR and no opposite flip.
    """
    return C2PolicyConfig(
        trial_id="T25",
        name=f"{base.trial_id}_PAYOFF_ATR_SL3P5_TR4P0_EXT7D",
        mode=base.mode,
        symbols=base.symbols,
        weight_t11=base.weight_t11,
        weight_t12=base.weight_t12,
        t11_hold_bars=base.t11_hold_bars,
        t12_hold_bars=base.t12_hold_bars,
        max_hold_bars=base.max_hold_bars,
        account_equity_usdt=base.account_equity_usdt,
        target_daily_vol_pct=base.target_daily_vol_pct,
        vol_lookback_bars=base.vol_lookback_bars,
        vol_floor_pct=base.vol_floor_pct,
        max_leg_leverage=base.max_leg_leverage,
        max_gross_leverage=base.max_gross_leverage,
        max_margin_leverage=base.max_margin_leverage,
        max_concurrent_legs=base.max_concurrent_legs,
        stop_loss_atr_mult=3.5,
        trailing_stop_atr_mult=4.0,
        stop_loss_min_pct=0.04,
        stop_loss_max_pct=0.25,
        trailing_stop_min_pct=0.05,
        trailing_stop_max_pct=0.30,
        enable_right_tail_extension=True,
        extension_max_hold_bars=168,
        extension_min_profit_atr=0.5,
    )


CONFIG_T25 = make_t25_payoff_config(CONFIG_T23)

# Frozen C2 winner selected on Discovery (T23 beat T24 on MTM Net/DD, MaxDD%, BE, 500 USDT skip%;
# T25 rejected by pre-registered gate for worsening MaxDD% 35.10%->44.80% and Net/DD 5.68->4.98).
FROZEN_C2_CONFIG: C2PolicyConfig = CONFIG_T23

TRIAL_CONFIGS: dict[str, C2PolicyConfig] = {
    "T23": CONFIG_T23,
    "T24": CONFIG_T24,
    "T25": CONFIG_T25,
}


def prepare_hourly_perp_bars(ohlcv_df: pd.DataFrame) -> pd.DataFrame:
    """Normalize 5m or 1h perp OHLCV into causal 1h bars with exact 5m HF vol estimators.

    Strictly causal: every 5m return uses only consecutive 5m bars (`dt <= 10m` gap-masked),
    and `available_ms = max(close_ms, max_subbar_available_ms)`.
    """
    required = {"open_ms", "open", "high", "low", "close"}
    missing = required - set(ohlcv_df.columns)
    if missing:
        raise ValueError(f"ohlcv_df missing required columns: {sorted(missing)}")
    if ohlcv_df.empty:
        return pd.DataFrame(
            columns=[
                "open_ms",
                "close_ms",
                "available_ms",
                "decision_ms",
                "open",
                "high",
                "low",
                "close",
                "rv_5m",
                "gk_5m",
            ]
        )

    df = (
        ohlcv_df.copy()
        .assign(open_ms=lambda d: pd.to_numeric(d["open_ms"], errors="raise").astype("int64"))
        .sort_values("open_ms", kind="mergesort")
        .drop_duplicates("open_ms", keep="last")
        .reset_index(drop=True)
    )
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="raise").astype("float64")

    step_ms = int(np.median(np.diff(df["open_ms"].to_numpy(dtype="int64")))) if len(df) > 1 else HOUR_MS
    if "available_ms" not in df.columns:
        df["available_ms"] = (
            pd.to_numeric(df["close_ms"], errors="raise").astype("int64")
            if "close_ms" in df.columns
            else df["open_ms"] + step_ms
        )
    else:
        df["available_ms"] = pd.to_numeric(df["available_ms"], errors="raise").astype("int64")

    if step_ms < HOUR_MS:
        # 5m (or sub-hourly) perp klines -> exact 1h aggregation with 5m RV & Garman-Klass.
        c = df["close"].to_numpy(dtype="float64")
        o = df["open"].to_numpy(dtype="float64")
        h = df["high"].to_numpy(dtype="float64")
        lo = df["low"].to_numpy(dtype="float64")
        oms = df["open_ms"].to_numpy(dtype="int64")

        log_c = np.log(np.maximum(c, EPS))
        r_sub = np.zeros(len(c), dtype="float64")
        if len(c) > 1:
            dt_ms = np.diff(oms)
            max_gap = max(2 * step_ms, 600_000)
            r_sub[1:] = np.where(dt_ms <= max_gap, np.diff(log_c), 0.0)

        hl = np.log(np.maximum(h, EPS) / np.maximum(lo, EPS))
        co = np.log(np.maximum(c, EPS) / np.maximum(o, EPS))
        gk_sub = np.maximum(_GK_COEFF_HL * hl * hl - _GK_COEFF_CO * co * co, 0.0)

        df["bar_open_ms"] = (oms // HOUR_MS) * HOUR_MS
        df["rv_5m"] = r_sub * r_sub
        df["gk_5m"] = gk_sub
        agg = (
            df.groupby("bar_open_ms", sort=True)
            .agg(
                open=("open", "first"),
                high=("high", "max"),
                low=("low", "min"),
                close=("close", "last"),
                rv_5m=("rv_5m", "sum"),
                gk_5m=("gk_5m", "sum"),
                max_avail_ms=("available_ms", "max"),
            )
            .reset_index()
            .rename(columns={"bar_open_ms": "open_ms"})
        )
        agg["close_ms"] = agg["open_ms"] + HOUR_MS
        agg["available_ms"] = np.maximum(
            agg["close_ms"].to_numpy(dtype="int64"),
            agg["max_avail_ms"].to_numpy(dtype="int64"),
        )
        agg["decision_ms"] = agg["available_ms"]
        return agg.drop(columns=["max_avail_ms"]).reset_index(drop=True)

    # Already 1h bars: keep exact rv_5m / gk_5m if provided, otherwise causal 1h fallback.
    out = pd.DataFrame(
        {
            "open_ms": df["open_ms"],
            "close_ms": (
                pd.to_numeric(df["close_ms"], errors="raise").astype("int64")
                if "close_ms" in df.columns
                else df["open_ms"] + HOUR_MS
            ),
            "available_ms": df["available_ms"],
            "open": df["open"],
            "high": df["high"],
            "low": df["low"],
            "close": df["close"],
        }
    )
    out["available_ms"] = np.maximum(
        out["close_ms"].to_numpy(dtype="int64"),
        out["available_ms"].to_numpy(dtype="int64"),
    )
    out["decision_ms"] = out["available_ms"]
    if "rv_5m" in df.columns and "gk_5m" in df.columns:
        out["rv_5m"] = pd.to_numeric(df["rv_5m"], errors="raise").astype("float64")
        out["gk_5m"] = pd.to_numeric(df["gk_5m"], errors="raise").astype("float64")
    else:
        c = out["close"].to_numpy(dtype="float64")
        o = out["open"].to_numpy(dtype="float64")
        h = out["high"].to_numpy(dtype="float64")
        lo = out["low"].to_numpy(dtype="float64")
        log_c = np.log(np.maximum(c, EPS))
        r1 = np.zeros(len(c), dtype="float64")
        if len(c) > 1:
            r1[1:] = np.diff(log_c)
        hl = np.log(np.maximum(h, EPS) / np.maximum(lo, EPS))
        co = np.log(np.maximum(c, EPS) / np.maximum(o, EPS))
        out["rv_5m"] = r1 * r1
        out["gk_5m"] = np.maximum(_GK_COEFF_HL * hl * hl - _GK_COEFF_CO * co * co, 0.0)
    return out.reset_index(drop=True)


def compute_pa_vol_features(
    bars_1h: pd.DataFrame,
    breadth_df: pd.DataFrame | None = None,
    *,
    symbol: str = "SYM",
    vol_lookback_bars: int = 168,
    vol_floor_pct: float = 0.002,
) -> pd.DataFrame:
    """Compute strictly causal PA/Vol features and T11/T12 signals on 1h perp bars.

    Every value at row k depends strictly on data with `available_ms <= decision_ms[k]`.
    Uses ZERO `oi_metrics` and ZERO spot columns.
    """
    df = bars_1h.copy()
    if df.empty:
        return df

    close = df["close"].to_numpy(dtype="float64")
    high = df["high"].to_numpy(dtype="float64")
    low = df["low"].to_numpy(dtype="float64")

    log_c = pd.Series(np.log(np.maximum(close, EPS)), index=df.index)
    r_1h = log_c.diff()
    abs_r = r_1h.abs()

    # Multi-horizon causal log returns
    df["ret_12h"] = log_c.diff(12)
    df["ret_24h"] = log_c.diff(24)

    # 5m RV & Garman-Klass term structure (exact L2 T11/T12 formulas)
    rv_5m = pd.Series(df["rv_5m"].to_numpy(dtype="float64"), index=df.index)
    gk_5m = pd.Series(df["gk_5m"].to_numpy(dtype="float64"), index=df.index)
    rv_12h = rv_5m.rolling(12, min_periods=12).sum()
    rv_24h = rv_5m.rolling(24, min_periods=24).sum()
    rv_168h = rv_5m.rolling(168, min_periods=84).sum()
    gk_12h = gk_5m.rolling(12, min_periods=12).sum()
    gk_168h = gk_5m.rolling(168, min_periods=84).sum()

    scale_12_168 = 12.0 / 168.0
    scale_24_168 = 24.0 / 168.0
    df["rv_term_12_168"] = np.sqrt(
        np.maximum(rv_12h, 0.0) / (np.maximum(rv_168h, 0.0) * scale_12_168 + EPS)
    )
    df["rv_term_24_168"] = np.sqrt(
        np.maximum(rv_24h, 0.0) / (np.maximum(rv_168h, 0.0) * scale_24_168 + EPS)
    )
    df["gk_term_12_168"] = np.sqrt(
        np.maximum(gk_12h, 0.0) / (np.maximum(gk_168h, 0.0) * scale_12_168 + EPS)
    )
    df["rv_term_prior_min_48h"] = df["rv_term_12_168"].shift(12).rolling(48, min_periods=24).min()
    df["gk_term_prior_min_48h"] = df["gk_term_12_168"].shift(12).rolling(48, min_periods=24).min()

    # Close-Location Value (12h) & Kaufman Efficiency Ratios (12h, 24h)
    hi_12 = pd.Series(high, index=df.index).rolling(12, min_periods=12).max()
    lo_12 = pd.Series(low, index=df.index).rolling(12, min_periods=12).min()
    df["clv_12h"] = (2.0 * close - hi_12 - lo_12) / (hi_12 - lo_12 + EPS)

    df["er_12h"] = df["ret_12h"].abs() / (abs_r.rolling(12, min_periods=12).sum() + EPS)
    df["er_24h"] = df["ret_24h"].abs() / (abs_r.rolling(24, min_periods=24).sum() + EPS)

    # Strictly causal 7d trailing daily vol AT decision bar k (uses closes <= k;
    # fills at k+1 open so identically equals eval_harness._compute_causal_daily_vol[k+1]).
    roll_std = r_1h.rolling(
        max(2, vol_lookback_bars),
        min_periods=max(6, vol_lookback_bars // 4),
    ).std()
    dec_vol = (roll_std * _SQRT_24).to_numpy(dtype="float64")
    df["decision_daily_vol"] = np.where(
        np.isfinite(dec_vol) & (dec_vol > vol_floor_pct),
        dec_vol,
        float(vol_floor_pct),
    )

    # Strictly causal Daily ATR% at decision bar k (Wilder 168h EMA of 1h TR * sqrt(24) / close).
    s_high = pd.Series(high, index=df.index)
    s_low = pd.Series(low, index=df.index)
    s_close = pd.Series(close, index=df.index)
    prev_close = s_close.shift(1)
    tr_1h = pd.concat(
        [
            s_high - s_low,
            (s_high - prev_close).abs(),
            (s_low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_1h_168 = tr_1h.ewm(alpha=1.0 / 168.0, adjust=False, min_periods=24).mean()
    daily_atr_pct = ((atr_1h_168 * _SQRT_24) / np.maximum(close, EPS)).to_numpy(dtype="float64")
    df["daily_atr_pct"] = np.where(
        np.isfinite(daily_atr_pct) & (daily_atr_pct > vol_floor_pct),
        daily_atr_pct,
        df["decision_daily_vol"].to_numpy(dtype="float64"),
    )

    # Strictly causal as-of join of 24-symbol PIT breadth (ONLY ret_24h & ret_72h breadth; zero OI/spot).
    if breadth_df is not None and not breadth_df.empty:
        avail_cols = [c for c in BREADTH_REQUIRED_COLS if c in breadth_df.columns]
        if avail_cols:
            df = causal_asof_join(
                df,
                breadth_df[["available_ms", *avail_cols]],
                decision_col="decision_ms",
                feature_avail_col="available_ms",
                feature_cols=avail_cols,
                tolerance_ms=4 * HOUR_MS,
                feature_avail_out_col="breadth_available_ms",
                label=f"{symbol}_breadth_1h",
                allow_null_feature=True,
            )
    for col in BREADTH_REQUIRED_COLS:
        if col not in df.columns:
            df[col] = np.nan

    # Exact L2 survivor T11 signal: A_RV_TERM_CLV
    n = len(df)
    sig_t11 = np.zeros(n, dtype="int8")
    quiet_prior = (df["rv_term_prior_min_48h"] < 0.78) | (df["gk_term_prior_min_48h"] < 0.78)
    expanding = (df["rv_term_12_168"] > 1.15) & (df["gk_term_12_168"] > 1.10)
    clean_er = df["er_12h"] >= 0.42
    t11_long = quiet_prior & expanding & clean_er & (df["clv_12h"] >= 0.50) & (df["ret_12h"] > 0.0)
    t11_short = quiet_prior & expanding & clean_er & (df["clv_12h"] <= -0.50) & (df["ret_12h"] < 0.0)
    sig_t11[t11_long.fillna(False).to_numpy(dtype="bool")] = 1
    sig_t11[t11_short.fillna(False).to_numpy(dtype="bool")] = -1
    df["sig_t11"] = sig_t11

    # Exact L2 survivor T12 signal: E_BREADTH_VOL_EXP
    sig_t12 = np.zeros(n, dtype="int8")
    e_vol = (df["rv_term_24_168"] >= 1.05) & (df["er_24h"] >= 0.35)
    t12_long = (
        e_vol
        & (df["pct_pos_ret_24h"] >= 0.72)
        & (df["pct_pos_ret_72h"] >= 0.62)
        & (df["ret_24h"] > 0.0)
    )
    t12_short = (
        e_vol
        & (df["pct_pos_ret_24h"] <= 0.28)
        & (df["pct_pos_ret_72h"] <= 0.38)
        & (df["ret_24h"] < 0.0)
    )
    sig_t12[t12_long.fillna(False).to_numpy(dtype="bool")] = 1
    sig_t12[t12_short.fillna(False).to_numpy(dtype="bool")] = -1
    df["sig_t12"] = sig_t12

    # Diagnostic-only closed reference baseline: Q40 vol compression + 24h Donchian
    rv_24_q40 = rv_24h.rolling(336, min_periods=168).quantile(0.40)
    prior_comp_q40 = rv_24h.shift(1) <= rv_24_q40.shift(1)
    donch_hi = s_high.shift(1).rolling(24, min_periods=24).max()
    donch_lo = s_low.shift(1).rolling(24, min_periods=24).min()
    ref_sig = np.zeros(n, dtype="int8")
    ref_sig[(prior_comp_q40 & (s_close > donch_hi)).fillna(False).to_numpy(dtype="bool")] = 1
    ref_sig[(prior_comp_q40 & (s_close < donch_lo)).fillna(False).to_numpy(dtype="bool")] = -1
    df["sig_ref_closed_q40_donchian"] = ref_sig

    return df


def build_funding_ledgers(
    funding_by_symbol: Mapping[str, FundingLedger | pd.DataFrame] | None,
    mark_klines_by_symbol: Mapping[str, pd.DataFrame] | None = None,
) -> dict[str, FundingLedger]:
    """Normalize funding inputs into exact mark_klines-joined FundingLedger objects."""
    if funding_by_symbol is None:
        return {}
    out: dict[str, FundingLedger] = {}
    for sym, obj in funding_by_symbol.items():
        if isinstance(obj, FundingLedger):
            out[sym] = obj
        elif isinstance(obj, pd.DataFrame):
            if "mark_price" in obj.columns and obj["mark_price"].notna().any():
                out[sym] = FundingLedger(obj)
            elif mark_klines_by_symbol is not None and sym in mark_klines_by_symbol:
                out[sym] = FundingLedger(
                    build_funding_ledger(obj, mark_klines_by_symbol[sym], strict_mark_match=False)
                )
            else:
                out[sym] = FundingLedger(obj)
    return out


def build_symbol_panels(
    ohlcv_by_symbol: Mapping[str, pd.DataFrame],
    breadth_df: pd.DataFrame | None = None,
    *,
    config: C2PolicyConfig = CONFIG_T23,
    eval_start_ms: int | None = None,
    eval_end_ms: int | None = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """Build causal hourly feature panels (with warmup) and sliced eval bars per symbol."""
    config.validate()
    panels_eval: dict[str, pd.DataFrame] = {}
    bars_eval: dict[str, pd.DataFrame] = {}

    for sym in config.symbols:
        if sym not in ohlcv_by_symbol:
            raise KeyError(f"Missing OHLCV DataFrame for symbol '{sym}'")
        b1h = prepare_hourly_perp_bars(ohlcv_by_symbol[sym])
        feat = compute_pa_vol_features(
            b1h,
            breadth_df=breadth_df,
            symbol=sym,
            vol_lookback_bars=config.vol_lookback_bars,
            vol_floor_pct=config.vol_floor_pct,
        )
        mask = np.ones(len(feat), dtype=bool)
        oms = feat["open_ms"].to_numpy(dtype="int64")
        if eval_start_ms is not None:
            mask &= oms >= int(eval_start_ms)
        if eval_end_ms is not None:
            mask &= oms < int(eval_end_ms)
        ev = feat.loc[mask].reset_index(drop=True)
        panels_eval[sym] = ev
        bars_eval[sym] = ev[["open_ms", "close_ms", "open", "high", "low", "close"]].copy()
    return panels_eval, bars_eval


def _sleeve_desired_position(
    dec_ms: np.ndarray,
    sig: np.ndarray,
    close: np.ndarray,
    daily_atr_pct: np.ndarray,
    *,
    hold_bars: int,
    max_hold_bars: int,
    enable_right_tail_extension: bool = False,
    extension_max_hold_bars: int = 168,
    extension_min_profit_atr: float = 0.5,
) -> np.ndarray:
    """Strictly causal bar-by-bar desired position in {-1, 0, +1} matching L2 hold/flip rules.

    Optional right-tail extension holds past `hold_bars` up to `extension_max_hold_bars` (<= 21d)
    ONLY while `side * (close[k] - entry_close) / entry_close >= extension_min_profit_atr * entry_atr`.
    """
    n = len(dec_ms)
    pos = np.zeros(n, dtype="int8")
    base_hold_ms = min(int(hold_bars), int(max_hold_bars)) * HOUR_MS
    ext_cap_ms = (
        min(int(extension_max_hold_bars), int(max_hold_bars)) * HOUR_MS
        if enable_right_tail_extension
        else base_hold_ms
    )

    active_side = 0
    entry_dec = -1
    entry_close = 0.0
    entry_atr = 0.0

    for i in range(n):
        t = int(dec_ms[i])
        s = int(sig[i])

        if active_side != 0:
            elapsed = t - entry_dec
            if elapsed >= ext_cap_ms:
                active_side = 0
            elif elapsed >= base_hold_ms:
                if enable_right_tail_extension and entry_close > 0.0:
                    profit_pct = float(active_side) * (float(close[i]) - entry_close) / entry_close
                    if profit_pct < float(extension_min_profit_atr) * entry_atr:
                        active_side = 0
                else:
                    active_side = 0

        if active_side == 0:
            if s != 0:
                active_side = s
                entry_dec = t
                entry_close = float(close[i])
                entry_atr = float(daily_atr_pct[i])
        elif s == -active_side:
            active_side = s
            entry_dec = t
            entry_close = float(close[i])
            entry_atr = float(daily_atr_pct[i])

        pos[i] = active_side
    return pos


def _stop_levels_for_bar(
    atr_pct: float,
    config: C2PolicyConfig,
) -> tuple[float, float]:
    """Compute causal (stop_loss_pct, trailing_stop_pct) for an entry bar."""
    sl = np.nan
    tr = np.nan
    if config.stop_loss_atr_mult is not None and config.stop_loss_atr_mult > 0.0:
        sl = float(
            np.clip(
                float(config.stop_loss_atr_mult) * atr_pct,
                config.stop_loss_min_pct,
                config.stop_loss_max_pct,
            )
        )
    if config.trailing_stop_atr_mult is not None and config.trailing_stop_atr_mult > 0.0:
        tr = float(
            np.clip(
                float(config.trailing_stop_atr_mult) * atr_pct,
                config.trailing_stop_min_pct,
                config.trailing_stop_max_pct,
            )
        )
    return sl, tr


def _weight_series_to_intents(
    sleeve: str,
    symbol: str,
    panel: pd.DataFrame,
    target_weight: np.ndarray,
    config: C2PolicyConfig,
) -> list[dict[str, Any]]:
    """Convert a causal per-bar target weight series into non-overlapping single-leg intents.

    Enforces:
    - <= 1 concurrent leg per symbol (so <= 3 legs across BTC/ETH/SOL).
    - Cumulative continuous same-side holding strictly <= max_hold_bars (<= 21d hard cap).
    - Strictly causal `entry_vol_pct`, `priority`, `stop_loss_pct`, and `trailing_stop_pct`.
    """
    dec_ms = panel["decision_ms"].to_numpy(dtype="int64")
    vol_arr = panel["decision_daily_vol"].to_numpy(dtype="float64")
    atr_arr = panel["daily_atr_pct"].to_numpy(dtype="float64")
    ret24 = panel["ret_24h"].fillna(0.0).to_numpy(dtype="float64")
    max_hold_ms = int(config.max_hold_bars) * HOUR_MS

    rows: list[dict[str, Any]] = []
    n = len(dec_ms)
    idx = 0

    cur_w = 0.0
    cur_entry_i = -1
    cur_entry_dec = -1
    same_side_origin_dec = -1

    def _emit(entry_i: int, exit_dec: int, weight_val: float) -> None:
        nonlocal idx
        side = 1 if weight_val > 0.0 else -1
        ev = float(vol_arr[entry_i])
        atr = float(atr_arr[entry_i])
        sl_pct, tr_pct = _stop_levels_for_bar(atr, config)
        prio = float(abs(ret24[entry_i]) / max(ev, config.vol_floor_pct))
        rows.append(
            {
                "intent_id": f"{sleeve}:{symbol}:{idx}",
                "sleeve": sleeve,
                "symbol": symbol,
                "decision_ms": int(dec_ms[entry_i]),
                "exit_decision_ms": int(exit_dec),
                "side": int(side),
                "raw_weight": float(abs(weight_val)),
                "priority": prio,
                "entry_vol_pct": ev,
                "stop_loss_pct": sl_pct,
                "take_profit_pct": np.nan,
                "trailing_stop_pct": tr_pct,
            }
        )
        idx += 1

    for i in range(n):
        t = int(dec_ms[i])
        w = float(target_weight[i])

        # Enforce hard cumulative same-side 21d cap even across weight step changes.
        if cur_w != 0.0 and same_side_origin_dec >= 0 and (t - same_side_origin_dec) >= max_hold_ms:
            cap_exit = min(t, cur_entry_dec + max_hold_ms)
            _emit(cur_entry_i, cap_exit, cur_w)
            cur_w = 0.0
            cur_entry_i = -1
            cur_entry_dec = -1
            same_side_origin_dec = -1
            # Do not immediately re-open on the exact same cap bar if target didn't flip;
            # wait for a fresh state transition or opposite flip.
            continue

        if abs(w - cur_w) > 1e-12:
            if cur_w != 0.0:
                _emit(cur_entry_i, t, cur_w)
            if w != 0.0:
                prev_side = 1 if cur_w > 0.0 else (-1 if cur_w < 0.0 else 0)
                new_side = 1 if w > 0.0 else -1
                if new_side != prev_side or same_side_origin_dec < 0:
                    same_side_origin_dec = t
                cur_w = w
                cur_entry_i = i
                cur_entry_dec = t
            else:
                cur_w = 0.0
                cur_entry_i = -1
                cur_entry_dec = -1
                same_side_origin_dec = -1

    if cur_w != 0.0:
        final_exit = min(int(dec_ms[-1]) + HOUR_MS, cur_entry_dec + max_hold_ms)
        _emit(cur_entry_i, final_exit, cur_w)

    return rows


def generate_intents(
    panels_by_symbol: Mapping[str, pd.DataFrame],
    config: C2PolicyConfig,
) -> pd.DataFrame:
    """Generate deterministic causal L3 intents from per-symbol feature panels."""
    config.validate()
    cols = [
        "intent_id",
        "sleeve",
        "symbol",
        "decision_ms",
        "exit_decision_ms",
        "side",
        "raw_weight",
        "priority",
        "entry_vol_pct",
        "stop_loss_pct",
        "take_profit_pct",
        "trailing_stop_pct",
    ]
    all_rows: list[dict[str, Any]] = []

    for sym in config.symbols:
        panel = panels_by_symbol[sym]
        if panel.empty:
            continue
        dec_ms = panel["decision_ms"].to_numpy(dtype="int64")
        close = panel["close"].to_numpy(dtype="float64")
        atr = panel["daily_atr_pct"].to_numpy(dtype="float64")

        if config.mode == "t12_only":
            pos_t12 = _sleeve_desired_position(
                dec_ms,
                panel["sig_t12"].to_numpy(dtype="int8"),
                close,
                atr,
                hold_bars=config.t12_hold_bars,
                max_hold_bars=config.max_hold_bars,
                enable_right_tail_extension=config.enable_right_tail_extension,
                extension_max_hold_bars=config.extension_max_hold_bars,
                extension_min_profit_atr=config.extension_min_profit_atr,
            )
            w_target = float(config.weight_t12) * pos_t12.astype("float64")
            sleeve_name = "T12_BREADTH_VOL_EXP"
        elif config.mode == "t11_t12_netted":
            pos_t11 = _sleeve_desired_position(
                dec_ms,
                panel["sig_t11"].to_numpy(dtype="int8"),
                close,
                atr,
                hold_bars=config.t11_hold_bars,
                max_hold_bars=config.max_hold_bars,
                enable_right_tail_extension=False,
            )
            pos_t12 = _sleeve_desired_position(
                dec_ms,
                panel["sig_t12"].to_numpy(dtype="int8"),
                close,
                atr,
                hold_bars=config.t12_hold_bars,
                max_hold_bars=config.max_hold_bars,
                enable_right_tail_extension=config.enable_right_tail_extension,
                extension_max_hold_bars=config.extension_max_hold_bars,
                extension_min_profit_atr=config.extension_min_profit_atr,
            )
            w_target = (
                float(config.weight_t11) * pos_t11.astype("float64")
                + float(config.weight_t12) * pos_t12.astype("float64")
            )
            sleeve_name = "C2_NET_PA_VOL"
        elif config.mode == "ref_closed_q40_donchian":
            pos_ref = _sleeve_desired_position(
                dec_ms,
                panel["sig_ref_closed_q40_donchian"].to_numpy(dtype="int8"),
                close,
                atr,
                hold_bars=config.t11_hold_bars,
                max_hold_bars=config.max_hold_bars,
                enable_right_tail_extension=False,
            )
            w_target = pos_ref.astype("float64")
            sleeve_name = "REF_CLOSED_Q40_DONCHIAN"
        else:
            raise ValueError(f"Unknown policy mode: {config.mode!r}")

        all_rows.extend(_weight_series_to_intents(sleeve_name, sym, panel, w_target, config))

    if not all_rows:
        return pd.DataFrame(columns=cols)
    return (
        pd.DataFrame(all_rows, columns=cols)
        .sort_values(["decision_ms", "symbol", "intent_id"], kind="mergesort")
        .reset_index(drop=True)
    )


def build_simulator_kwargs(
    config: C2PolicyConfig,
    *,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    adverse_funding_mult: float = 1.0,
    feasible_500_mode: bool = True,
    tie_break_mode: TieBreakMode = "priority_desc",
    intrabar_order: IntrabarOrder = "adverse_first",
    symbol_filters: dict[str, SymbolFilter] | None = None,
) -> dict[str, Any]:
    """Return canonical `simulate_l3_portfolio` keyword arguments for this config."""
    config.validate()
    return {
        "account_equity_usdt": config.account_equity_usdt,
        "base_notional_usdt": config.account_equity_usdt,
        "cost_bp_per_side": float(cost_bp_per_side),
        "adverse_funding_mult": float(adverse_funding_mult),
        "max_hold_ms": int(config.max_hold_bars) * HOUR_MS,
        "max_concurrent_legs": config.max_concurrent_legs,
        "tie_break_mode": tie_break_mode,
        "intrabar_order": intrabar_order,
        "sizing_mode": "vol_target",
        "target_daily_vol_pct": config.target_daily_vol_pct,
        "vol_lookback_bars": config.vol_lookback_bars,
        "vol_floor_pct": config.vol_floor_pct,
        "max_leg_leverage": config.max_leg_leverage,
        "max_gross_leverage": config.max_gross_leverage,
        "max_margin_leverage": config.max_margin_leverage,
        "feasible_500_mode": bool(feasible_500_mode),
        "symbol_filters": BINANCE_USDM_FILTERS if symbol_filters is None else symbol_filters,
        "allow_same_sleeve_symbol_overlap": False,
    }


def run_policy(
    ohlcv_by_symbol: Mapping[str, pd.DataFrame],
    funding_by_symbol: Mapping[str, FundingLedger | pd.DataFrame] | None,
    breadth_df: pd.DataFrame | None,
    *,
    mark_klines_by_symbol: Mapping[str, pd.DataFrame] | None = None,
    eval_start_ms: int | None = None,
    eval_end_ms: int | None = None,
    config: C2PolicyConfig = FROZEN_C2_CONFIG,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    adverse_funding_mult: float = 1.0,
    feasible_500_mode: bool = True,
    tie_break_mode: TieBreakMode = "priority_desc",
    intrabar_order: IntrabarOrder = "adverse_first",
) -> L3SimulationResult:
    """Single freeze-ready entrypoint to run C2 policy on any tier's DataFrames."""
    panels_eval, bars_eval = build_symbol_panels(
        ohlcv_by_symbol,
        breadth_df=breadth_df,
        config=config,
        eval_start_ms=eval_start_ms,
        eval_end_ms=eval_end_ms,
    )
    intents = generate_intents(panels_eval, config)
    ledgers = build_funding_ledgers(funding_by_symbol, mark_klines_by_symbol)
    sim_kw = build_simulator_kwargs(
        config,
        cost_bp_per_side=cost_bp_per_side,
        adverse_funding_mult=adverse_funding_mult,
        feasible_500_mode=feasible_500_mode,
        tie_break_mode=tie_break_mode,
        intrabar_order=intrabar_order,
    )
    return simulate_l3_portfolio(
        bars_eval,
        intents,
        funding_by_symbol=ledgers,
        **sim_kw,
    )
