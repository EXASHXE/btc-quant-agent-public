"""Compact causal feature registry and representative deterministic feature set."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

import numpy as np
import pandas as pd

from .._common import DAY, HOUR, ResearchError, digest, jsonable
from ..funding import Cadence
from ..records import LookaheadError
from .contracts import DEFAULT_FUNDING_INTERVAL_HOURS

FEATURE_STORE_SCHEMA_VERSION = "QUANT_ML_FEATURE_STORE_V1"
FEATURE_REGISTRY_VERSION = "v1.1.0"

REGIME_STATE_LABELS: Mapping[float, str] = MappingProxyType(
    {
        1.0: "TREND",
        0.0: "TRANSITION",
        -1.0: "RANGE",
    }
)
VOL_OVERLAY_LABELS: Mapping[float, str] = MappingProxyType(
    {
        1.0: "HIGH_VOL",
        0.0: "NORMAL_VOL",
        -1.0: "LOW_VOL",
    }
)

FeatureCategory = Literal[
    "price_technical",
    "volatility",
    "volume_liquidity",
    "derivatives",
    "cross_asset",
    "regime",
]

FEATURE_CATEGORIES: tuple[FeatureCategory, ...] = (
    "price_technical",
    "volatility",
    "volume_liquidity",
    "derivatives",
    "cross_asset",
    "regime",
)


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    """Declarative metadata + pure causal compute contract for one ML feature."""

    name: str
    category: FeatureCategory
    version: str
    required_columns: tuple[str, ...]
    min_warmup_bars: int
    unit: str
    description: str
    compute: Callable[[pd.DataFrame], pd.Series] = field(repr=False)
    optional_columns: tuple[str, ...] = ()
    required_sources: tuple[str, ...] = ()
    lookback_unit: str = "bars"
    notes: str = ""
    causal: bool = True

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ResearchError("FeatureSpec.name must be non-empty")
        if self.category not in FEATURE_CATEGORIES:
            raise ResearchError(f"Unsupported feature category: {self.category!r}")
        if not self.version or not self.version.strip():
            raise ResearchError("FeatureSpec.version must be non-empty")
        if type(self.min_warmup_bars) is not int or self.min_warmup_bars < 1:
            raise ResearchError("FeatureSpec.min_warmup_bars must be a positive integer")
        if not self.causal:
            raise ResearchError("Non-causal features are prohibited in the ML feature registry")
        object.__setattr__(self, "required_columns", tuple(self.required_columns))
        object.__setattr__(self, "optional_columns", tuple(self.optional_columns))
        object.__setattr__(self, "required_sources", tuple(self.required_sources))

    def metadata_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "category": self.category,
            "version": self.version,
            "required_columns": list(self.required_columns),
            "optional_columns": list(self.optional_columns),
            "required_sources": list(self.required_sources),
            "min_warmup_bars": self.min_warmup_bars,
            "lookback_unit": self.lookback_unit,
            "unit": self.unit,
            "description": self.description,
            "causal": self.causal,
        }
        if self.notes:
            payload["notes"] = self.notes
        return payload

    @property
    def spec_hash(self) -> str:
        return digest(jsonable(self.metadata_dict()))


@dataclass(frozen=True, slots=True)
class FeatureMatrixResult:
    """Computed feature DataFrame paired with skip reasons, missingness rates, and registry hash."""

    data: pd.DataFrame
    computed_features: tuple[str, ...]
    skipped_features: Mapping[str, str]
    missingness_rates: Mapping[str, float]
    registry_hash: str

    def summary(self) -> dict[str, Any]:
        return {
            "rows": len(self.data),
            "computed_count": len(self.computed_features),
            "computed_features": list(self.computed_features),
            "skipped_features": dict(self.skipped_features),
            "missingness_rates": {k: round(v, 6) for k, v in self.missingness_rates.items()},
            "registry_hash": self.registry_hash,
        }


class FeatureRegistry:
    """Compact registry for versioned, deterministic, strictly causal ML features."""

    def __init__(self, specs: Sequence[FeatureSpec] = ()) -> None:
        self._specs: dict[str, FeatureSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: FeatureSpec, *, replace: bool = False) -> None:
        if not replace and spec.name in self._specs:
            raise ResearchError(f"Feature already registered: {spec.name!r}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> FeatureSpec:
        spec = self._specs.get(name)
        if spec is None:
            raise ResearchError(f"Unknown feature: {name!r}")
        return spec

    def list(self, *, category: FeatureCategory | None = None) -> tuple[FeatureSpec, ...]:
        if category is not None and category not in FEATURE_CATEGORIES:
            raise ResearchError(f"Unknown feature category: {category!r}")
        return tuple(
            spec
            for spec in self._specs.values()
            if category is None or spec.category == category
        )

    def names(self, *, category: FeatureCategory | None = None) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.list(category=category))

    def categories(self) -> tuple[FeatureCategory, ...]:
        present = {spec.category for spec in self._specs.values()}
        return tuple(cat for cat in FEATURE_CATEGORIES if cat in present)

    @property
    def registry_hash(self) -> str:
        payload = [
            spec.metadata_dict()
            for _, spec in sorted(self._specs.items(), key=lambda kv: kv[0])
        ]
        return digest(jsonable(payload))

    def describe(self) -> list[dict[str, Any]]:
        return [
            {**spec.metadata_dict(), "spec_hash": spec.spec_hash}
            for spec in self._specs.values()
        ]

    def compute(
        self,
        df: pd.DataFrame,
        features: Sequence[str] | None = None,
        *,
        categories: Sequence[FeatureCategory] | None = None,
        on_missing: Literal["skip", "nan", "raise"] = "skip",
        include_keys: Sequence[str] = ("available_ms",),
    ) -> FeatureMatrixResult:
        """Compute selected features deterministically, adapting cleanly to missing input columns."""
        if on_missing not in {"skip", "nan", "raise"}:
            raise ResearchError(f"Unsupported on_missing policy: {on_missing!r}")

        if features is not None:
            selected = [self.get(name) for name in features]
        elif categories is not None:
            cat_set = set(categories)
            selected = [spec for spec in self._specs.values() if spec.category in cat_set]
        else:
            selected = list(self._specs.values())

        out_cols: dict[str, pd.Series] = {}
        for key in include_keys:
            if key in df.columns:
                out_cols[key] = df[key].reset_index(drop=True)

        base_df = df.reset_index(drop=True)
        computed: list[str] = []
        skipped: dict[str, str] = {}
        miss_rates: dict[str, float] = {}
        n = len(base_df)

        for spec in selected:
            missing_cols = [c for c in spec.required_columns if c not in base_df.columns]
            if missing_cols:
                reason = f"missing_columns:{','.join(missing_cols)}"
                if on_missing == "raise":
                    raise ResearchError(f"Cannot compute feature {spec.name!r}: {reason}")
                if on_missing == "skip":
                    skipped[spec.name] = reason
                    continue
                series = pd.Series(np.nan, index=base_df.index, dtype="float64")
                skipped[spec.name] = reason
            else:
                series = spec.compute(base_df)
                if len(series) != n:
                    raise ResearchError(
                        f"Feature {spec.name!r} returned length {len(series)}, expected {n}"
                    )
                series = pd.to_numeric(series, errors="coerce").astype("float64")
                series = series.replace([np.inf, -np.inf], np.nan).reset_index(drop=True)
                computed.append(spec.name)
            out_cols[spec.name] = series
            miss_rates[spec.name] = float(series.isna().mean()) if n > 0 else 0.0

        result_df = pd.DataFrame(out_cols)
        return FeatureMatrixResult(
            data=result_df,
            computed_features=tuple(computed),
            skipped_features=MappingProxyType(skipped),
            missingness_rates=MappingProxyType(miss_rates),
            registry_hash=self.registry_hash,
        )


# ---------------------------------------------------------------------------
# Causal Pure Vectorized Building Blocks
# ---------------------------------------------------------------------------


def _safe_log_ratio(num: pd.Series, den: pd.Series) -> pd.Series:
    a = pd.to_numeric(num, errors="coerce").astype("float64")
    b = pd.to_numeric(den, errors="coerce").astype("float64")
    valid = (a > 0) & (b > 0)
    out = pd.Series(np.nan, index=a.index, dtype="float64")
    out.loc[valid] = np.log(a.loc[valid] / b.loc[valid])
    return out


def _causal_ema(series: pd.Series, period: int) -> pd.Series:
    """Causal EMA seeded with the initial ``period``-bar SMA (matches ``causal.ema``)."""
    vals = pd.to_numeric(series, errors="coerce").to_numpy(dtype="float64", copy=False)
    n = len(vals)
    out = np.full(n, np.nan, dtype="float64")
    if n < period:
        return pd.Series(out, index=series.index, dtype="float64")
    alpha = 2.0 / (period + 1.0)
    # Seed at the first contiguous finite window of length `period`.
    seeded = False
    current = np.nan
    for idx in range(period - 1, n):
        if not seeded:
            window = vals[idx - period + 1 : idx + 1]
            if np.isfinite(window).all():
                current = float(window.mean())
                out[idx] = current
                seeded = True
        else:
            if np.isfinite(vals[idx]):
                current = current + alpha * (vals[idx] - current)
                out[idx] = current
            else:
                seeded = False
                current = np.nan
    return pd.Series(out, index=series.index, dtype="float64")


def _wilder_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Causal Wilder ATR matching ``quant_research.causal.atr_series``."""
    high = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype="float64", copy=False)
    low = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype="float64", copy=False)
    close = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype="float64", copy=False)
    n = len(close)
    out = np.full(n, np.nan, dtype="float64")
    if n <= period:
        return pd.Series(out, index=df.index, dtype="float64")
    tr = np.full(n, np.nan, dtype="float64")
    for idx in range(1, n):
        if np.isfinite(high[idx]) and np.isfinite(low[idx]) and np.isfinite(close[idx - 1]):
            tr[idx] = max(
                high[idx] - low[idx],
                abs(high[idx] - close[idx - 1]),
                abs(low[idx] - close[idx - 1]),
            )
    seeded = False
    current = np.nan
    for idx in range(period, n):
        if not seeded:
            window = tr[idx - period + 1 : idx + 1]
            if np.isfinite(window).all():
                current = float(window.mean())
                out[idx] = current
                seeded = True
        else:
            if np.isfinite(tr[idx]):
                current = ((period - 1.0) * current + tr[idx]) / period
                out[idx] = current
            else:
                seeded = False
                current = np.nan
    return pd.Series(out, index=df.index, dtype="float64")


# ---------------------------------------------------------------------------
# Representative Deterministic Features (6 Categories)
# ---------------------------------------------------------------------------


def _feat_log_return_1(df: pd.DataFrame) -> pd.Series:
    return _safe_log_ratio(df["close"], df["close"].shift(1))


def _feat_ema_stretch_atr_20(df: pd.DataFrame) -> pd.Series:
    ema20 = _causal_ema(df["close"], 20)
    atr14 = _wilder_atr(df, 14).replace(0.0, np.nan)
    return (df["close"] - ema20) / atr14


def _feat_donchian_pos_20(df: pd.DataFrame) -> pd.Series:
    roll_hi = df["high"].rolling(20, min_periods=20).max()
    roll_lo = df["low"].rolling(20, min_periods=20).min()
    span = (roll_hi - roll_lo).replace(0.0, np.nan)
    return (df["close"] - roll_lo) / span


def _feat_realized_vol_20(df: pd.DataFrame) -> pd.Series:
    ret = _feat_log_return_1(df)
    return ret.rolling(20, min_periods=20).std(ddof=1)


def _feat_atr_pct_14(df: pd.DataFrame) -> pd.Series:
    atr14 = _wilder_atr(df, 14)
    return atr14 / df["close"].replace(0.0, np.nan)


def _feat_bb_width_20(df: pd.DataFrame) -> pd.Series:
    sma20 = df["close"].rolling(20, min_periods=20).mean().replace(0.0, np.nan)
    std20 = df["close"].rolling(20, min_periods=20).std(ddof=0)
    return (4.0 * std20) / sma20


def _feat_taker_buy_imbalance(df: pd.DataFrame) -> pd.Series:
    qvol = pd.to_numeric(df["quote_volume"], errors="coerce").replace(0.0, np.nan)
    tbq = pd.to_numeric(df["taker_buy_quote_volume"], errors="coerce")
    return (2.0 * tbq - qvol) / qvol


def _feat_avg_ticket_usdt_rel_20(df: pd.DataFrame) -> pd.Series:
    # Inspired by 549d8353 Rank #1 microstructure feature: quote_volume / trade_count vs trailing median.
    qvol = pd.to_numeric(df["quote_volume"], errors="coerce").astype("float64")
    tcnt = pd.to_numeric(df["trade_count"], errors="coerce").astype("float64").replace(0.0, np.nan)
    ticket = qvol / tcnt
    med20 = ticket.rolling(20, min_periods=20).median().replace(0.0, np.nan)
    return ticket / med20


def _feat_amihud_illiquidity_20(df: pd.DataFrame) -> pd.Series:
    ret = _feat_log_return_1(df).abs()
    qvol = pd.to_numeric(df["quote_volume"], errors="coerce").replace(0.0, np.nan)
    ratio = (ret / qvol) * 1e6
    return ratio.rolling(20, min_periods=20).mean()


def _feat_perp_spot_basis_bps(df: pd.DataFrame) -> pd.Series:
    spot_close = pd.to_numeric(df["spot_close"], errors="coerce").replace(0.0, np.nan)
    return ((df["close"] - spot_close) / spot_close) * 10_000.0


def _feat_mark_index_basis_bps(df: pd.DataFrame) -> pd.Series:
    idx_close = pd.to_numeric(df["index_close"], errors="coerce").replace(0.0, np.nan)
    mark_close = pd.to_numeric(df["mark_close"], errors="coerce")
    return ((mark_close - idx_close) / idx_close) * 10_000.0


def _feat_premium_index_bps(df: pd.DataFrame) -> pd.Series:
    return pd.to_numeric(df["premium_close"], errors="coerce") * 10_000.0


def _feat_funding_skew_6_30_bps(df: pd.DataFrame) -> pd.Series:
    # Inspired by 549d8353 Rank #2 funding regime-baseline transition (short mean minus long median).
    rate = pd.to_numeric(df["funding_funding_rate"], errors="coerce")
    short_mean = rate.rolling(6, min_periods=6).mean()
    long_med = rate.rolling(30, min_periods=30).median()
    return (short_mean - long_med) * 10_000.0


def _feat_oi_log_change_1(df: pd.DataFrame) -> pd.Series:
    oi = pd.to_numeric(df["oi_sum_open_interest"], errors="coerce")
    return _safe_log_ratio(oi, oi.shift(1))


def _feat_top_trader_ls_log_ratio(df: pd.DataFrame) -> pd.Series:
    ratio = pd.to_numeric(df["oi_sum_toptrader_long_short_ratio"], errors="coerce")
    valid = ratio > 0
    out = pd.Series(np.nan, index=ratio.index, dtype="float64")
    out.loc[valid] = np.log(ratio.loc[valid])
    return out


def _feat_rel_return_vs_btc_6(df: pd.DataFrame) -> pd.Series:
    asset_ret6 = _safe_log_ratio(df["close"], df["close"].shift(6))
    btc_close = pd.to_numeric(df["xasset_btc_close"], errors="coerce")
    btc_ret6 = _safe_log_ratio(btc_close, btc_close.shift(6))
    return asset_ret6 - btc_ret6


def _feat_rolling_corr_btc_24(df: pd.DataFrame) -> pd.Series:
    asset_r = _feat_log_return_1(df)
    btc_close = pd.to_numeric(df["xasset_btc_close"], errors="coerce")
    btc_r = _safe_log_ratio(btc_close, btc_close.shift(1))
    return asset_r.rolling(24, min_periods=24).corr(btc_r)


def _feat_vol_regime_pct_rank_30(df: pd.DataFrame) -> pd.Series:
    atr_pct = _feat_atr_pct_14(df).to_numpy(dtype="float64", copy=False)
    n = len(atr_pct)
    out = np.full(n, np.nan, dtype="float64")
    window = 30
    for idx in range(window - 1, n):
        sl = atr_pct[idx - window + 1 : idx + 1]
        if np.isfinite(sl).all():
            out[idx] = float(np.mean(sl <= sl[-1]))
    return pd.Series(out, index=df.index, dtype="float64")


def _feat_trend_efficiency_20(df: pd.DataFrame) -> pd.Series:
    net_move = (df["close"] - df["close"].shift(20)).abs()
    path_len = df["close"].diff().abs().rolling(20, min_periods=20).sum().replace(0.0, np.nan)
    return (net_move / path_len).clip(lower=0.0, upper=1.0)


def default_feature_registry() -> FeatureRegistry:
    """Return the compact built-in ML feature registry across all six feature categories."""
    return FeatureRegistry(
        (
            # 1. Price / Technical
            FeatureSpec(
                name="log_return_1",
                category="price_technical",
                version="v1",
                required_columns=("close",),
                min_warmup_bars=2,
                unit="log_return",
                description="1-bar causal close-to-close log return.",
                compute=_feat_log_return_1,
            ),
            FeatureSpec(
                name="ema_stretch_atr_20",
                category="price_technical",
                version="v1",
                required_columns=("high", "low", "close"),
                min_warmup_bars=20,
                unit="atr_units",
                description="Signed distance from causal EMA(20) normalized by Wilder ATR(14).",
                compute=_feat_ema_stretch_atr_20,
            ),
            FeatureSpec(
                name="donchian_pos_20",
                category="price_technical",
                version="v1",
                required_columns=("high", "low", "close"),
                min_warmup_bars=20,
                unit="ratio_0_1",
                description="Close position within trailing 20-bar Donchian high-low channel.",
                compute=_feat_donchian_pos_20,
            ),
            # 2. Volatility
            FeatureSpec(
                name="realized_vol_20",
                category="volatility",
                version="v1",
                required_columns=("close",),
                min_warmup_bars=21,
                unit="log_return_std",
                description="20-bar trailing standard deviation of 1-bar log returns.",
                compute=_feat_realized_vol_20,
            ),
            FeatureSpec(
                name="atr_pct_14",
                category="volatility",
                version="v1",
                required_columns=("high", "low", "close"),
                min_warmup_bars=15,
                unit="ratio",
                description="Wilder ATR(14) scaled by bar close price.",
                compute=_feat_atr_pct_14,
            ),
            FeatureSpec(
                name="bb_width_20",
                category="volatility",
                version="v1",
                required_columns=("close",),
                min_warmup_bars=20,
                unit="ratio",
                description="20-bar Bollinger bandwidth (4 * std / sma) for volatility coil detection.",
                compute=_feat_bb_width_20,
            ),
            # 3. Volume / Liquidity
            FeatureSpec(
                name="taker_buy_imbalance",
                category="volume_liquidity",
                version="v1",
                required_columns=("quote_volume", "taker_buy_quote_volume"),
                min_warmup_bars=1,
                unit="ratio_neg1_1",
                description="Signed taker quote-volume imbalance in [-1, 1].",
                compute=_feat_taker_buy_imbalance,
            ),
            FeatureSpec(
                name="avg_ticket_usdt_rel_20",
                category="volume_liquidity",
                version="v1",
                required_columns=("quote_volume", "trade_count"),
                min_warmup_bars=20,
                unit="ratio",
                description="Average quote ticket size (quote_volume / trade_count) relative to 20-bar median.",
                compute=_feat_avg_ticket_usdt_rel_20,
            ),
            FeatureSpec(
                name="amihud_illiquidity_20",
                category="volume_liquidity",
                version="v1",
                required_columns=("close", "quote_volume"),
                min_warmup_bars=21,
                unit="bps_per_million_usdt",
                description="20-bar mean |log_return| / quote_volume scaled by 1e6.",
                compute=_feat_amihud_illiquidity_20,
            ),
            # 4. Derivatives
            FeatureSpec(
                name="perp_spot_basis_bps",
                category="derivatives",
                version="v1",
                required_columns=("close", "spot_close"),
                min_warmup_bars=1,
                unit="bps",
                description="Perpetual minus spot basis in basis points.",
                compute=_feat_perp_spot_basis_bps,
            ),
            FeatureSpec(
                name="mark_index_basis_bps",
                category="derivatives",
                version="v1",
                required_columns=("mark_close", "index_close"),
                min_warmup_bars=1,
                unit="bps",
                description="Mark minus index price spread in basis points.",
                compute=_feat_mark_index_basis_bps,
            ),
            FeatureSpec(
                name="premium_index_bps",
                category="derivatives",
                version="v1",
                required_columns=("premium_close",),
                min_warmup_bars=1,
                unit="bps",
                description="Exchange premium index close expressed in basis points.",
                compute=_feat_premium_index_bps,
            ),
            FeatureSpec(
                name="funding_skew_6_30_bps",
                category="derivatives",
                version="v1",
                required_columns=("funding_funding_rate",),
                required_sources=("funding",),
                min_warmup_bars=30,
                lookback_unit="bars",
                unit="bps",
                description=(
                    "Compatibility bar-window (6 anchor bars vs 30 anchor bars) mean minus median "
                    "over as-of aligned funding_rate in bps."
                ),
                notes=(
                    "Legacy bar-based window retained for compatibility; repeats identical values "
                    "across multiple anchor bars per settlement. Prefer event-based "
                    "funding_event_skew_6_30_bps / funding_event_carry_skew_6_30_bps_day."
                ),
                compute=_feat_funding_skew_6_30_bps,
            ),
            FeatureSpec(
                name="oi_log_change_1",
                category="derivatives",
                version="v1",
                required_columns=("oi_sum_open_interest",),
                min_warmup_bars=2,
                unit="log_return",
                description="1-bar log change in as-of aligned base open interest.",
                compute=_feat_oi_log_change_1,
            ),
            FeatureSpec(
                name="top_trader_ls_log_ratio",
                category="derivatives",
                version="v1",
                required_columns=("oi_sum_toptrader_long_short_ratio",),
                min_warmup_bars=1,
                unit="log_ratio",
                description="Log of same-file top-trader position long/short ratio (0 = balanced).",
                compute=_feat_top_trader_ls_log_ratio,
            ),
            # 5. Cross-Asset
            FeatureSpec(
                name="rel_return_vs_btc_6",
                category="cross_asset",
                version="v1",
                required_columns=("close", "xasset_btc_close"),
                min_warmup_bars=7,
                unit="log_return_spread",
                description="6-bar log return spread relative to as-of aligned BTC anchor.",
                compute=_feat_rel_return_vs_btc_6,
            ),
            FeatureSpec(
                name="rolling_corr_btc_24",
                category="cross_asset",
                version="v1",
                required_columns=("close", "xasset_btc_close"),
                min_warmup_bars=25,
                unit="correlation",
                description="24-bar causal rolling correlation of 1-bar log returns vs BTC.",
                compute=_feat_rolling_corr_btc_24,
            ),
            # 6. Regime
            FeatureSpec(
                name="vol_regime_pct_rank_30",
                category="regime",
                version="v1",
                required_columns=("high", "low", "close"),
                min_warmup_bars=44,
                unit="percentile_0_1",
                description="Trailing 30-bar causal percentile rank of ATR%(14).",
                compute=_feat_vol_regime_pct_rank_30,
            ),
            FeatureSpec(
                name="trend_efficiency_20",
                category="regime",
                version="v1",
                required_columns=("close",),
                min_warmup_bars=21,
                unit="ratio_0_1",
                description="20-bar Kaufman efficiency ratio separating directional trend vs range.",
                compute=_feat_trend_efficiency_20,
            ),
        )
    )


def verify_feature_causality(
    registry: FeatureRegistry,
    df: pd.DataFrame,
    *,
    features: Sequence[str] | None = None,
    probe_indices: Sequence[int] | None = None,
    atol: float = 1e-12,
) -> dict[str, Any]:
    """Verify strict truncated-prefix causal invariance (zero future lookahead)."""
    full = registry.compute(df, features=features, on_missing="skip")
    n = len(df)
    if probe_indices is None:
        candidates = [n // 2, max(1, (3 * n) // 4), n - 1]
        probes = sorted({idx for idx in candidates if 0 <= idx < n})
    else:
        probes = sorted({idx for idx in probe_indices if 0 <= idx < n})

    mismatches: list[dict[str, Any]] = []
    for cutoff in probes:
        truncated = registry.compute(df.iloc[: cutoff + 1], features=full.computed_features, on_missing="skip")
        for feat in full.computed_features:
            full_val = full.data[feat].iloc[cutoff]
            trunc_val = truncated.data[feat].iloc[cutoff]
            both_nan = pd.isna(full_val) and pd.isna(trunc_val)
            if both_nan:
                continue
            if pd.isna(full_val) != pd.isna(trunc_val) or abs(float(full_val) - float(trunc_val)) > atol:
                mismatches.append(
                    {
                        "feature": feat,
                        "cutoff_index": cutoff,
                        "full_value": None if pd.isna(full_val) else float(full_val),
                        "truncated_value": None if pd.isna(trunc_val) else float(trunc_val),
                    }
                )
    if mismatches:
        raise LookaheadError(f"Causal invariance failed for {len(mismatches)} probes: {mismatches[0]}")
    return {
        "passed": True,
        "features_checked": len(full.computed_features),
        "probes_checked": len(probes),
        "mismatches": 0,
    }


# ---------------------------------------------------------------------------
# DATA04 Feature-Store Causal Primitives, F04 Event-Based Funding & Registry
# ---------------------------------------------------------------------------


def _wilder_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Strictly causal Wilder RSI(period) in [0, 100], resetting cleanly across NaN gaps."""
    vals = pd.to_numeric(close, errors="coerce").to_numpy(dtype="float64", copy=False)
    n = len(vals)
    out = np.full(n, np.nan, dtype="float64")
    if n <= period:
        return pd.Series(out, index=close.index, dtype="float64")
    gains = np.full(n, np.nan, dtype="float64")
    losses = np.full(n, np.nan, dtype="float64")
    for idx in range(1, n):
        if np.isfinite(vals[idx]) and np.isfinite(vals[idx - 1]):
            diff = vals[idx] - vals[idx - 1]
            gains[idx] = max(0.0, diff)
            losses[idx] = max(0.0, -diff)

    seeded = False
    avg_gain = np.nan
    avg_loss = np.nan
    for idx in range(period, n):
        if not seeded:
            g_win = gains[idx - period + 1 : idx + 1]
            l_win = losses[idx - period + 1 : idx + 1]
            if np.isfinite(g_win).all() and np.isfinite(l_win).all():
                avg_gain = float(g_win.mean())
                avg_loss = float(l_win.mean())
                seeded = True
            else:
                continue
        else:
            if np.isfinite(gains[idx]) and np.isfinite(losses[idx]):
                avg_gain = ((period - 1.0) * avg_gain + gains[idx]) / period
                avg_loss = ((period - 1.0) * avg_loss + losses[idx]) / period
            else:
                seeded = False
                avg_gain = np.nan
                avg_loss = np.nan
                continue

        if avg_loss == 0.0 and avg_gain == 0.0:
            out[idx] = 50.0
        elif avg_loss == 0.0:
            out[idx] = 100.0
        else:
            rs = avg_gain / avg_loss
            out[idx] = 100.0 - (100.0 / (1.0 + rs))
    return pd.Series(out, index=close.index, dtype="float64")


def _causal_pct_rank(series: pd.Series, window: int) -> pd.Series:
    """Vectorized strictly causal trailing percentile rank in [0, 1] over finite windows."""
    arr = pd.to_numeric(series, errors="coerce").to_numpy(dtype="float64", copy=False)
    n = len(arr)
    out = np.full(n, np.nan, dtype="float64")
    if n >= window:
        views = np.lib.stride_tricks.sliding_window_view(arr, window)
        finite_mask = np.isfinite(views).all(axis=1)
        if finite_mask.any():
            valid = views[finite_mask]
            out[window - 1 :][finite_mask] = np.mean(valid <= valid[:, -1:], axis=1)
    return pd.Series(out, index=series.index, dtype="float64")


def _causal_rolling_zscore(series: pd.Series, window: int) -> pd.Series:
    """Strictly causal trailing z-score; NaN when window incomplete or zero variance."""
    vals = pd.to_numeric(series, errors="coerce").astype("float64")
    mean = vals.rolling(window, min_periods=window).mean()
    std = vals.rolling(window, min_periods=window).std(ddof=1).replace(0.0, np.nan)
    return (vals - mean) / std


def _safe_log_positive(series: pd.Series) -> pd.Series:
    vals = pd.to_numeric(series, errors="coerce").astype("float64")
    out = pd.Series(np.nan, index=vals.index, dtype="float64")
    valid = vals > 0.0
    out.loc[valid] = np.log(vals.loc[valid])
    return out


def compute_funding_event_features(
    funding_df: pd.DataFrame,
    *,
    short_events: int = 6,
    long_events: int = 30,
) -> pd.DataFrame:
    """Compute strictly causal event-based funding features on distinct settled events (F04).

    Unlike bar-window funding features that repeat identical as-of values across multiple
    anchor bars per settlement, this computes rolling windows over distinct settled funding
    events while tracking causal cadence transitions (via ``quant_research.funding.Cadence``)
    and missing-settlement gaps.

    Distinguishes:
      - funding value availability (single settled rate / carry present and non-stale), vs.
      - funding event-window availability (``window_ready == 1.0`` iff ``long_events``
        contiguous distinct settlements with zero missing settlements and finite rates exist).
    """
    if short_events < 1 or long_events < short_events:
        raise ResearchError(
            f"Invalid funding event windows: short_events={short_events}, long_events={long_events}"
        )

    out_cols = [
        "funding_time_ms",
        "available_ms",
        "rate_bps",
        "interval_hours",
        "carry_bps_day",
        "skew_6_30_bps",
        "carry_skew_6_30_bps_day",
        "carry_zscore_30",
        "contiguous_events",
        "window_gap_count_30",
        "window_continuous_30",
        "cadence_changed_30",
        "window_ready",
    ]
    if funding_df.empty:
        return pd.DataFrame({col: pd.Series(dtype="float64") for col in out_cols}).astype(
            {"funding_time_ms": "int64", "available_ms": "int64"}
        )

    for req in ("funding_time_ms", "available_ms", "funding_rate"):
        if req not in funding_df.columns:
            raise ResearchError(f"compute_funding_event_features requires column {req!r}")

    work = funding_df.reset_index(drop=True).copy()
    if work["funding_time_ms"].isna().any() or work["available_ms"].isna().any():
        raise ResearchError("Funding event timestamps cannot be null")
    ft = work["funding_time_ms"].astype("int64")
    av = work["available_ms"].astype("int64")
    if (av < ft).any():
        raise LookaheadError("Funding event available_ms < funding_time_ms (lookahead violation)")

    work = work.sort_values(["available_ms", "funding_time_ms"], kind="mergesort")
    work = work.drop_duplicates(subset=["funding_time_ms"], keep="last").reset_index(drop=True)

    n = len(work)
    times = work["funding_time_ms"].to_numpy(dtype="int64", copy=False)
    avails = work["available_ms"].to_numpy(dtype="int64", copy=False)
    rates = pd.to_numeric(work["funding_rate"], errors="coerce").to_numpy(dtype="float64", copy=False)
    raw_ih = (
        work["interval_hours"].tolist()
        if "interval_hours" in work.columns
        else [None] * n
    )

    cadence = Cadence()
    eff_hours = np.full(n, np.nan, dtype="float64")
    missing_before = np.zeros(n, dtype="int64")
    cadence_changed_step = np.zeros(n, dtype="bool")
    rate_bps = rates * 10_000.0
    carry_bps_day = np.full(n, np.nan, dtype="float64")
    contiguous_events = np.zeros(n, dtype="float64")
    window_gap_count = np.zeros(n, dtype="float64")
    window_continuous = np.zeros(n, dtype="float64")
    cadence_changed_win = np.zeros(n, dtype="float64")
    skew_bps = np.full(n, np.nan, dtype="float64")
    carry_skew_bps_day = np.full(n, np.nan, dtype="float64")
    carry_zscore = np.full(n, np.nan, dtype="float64")
    window_ready = np.zeros(n, dtype="float64")

    prev_hours: float | None = None
    prev_contiguous = 0

    for i in range(n):
        declared = None if pd.isna(raw_ih[i]) else int(raw_ih[i])
        miss = cadence.observe(int(times[i]), declared)
        missing_before[i] = int(miss)

        if declared is not None:
            ih = float(declared)
        elif cadence.interval_ms is not None and cadence.interval_ms > 0:
            ih = float(round(cadence.interval_ms / HOUR))
        else:
            ih = float(DEFAULT_FUNDING_INTERVAL_HOURS)
        eff_hours[i] = ih

        if prev_hours is not None and ih != prev_hours:
            cadence_changed_step[i] = True
        prev_hours = ih

        if np.isfinite(rates[i]) and ih > 0.0:
            carry_bps_day[i] = rates[i] * (24.0 / ih) * 10_000.0

        if not np.isfinite(rates[i]):
            prev_contiguous = 0
        elif i == 0 or miss > 0:
            prev_contiguous = 1
        else:
            prev_contiguous += 1
        contiguous_events[i] = float(prev_contiguous)

        win_start = max(0, i - long_events + 1)
        # Internal gaps are missing steps strictly between events in [win_start .. i].
        internal_gaps = int(missing_before[win_start + 1 : i + 1].sum()) if i > win_start else 0
        window_gap_count[i] = float(internal_gaps)
        cadence_changed_win[i] = (
            1.0 if (i > win_start and bool(cadence_changed_step[win_start + 1 : i + 1].any())) else 0.0
        )

        if i >= long_events - 1:
            long_slice_rate = rate_bps[i - long_events + 1 : i + 1]
            long_slice_carry = carry_bps_day[i - long_events + 1 : i + 1]
            short_slice_rate = rate_bps[i - short_events + 1 : i + 1]
            short_slice_carry = carry_bps_day[i - short_events + 1 : i + 1]
            is_cont = (
                internal_gaps == 0
                and prev_contiguous >= long_events
                and bool(np.isfinite(long_slice_rate).all())
                and bool(np.isfinite(long_slice_carry).all())
            )
            window_continuous[i] = 1.0 if is_cont else 0.0
            if is_cont:
                skew_bps[i] = float(np.mean(short_slice_rate) - np.median(long_slice_rate))
                carry_skew_bps_day[i] = float(
                    np.mean(short_slice_carry) - np.median(long_slice_carry)
                )
                c_std = float(np.std(long_slice_carry, ddof=1))
                carry_zscore[i] = (
                    0.0
                    if c_std == 0.0
                    else float((carry_bps_day[i] - float(np.mean(long_slice_carry))) / c_std)
                )
                window_ready[i] = 1.0

    return pd.DataFrame(
        {
            "funding_time_ms": times,
            "available_ms": avails,
            "rate_bps": rate_bps,
            "interval_hours": eff_hours,
            "carry_bps_day": carry_bps_day,
            "skew_6_30_bps": skew_bps,
            "carry_skew_6_30_bps_day": carry_skew_bps_day,
            "carry_zscore_30": carry_zscore,
            "contiguous_events": contiguous_events,
            "window_gap_count_30": window_gap_count,
            "window_continuous_30": window_continuous,
            "cadence_changed_30": cadence_changed_win,
            "window_ready": window_ready,
        }
    )


def map_regime_state_labels(codes: pd.Series) -> pd.Series:
    """Map causal numeric regime_state_code to descriptive TREND / RANGE / TRANSITION labels."""
    return codes.map(lambda v: None if pd.isna(v) else REGIME_STATE_LABELS.get(float(v)))


def map_vol_overlay_labels(codes: pd.Series) -> pd.Series:
    """Map causal numeric vol_overlay_code to LOW_VOL / NORMAL_VOL / HIGH_VOL labels."""
    return codes.map(lambda v: None if pd.isna(v) else VOL_OVERLAY_LABELS.get(float(v)))


# --- Additional DATA04 Feature Implementations ---


def _feat_log_return_n(n: int) -> Callable[[pd.DataFrame], pd.Series]:
    def _compute(df: pd.DataFrame) -> pd.Series:
        return _safe_log_ratio(df["close"], df["close"].shift(n))

    return _compute


def _feat_reversal_1_vs_12(df: pd.DataFrame) -> pd.Series:
    r1 = _safe_log_ratio(df["close"], df["close"].shift(1))
    r12 = _safe_log_ratio(df["close"], df["close"].shift(12))
    return r1 - (r12 / 12.0)


def _feat_ema_slope_20_atr(df: pd.DataFrame) -> pd.Series:
    ema20 = _causal_ema(df["close"], 20)
    atr14 = _wilder_atr(df, 14).replace(0.0, np.nan)
    return (ema20 - ema20.shift(5)) / atr14


def _feat_ema_bias_20_pct(df: pd.DataFrame) -> pd.Series:
    ema20 = _causal_ema(df["close"], 20).replace(0.0, np.nan)
    return (df["close"] - ema20) / ema20


def _feat_swing_high_dist_20_atr(df: pd.DataFrame) -> pd.Series:
    roll_hi = df["high"].rolling(20, min_periods=20).max()
    atr14 = _wilder_atr(df, 14).replace(0.0, np.nan)
    return (df["close"] - roll_hi) / atr14


def _feat_swing_low_dist_20_atr(df: pd.DataFrame) -> pd.Series:
    roll_lo = df["low"].rolling(20, min_periods=20).min()
    atr14 = _wilder_atr(df, 14).replace(0.0, np.nan)
    return (df["close"] - roll_lo) / atr14


def _feat_rsi_14(df: pd.DataFrame) -> pd.Series:
    return _wilder_rsi(df["close"], 14)


def _feat_realized_vol_n(n: int) -> Callable[[pd.DataFrame], pd.Series]:
    def _compute(df: pd.DataFrame) -> pd.Series:
        ret = _feat_log_return_1(df)
        return ret.rolling(n, min_periods=n).std(ddof=1)

    return _compute


def _feat_realized_vol_20_daily_equiv(df: pd.DataFrame) -> pd.Series:
    rv20 = _feat_realized_vol_20(df)
    bw = pd.to_numeric(df["bar_width_ms"], errors="coerce").astype("float64")
    scale = np.where(bw > 0.0, np.sqrt(float(DAY) / bw), np.nan)
    return rv20 * pd.Series(scale, index=df.index, dtype="float64")


def _feat_realized_vol_24h_equiv(df: pd.DataFrame) -> pd.Series:
    """Physical 24-hour realized vol (root sum of squared returns) across intraday frames <= 4h."""
    bw_series = pd.to_numeric(df["bar_width_ms"], errors="coerce").dropna()
    if bw_series.empty:
        return pd.Series(np.nan, index=df.index, dtype="float64")
    unique_bw = bw_series.unique()
    if len(unique_bw) != 1:
        return pd.Series(np.nan, index=df.index, dtype="float64")
    width = round(float(unique_bw[0]))
    if width <= 0 or DAY % width != 0:
        return pd.Series(np.nan, index=df.index, dtype="float64")
    bars_24h = DAY // width
    if bars_24h < 4:
        # 1d bars represent a single 24h bar; physical intraday 24h realized vol is unavailable.
        return pd.Series(np.nan, index=df.index, dtype="float64")
    ret_sq = _feat_log_return_1(df) ** 2
    return np.sqrt(ret_sq.rolling(bars_24h, min_periods=bars_24h).sum())


def _feat_vol_compression_ratio_6_60(df: pd.DataFrame) -> pd.Series:
    ret = _feat_log_return_1(df)
    rv6 = ret.rolling(6, min_periods=6).std(ddof=1)
    rv60 = ret.rolling(60, min_periods=60).std(ddof=1).replace(0.0, np.nan)
    return rv6 / rv60


def _feat_bb_width_pct_rank_60(df: pd.DataFrame) -> pd.Series:
    return _causal_pct_rank(_feat_bb_width_20(df), 60)


def _feat_rel_quote_volume_20(df: pd.DataFrame) -> pd.Series:
    qvol = pd.to_numeric(df["quote_volume"], errors="coerce").astype("float64")
    med20 = qvol.rolling(20, min_periods=20).median().replace(0.0, np.nan)
    return qvol / med20


def _feat_rel_trade_count_20(df: pd.DataFrame) -> pd.Series:
    tcnt = pd.to_numeric(df["trade_count"], errors="coerce").astype("float64")
    med20 = tcnt.rolling(20, min_periods=20).median().replace(0.0, np.nan)
    return tcnt / med20


def _feat_avg_ticket_usdt(df: pd.DataFrame) -> pd.Series:
    qvol = pd.to_numeric(df["quote_volume"], errors="coerce").astype("float64")
    tcnt = pd.to_numeric(df["trade_count"], errors="coerce").astype("float64").replace(0.0, np.nan)
    return qvol / tcnt


def _feat_bar_signed_quote_flow(df: pd.DataFrame) -> pd.Series:
    qvol = pd.to_numeric(df["quote_volume"], errors="coerce").astype("float64")
    tbq = pd.to_numeric(df["taker_buy_quote_volume"], errors="coerce").astype("float64")
    return 2.0 * tbq - qvol


def _feat_cvd_quote_norm_20(df: pd.DataFrame) -> pd.Series:
    """20-bar causal cumulative signed quote flow / quote volume; NaN across missing-bar gaps."""
    qvol = pd.to_numeric(df["quote_volume"], errors="coerce").astype("float64")
    signed = _feat_bar_signed_quote_flow(df)
    roll_signed = signed.rolling(20, min_periods=20).sum()
    roll_qvol = qvol.rolling(20, min_periods=20).sum().replace(0.0, np.nan)
    out = roll_signed / roll_qvol
    if "open_ms" in df.columns and "close_ms" in df.columns and len(df) > 1:
        open_ms = pd.to_numeric(df["open_ms"], errors="coerce")
        prev_close = pd.to_numeric(df["close_ms"], errors="coerce").shift(1)
        is_gap = (open_ms != prev_close).astype("float64")
        is_gap.iloc[0] = 0.0
        internal_gaps = is_gap.rolling(19, min_periods=19).sum()
        out = out.where(internal_gaps == 0.0, np.nan)
    return out.clip(lower=-1.0, upper=1.0)


def _feat_perp_spot_basis_change_6_bps(df: pd.DataFrame) -> pd.Series:
    basis = _feat_perp_spot_basis_bps(df)
    return basis - basis.shift(6)


def _feat_funding_evt_col(col: str) -> Callable[[pd.DataFrame], pd.Series]:
    def _compute(df: pd.DataFrame) -> pd.Series:
        return pd.to_numeric(df[col], errors="coerce").astype("float64")

    return _compute


def _feat_funding_value_available(df: pd.DataFrame) -> pd.Series:
    avail = df["funding_evt_is_available"]
    if avail.isna().all():
        return pd.Series(np.nan, index=df.index, dtype="float64")
    return avail.fillna(False).astype("bool").astype("float64")


def _feat_funding_event_window_ready(df: pd.DataFrame) -> pd.Series:
    avail = df["funding_evt_is_available"]
    if avail.isna().all():
        return pd.Series(np.nan, index=df.index, dtype="float64")
    val_ok = avail.fillna(False).astype("bool")
    win_ok = pd.to_numeric(df["funding_evt_window_ready"], errors="coerce").fillna(0.0) >= 1.0
    return (val_ok & win_ok).astype("float64")


def _feat_oi_log_change_6(df: pd.DataFrame) -> pd.Series:
    oi = pd.to_numeric(df["oi_sum_open_interest"], errors="coerce")
    return _safe_log_ratio(oi, oi.shift(6))


def _feat_oi_to_quote_vol_20(df: pd.DataFrame) -> pd.Series:
    oi_val = pd.to_numeric(df["oi_sum_open_interest_value"], errors="coerce").astype("float64")
    qvol_sum = (
        pd.to_numeric(df["quote_volume"], errors="coerce")
        .astype("float64")
        .rolling(20, min_periods=20)
        .sum()
        .replace(0.0, np.nan)
    )
    return oi_val / qvol_sum


def _feat_price_oi_interaction_6(df: pd.DataFrame) -> pd.Series:
    ret6 = _safe_log_ratio(df["close"], df["close"].shift(6))
    oi6 = _feat_oi_log_change_6(df)
    return (ret6 * oi6) * 10_000.0


def _feat_funding_oi_crowding_6(df: pd.DataFrame) -> pd.Series:
    carry = pd.to_numeric(df["funding_evt_carry_bps_day"], errors="coerce").astype("float64")
    oi6 = _feat_oi_log_change_6(df)
    return carry * oi6


def _feat_same_file_ratio_log(col: str) -> Callable[[pd.DataFrame], pd.Series]:
    def _compute(df: pd.DataFrame) -> pd.Series:
        return _safe_log_positive(df[col])

    return _compute


def _feat_rel_return_vs_btc_24(df: pd.DataFrame) -> pd.Series:
    asset_ret = _safe_log_ratio(df["close"], df["close"].shift(24))
    btc_close = pd.to_numeric(df["xasset_btc_close"], errors="coerce")
    btc_ret = _safe_log_ratio(btc_close, btc_close.shift(24))
    return asset_ret - btc_ret


def _feat_rolling_beta_btc_24(df: pd.DataFrame) -> pd.Series:
    asset_r = _feat_log_return_1(df)
    btc_close = pd.to_numeric(df["xasset_btc_close"], errors="coerce")
    btc_r = _safe_log_ratio(btc_close, btc_close.shift(1))
    valid = asset_r.notna() & btc_r.notna()
    a_clean = asset_r.where(valid, np.nan)
    b_clean = btc_r.where(valid, np.nan)
    cov = a_clean.rolling(24, min_periods=24).cov(b_clean)
    var = b_clean.rolling(24, min_periods=24).var(ddof=1).replace(0.0, np.nan)
    return cov / var


def _feat_btc_residual_return_24(df: pd.DataFrame) -> pd.Series:
    asset_r = _feat_log_return_1(df)
    btc_close = pd.to_numeric(df["xasset_btc_close"], errors="coerce")
    btc_r = _safe_log_ratio(btc_close, btc_close.shift(1))
    lag_beta = _feat_rolling_beta_btc_24(df).shift(1)
    return asset_r - (lag_beta * btc_r)


def _feat_btc_context_ret_6(df: pd.DataFrame) -> pd.Series:
    btc_close = pd.to_numeric(df["xasset_btc_close"], errors="coerce")
    return _safe_log_ratio(btc_close, btc_close.shift(6))


def _feat_btc_context_vol_24(df: pd.DataFrame) -> pd.Series:
    btc_close = pd.to_numeric(df["xasset_btc_close"], errors="coerce")
    btc_r = _safe_log_ratio(btc_close, btc_close.shift(1))
    return btc_r.rolling(24, min_periods=24).std(ddof=1)


def _feat_regime_state_code(df: pd.DataFrame) -> pd.Series:
    """Descriptive causal primary regime candidate: 1=TREND, 0=TRANSITION, -1=RANGE."""
    eff = _feat_trend_efficiency_20(df)
    slope = _feat_ema_slope_20_atr(df)
    stretch = _feat_ema_stretch_atr_20(df)
    valid = eff.notna() & slope.notna() & stretch.notna()
    out = pd.Series(np.nan, index=df.index, dtype="float64")
    if valid.any():
        is_trend = valid & (eff >= 0.40) & (slope.abs() >= 0.35)
        is_range = valid & (~is_trend) & (eff <= 0.22) & (stretch.abs() <= 1.0)
        is_trans = valid & (~is_trend) & (~is_range)
        out.loc[is_trend] = 1.0
        out.loc[is_range] = -1.0
        out.loc[is_trans] = 0.0
    return out


def _feat_vol_overlay_code(df: pd.DataFrame) -> pd.Series:
    """Causal volatility overlay: -1=LOW_VOL (<=0.25), 0=NORMAL_VOL, 1=HIGH_VOL (>=0.75)."""
    rank = _feat_vol_regime_pct_rank_30(df)
    out = pd.Series(np.nan, index=df.index, dtype="float64")
    valid = rank.notna()
    if valid.any():
        out.loc[valid] = 0.0
        out.loc[valid & (rank <= 0.25)] = -1.0
        out.loc[valid & (rank >= 0.75)] = 1.0
    return out


def _feat_liquidity_overlay_pct_rank_30(df: pd.DataFrame) -> pd.Series:
    qvol = pd.to_numeric(df["quote_volume"], errors="coerce").astype("float64")
    return _causal_pct_rank(qvol, 30)


def _feat_crowding_overlay_score(df: pd.DataFrame) -> pd.Series:
    z_carry = pd.to_numeric(df["funding_evt_carry_zscore_30"], errors="coerce").astype("float64")
    oi6 = _feat_oi_log_change_6(df)
    z_oi = _causal_rolling_zscore(oi6, 30)
    return 0.5 * (z_carry + z_oi)


def _feat_asset_scale_log_qvol_30(df: pd.DataFrame) -> pd.Series:
    qvol = pd.to_numeric(df["quote_volume"], errors="coerce").astype("float64")
    log_qvol = pd.Series(np.nan, index=qvol.index, dtype="float64")
    valid = qvol >= 0.0
    log_qvol.loc[valid] = np.log1p(qvol.loc[valid])
    return log_qvol.rolling(30, min_periods=30).median()


def _feat_asset_vol_baseline_60(df: pd.DataFrame) -> pd.Series:
    daily_vol = _feat_realized_vol_20_daily_equiv(df)
    return daily_vol.rolling(60, min_periods=60).median()


def feature_store_registry() -> FeatureRegistry:
    """Return the versioned DATA04 causal feature-store registry across all six priority categories."""
    return FeatureRegistry(
        (
            # ---------------------------------------------------------------
            # 1. Price / Technical
            # ---------------------------------------------------------------
            FeatureSpec(
                name="log_return_1",
                category="price_technical",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=2,
                unit="log_return",
                description="1-bar causal close-to-close log return.",
                compute=_feat_log_return_1,
            ),
            FeatureSpec(
                name="log_return_4",
                category="price_technical",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=5,
                unit="log_return",
                description="4-bar causal momentum log return.",
                compute=_feat_log_return_n(4),
            ),
            FeatureSpec(
                name="log_return_12",
                category="price_technical",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=13,
                unit="log_return",
                description="12-bar causal medium-horizon momentum log return.",
                compute=_feat_log_return_n(12),
            ),
            FeatureSpec(
                name="log_return_24",
                category="price_technical",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=25,
                unit="log_return",
                description="24-bar causal longer-horizon momentum log return.",
                compute=_feat_log_return_n(24),
            ),
            FeatureSpec(
                name="reversal_1_vs_12",
                category="price_technical",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=13,
                unit="log_return_spread",
                description="1-bar return minus average per-bar 12-bar return (short-term reversal contrast).",
                compute=_feat_reversal_1_vs_12,
            ),
            FeatureSpec(
                name="ema_slope_20_atr",
                category="price_technical",
                version="v1",
                required_columns=("high", "low", "close"),
                required_sources=("klines",),
                min_warmup_bars=25,
                unit="atr_units",
                description="5-bar causal change in EMA(20) normalized by Wilder ATR(14).",
                compute=_feat_ema_slope_20_atr,
            ),
            FeatureSpec(
                name="ema_bias_20_pct",
                category="price_technical",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=20,
                unit="ratio",
                description="Conventional price BIAS: (close - EMA(20)) / EMA(20).",
                notes="Distinct from ATR-normalized ema_stretch_atr_20.",
                compute=_feat_ema_bias_20_pct,
            ),
            FeatureSpec(
                name="ema_stretch_atr_20",
                category="price_technical",
                version="v1",
                required_columns=("high", "low", "close"),
                required_sources=("klines",),
                min_warmup_bars=20,
                unit="atr_units",
                description="Signed distance from causal EMA(20) normalized by Wilder ATR(14).",
                notes="Distinct from conventional percentage BIAS (ema_bias_20_pct).",
                compute=_feat_ema_stretch_atr_20,
            ),
            FeatureSpec(
                name="donchian_pos_20",
                category="price_technical",
                version="v1",
                required_columns=("high", "low", "close"),
                required_sources=("klines",),
                min_warmup_bars=20,
                unit="ratio_0_1",
                description="Close position within trailing 20-bar Donchian high-low channel.",
                compute=_feat_donchian_pos_20,
            ),
            FeatureSpec(
                name="swing_high_dist_20_atr",
                category="price_technical",
                version="v1",
                required_columns=("high", "low", "close"),
                required_sources=("klines",),
                min_warmup_bars=20,
                unit="atr_units",
                description="Signed distance from trailing 20-bar swing high in ATR(14) units (<= 0).",
                compute=_feat_swing_high_dist_20_atr,
            ),
            FeatureSpec(
                name="swing_low_dist_20_atr",
                category="price_technical",
                version="v1",
                required_columns=("high", "low", "close"),
                required_sources=("klines",),
                min_warmup_bars=20,
                unit="atr_units",
                description="Signed distance above trailing 20-bar swing low in ATR(14) units (>= 0).",
                compute=_feat_swing_low_dist_20_atr,
            ),
            FeatureSpec(
                name="rsi_14",
                category="price_technical",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=15,
                unit="index_0_100",
                description="Causal Wilder RSI(14) bounded in [0, 100].",
                compute=_feat_rsi_14,
            ),
            # ---------------------------------------------------------------
            # 2. Volatility
            # ---------------------------------------------------------------
            FeatureSpec(
                name="atr_pct_14",
                category="volatility",
                version="v1",
                required_columns=("high", "low", "close"),
                required_sources=("klines",),
                min_warmup_bars=15,
                unit="ratio",
                description="Wilder NATR(14): ATR(14) divided by bar close price.",
                compute=_feat_atr_pct_14,
            ),
            FeatureSpec(
                name="realized_vol_6",
                category="volatility",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=7,
                unit="log_return_std",
                description="6-bar trailing standard deviation of 1-bar log returns.",
                compute=_feat_realized_vol_n(6),
            ),
            FeatureSpec(
                name="realized_vol_20",
                category="volatility",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=21,
                unit="log_return_std",
                description="20-bar trailing standard deviation of 1-bar log returns.",
                compute=_feat_realized_vol_20,
            ),
            FeatureSpec(
                name="realized_vol_60",
                category="volatility",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=61,
                unit="log_return_std",
                description="60-bar trailing standard deviation of 1-bar log returns.",
                compute=_feat_realized_vol_n(60),
            ),
            FeatureSpec(
                name="realized_vol_20_daily_equiv",
                category="volatility",
                version="v1",
                required_columns=("close", "bar_width_ms"),
                required_sources=("klines",),
                min_warmup_bars=21,
                lookback_unit="comparable_daily_equiv",
                unit="daily_log_vol",
                description="20-bar realized volatility scaled by sqrt(24h / bar_width) for cross-frame comparability.",
                compute=_feat_realized_vol_20_daily_equiv,
            ),
            FeatureSpec(
                name="realized_vol_24h_equiv",
                category="volatility",
                version="v1",
                required_columns=("close", "bar_width_ms"),
                required_sources=("klines",),
                min_warmup_bars=25,
                lookback_unit="comparable_24h_clock",
                unit="daily_log_vol",
                description="Physical trailing 24-hour realized volatility (root sum of squared bar returns) on frames <= 4h; null on 1d.",
                notes="Uses exact physical 24h bar count (288 on 5m, 96 on 15m, 24 on 1h, 6 on 4h); remains null on 1d.",
                compute=_feat_realized_vol_24h_equiv,
            ),
            FeatureSpec(
                name="bb_width_20",
                category="volatility",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=20,
                unit="ratio",
                description="20-bar Bollinger bandwidth (4 * std / sma) for volatility coil detection.",
                compute=_feat_bb_width_20,
            ),
            FeatureSpec(
                name="vol_compression_ratio_6_60",
                category="volatility",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=61,
                unit="ratio",
                description="Short-to-long realized vol ratio (rv_6 / rv_60): <1 compression, >1 expansion.",
                compute=_feat_vol_compression_ratio_6_60,
            ),
            FeatureSpec(
                name="bb_width_pct_rank_60",
                category="volatility",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=79,
                unit="percentile_0_1",
                description="Causal trailing 60-bar percentile rank of Bollinger bandwidth (20).",
                compute=_feat_bb_width_pct_rank_60,
            ),
            # ---------------------------------------------------------------
            # 3. Volume / Flow / Liquidity
            # ---------------------------------------------------------------
            FeatureSpec(
                name="rel_quote_volume_20",
                category="volume_liquidity",
                version="v1",
                required_columns=("quote_volume",),
                required_sources=("klines",),
                min_warmup_bars=20,
                unit="ratio",
                description="Quote turnover relative to trailing 20-bar causal median quote turnover.",
                compute=_feat_rel_quote_volume_20,
            ),
            FeatureSpec(
                name="rel_trade_count_20",
                category="volume_liquidity",
                version="v1",
                required_columns=("trade_count",),
                required_sources=("klines_extended",),
                min_warmup_bars=20,
                unit="ratio",
                description="Exchange trade count relative to trailing 20-bar causal median trade count.",
                compute=_feat_rel_trade_count_20,
            ),
            FeatureSpec(
                name="avg_ticket_usdt",
                category="volume_liquidity",
                version="v1",
                required_columns=("quote_volume", "trade_count"),
                required_sources=("klines_extended",),
                min_warmup_bars=1,
                unit="usdt",
                description="Average trade notional proxy (quote_volume / trade_count) in USDT.",
                notes="Bar-level average proxy only; not proof of large-trader activity or trade-size distribution.",
                compute=_feat_avg_ticket_usdt,
            ),
            FeatureSpec(
                name="avg_ticket_usdt_rel_20",
                category="volume_liquidity",
                version="v1",
                required_columns=("quote_volume", "trade_count"),
                required_sources=("klines_extended",),
                min_warmup_bars=20,
                unit="ratio",
                description="Average quote ticket proxy relative to trailing 20-bar causal median.",
                notes="Bar-level average proxy only; remains null when trade_count is unavailable.",
                compute=_feat_avg_ticket_usdt_rel_20,
            ),
            FeatureSpec(
                name="taker_buy_imbalance",
                category="volume_liquidity",
                version="v1",
                required_columns=("quote_volume", "taker_buy_quote_volume"),
                required_sources=("klines_extended",),
                min_warmup_bars=1,
                unit="ratio_neg1_1",
                description="Signed taker quote-volume imbalance (2*taker_buy - total) / total in [-1, 1].",
                compute=_feat_taker_buy_imbalance,
            ),
            FeatureSpec(
                name="bar_signed_quote_flow",
                category="volume_liquidity",
                version="v1",
                required_columns=("quote_volume", "taker_buy_quote_volume"),
                required_sources=("klines_extended",),
                min_warmup_bars=1,
                unit="usdt",
                description="Signed bar-level taker quote flow: 2 * taker_buy_quote_volume - quote_volume.",
                compute=_feat_bar_signed_quote_flow,
            ),
            FeatureSpec(
                name="cvd_quote_norm_20",
                category="volume_liquidity",
                version="v1",
                required_columns=("quote_volume", "taker_buy_quote_volume"),
                optional_columns=("open_ms", "close_ms"),
                required_sources=("klines_extended",),
                min_warmup_bars=20,
                unit="ratio_neg1_1",
                description="20-bar causal cumulative signed quote flow normalized by 20-bar quote volume; null across bar gaps.",
                notes="Requires contiguous closed bar boundaries (open_ms[t] == close_ms[t-1]) across all 20 bars.",
                compute=_feat_cvd_quote_norm_20,
            ),
            FeatureSpec(
                name="amihud_illiquidity_20",
                category="volume_liquidity",
                version="v1",
                required_columns=("close", "quote_volume"),
                required_sources=("klines",),
                min_warmup_bars=21,
                unit="bps_per_million_usdt",
                description="20-bar mean |log_return| / quote_volume scaled by 1e6 (bar-level illiquidity proxy).",
                notes="Candle proxy only; true spread and orderbook depth cannot be reconstructed from candles.",
                compute=_feat_amihud_illiquidity_20,
            ),
            # ---------------------------------------------------------------
            # 4. Derivatives (Basis, Mark/Index/Premium, F04 Event Funding, OI, Same-File Ratios)
            # ---------------------------------------------------------------
            FeatureSpec(
                name="perp_spot_basis_bps",
                category="derivatives",
                version="v1",
                required_columns=("close", "spot_close"),
                required_sources=("klines", "spot"),
                min_warmup_bars=1,
                unit="bps",
                description="Genuine synchronized perpetual minus spot basis in basis points.",
                notes="Strictly requires synchronized spot_close; remains null when spot is unavailable (never proxied by index).",
                compute=_feat_perp_spot_basis_bps,
            ),
            FeatureSpec(
                name="perp_spot_basis_change_6_bps",
                category="derivatives",
                version="v1",
                required_columns=("close", "spot_close"),
                required_sources=("klines", "spot"),
                min_warmup_bars=7,
                unit="bps",
                description="6-bar causal change in genuine perpetual-spot basis (bps).",
                compute=_feat_perp_spot_basis_change_6_bps,
            ),
            FeatureSpec(
                name="mark_index_basis_bps",
                category="derivatives",
                version="v1",
                required_columns=("mark_close", "index_close"),
                required_sources=("mark", "index"),
                min_warmup_bars=1,
                unit="bps",
                description="Mark price minus index price spread in basis points.",
                compute=_feat_mark_index_basis_bps,
            ),
            FeatureSpec(
                name="premium_index_bps",
                category="derivatives",
                version="v1",
                required_columns=("premium_close",),
                required_sources=("premium",),
                min_warmup_bars=1,
                unit="bps",
                description="Exchange premium index close expressed in basis points.",
                compute=_feat_premium_index_bps,
            ),
            FeatureSpec(
                name="funding_event_rate_bps",
                category="derivatives",
                version="v1",
                required_columns=("funding_evt_rate_bps",),
                required_sources=("funding",),
                min_warmup_bars=1,
                lookback_unit="settlement_events",
                unit="bps",
                description="Latest causally available settled funding rate in bps (per settlement event).",
                compute=_feat_funding_evt_col("funding_evt_rate_bps"),
            ),
            FeatureSpec(
                name="funding_event_interval_hours",
                category="derivatives",
                version="v1",
                required_columns=("funding_evt_interval_hours",),
                required_sources=("funding",),
                min_warmup_bars=1,
                lookback_unit="settlement_events",
                unit="hours",
                description="Causal settlement cadence in hours (e.g., 8h, 4h, 1h) at latest settled event.",
                compute=_feat_funding_evt_col("funding_evt_interval_hours"),
            ),
            FeatureSpec(
                name="funding_event_carry_bps_day",
                category="derivatives",
                version="v1",
                required_columns=("funding_evt_carry_bps_day",),
                required_sources=("funding",),
                min_warmup_bars=1,
                lookback_unit="settlement_events",
                unit="bps_per_day",
                description="Cadence-normalized daily funding carry: funding_rate * (24 / interval_hours) * 1e4.",
                compute=_feat_funding_evt_col("funding_evt_carry_bps_day"),
            ),
            FeatureSpec(
                name="funding_event_skew_6_30_bps",
                category="derivatives",
                version="v1",
                required_columns=("funding_evt_skew_6_30_bps",),
                required_sources=("funding",),
                min_warmup_bars=30,
                lookback_unit="settlement_events",
                unit="bps",
                description="F04 event-based funding skew: mean of last 6 distinct settled events minus median of last 30 distinct settled events (bps); null on settlement gaps.",
                notes="Computed on distinct settled funding events before causal as-of join, independent of anchor bar frame.",
                compute=_feat_funding_evt_col("funding_evt_skew_6_30_bps"),
            ),
            FeatureSpec(
                name="funding_event_carry_skew_6_30_bps_day",
                category="derivatives",
                version="v1",
                required_columns=("funding_evt_carry_skew_6_30_bps_day",),
                required_sources=("funding",),
                min_warmup_bars=30,
                lookback_unit="settlement_events",
                unit="bps_per_day",
                description="F04 cadence-normalized daily carry skew over 6 vs 30 distinct settled events (bps/day); comparable across 8h<->4h<->1h transitions.",
                compute=_feat_funding_evt_col("funding_evt_carry_skew_6_30_bps_day"),
            ),
            FeatureSpec(
                name="funding_value_available",
                category="derivatives",
                version="v1",
                required_columns=("funding_evt_is_available",),
                required_sources=("funding",),
                min_warmup_bars=1,
                lookback_unit="settlement_events",
                unit="flag_0_1",
                description="1.0 when a non-stale settled funding value is causally available at anchor time, else 0.0.",
                notes="Distinguishes funding value availability from 30-event continuous window availability.",
                compute=_feat_funding_value_available,
            ),
            FeatureSpec(
                name="funding_event_window_ready",
                category="derivatives",
                version="v1",
                required_columns=("funding_evt_is_available", "funding_evt_window_ready"),
                required_sources=("funding",),
                min_warmup_bars=30,
                lookback_unit="settlement_events",
                unit="flag_0_1",
                description="1.0 when funding value is non-stale AND 30 continuous distinct settled events exist with zero missing settlements, else 0.0.",
                compute=_feat_funding_event_window_ready,
            ),
            FeatureSpec(
                name="funding_skew_bar_6_30_bps",
                category="derivatives",
                version="v1",
                required_columns=("funding_funding_rate",),
                required_sources=("funding",),
                min_warmup_bars=30,
                lookback_unit="bars",
                unit="bps",
                description="Retained compatibility bar-window (6 vs 30 anchor bars) mean minus median over as-of aligned funding_rate (bps).",
                notes="Identical math to legacy funding_skew_6_30_bps; repeats identical values across anchor bars sharing a settlement. Prefer funding_event_skew_6_30_bps.",
                compute=_feat_funding_skew_6_30_bps,
            ),
            FeatureSpec(
                name="oi_log_change_1",
                category="derivatives",
                version="v1",
                required_columns=("oi_sum_open_interest",),
                required_sources=("oi_metrics",),
                min_warmup_bars=2,
                unit="log_return",
                description="1-bar log change in as-of aligned base-asset open interest.",
                compute=_feat_oi_log_change_1,
            ),
            FeatureSpec(
                name="oi_log_change_6",
                category="derivatives",
                version="v1",
                required_columns=("oi_sum_open_interest",),
                required_sources=("oi_metrics",),
                min_warmup_bars=7,
                unit="log_return",
                description="6-bar log change in as-of aligned base-asset open interest.",
                compute=_feat_oi_log_change_6,
            ),
            FeatureSpec(
                name="oi_to_quote_vol_20",
                category="derivatives",
                version="v1",
                required_columns=("oi_sum_open_interest_value", "quote_volume"),
                required_sources=("klines", "oi_metrics"),
                min_warmup_bars=20,
                unit="ratio",
                description="Quote-notional open interest divided by trailing 20-bar cumulative quote turnover.",
                compute=_feat_oi_to_quote_vol_20,
            ),
            FeatureSpec(
                name="price_oi_interaction_6",
                category="derivatives",
                version="v1",
                required_columns=("close", "oi_sum_open_interest"),
                required_sources=("klines", "oi_metrics"),
                min_warmup_bars=7,
                unit="bps2_proxy",
                description="6-bar price log return multiplied by 6-bar OI log change (scaled by 1e4).",
                compute=_feat_price_oi_interaction_6,
            ),
            FeatureSpec(
                name="funding_oi_crowding_6",
                category="derivatives",
                version="v1",
                required_columns=("funding_evt_carry_bps_day", "oi_sum_open_interest"),
                required_sources=("funding", "oi_metrics"),
                min_warmup_bars=7,
                unit="bps_day_x_log_oi",
                description="Causal interaction of daily funding carry (bps/day) and 6-bar OI log change.",
                compute=_feat_funding_oi_crowding_6,
            ),
            FeatureSpec(
                name="top_trader_ls_log_ratio",
                category="derivatives",
                version="v1",
                required_columns=("oi_sum_toptrader_long_short_ratio",),
                required_sources=("oi_ratios",),
                min_warmup_bars=1,
                unit="log_ratio",
                description="Log of same-file top-trader gross position long/short ratio (0 = balanced).",
                notes="Strictly bound to sum_toptrader_long_short_ratio; never substituted with account or global ratios.",
                compute=_feat_top_trader_ls_log_ratio,
            ),
            FeatureSpec(
                name="top_trader_acct_ls_log_ratio",
                category="derivatives",
                version="v1",
                required_columns=("oi_count_toptrader_long_short_ratio",),
                required_sources=("oi_ratios",),
                min_warmup_bars=1,
                unit="log_ratio",
                description="Log of same-file top-trader account count long/short ratio (0 = balanced).",
                notes="Strictly bound to count_toptrader_long_short_ratio; remains null when absent.",
                compute=_feat_same_file_ratio_log("oi_count_toptrader_long_short_ratio"),
            ),
            FeatureSpec(
                name="global_ls_log_ratio",
                category="derivatives",
                version="v1",
                required_columns=("oi_count_long_short_ratio",),
                required_sources=("oi_ratios",),
                min_warmup_bars=1,
                unit="log_ratio",
                description="Log of same-file global account long/short ratio (0 = balanced).",
                notes="Strictly bound to count_long_short_ratio; remains null when absent.",
                compute=_feat_same_file_ratio_log("oi_count_long_short_ratio"),
            ),
            FeatureSpec(
                name="taker_ls_vol_log_ratio",
                category="derivatives",
                version="v1",
                required_columns=("oi_sum_taker_long_short_vol_ratio",),
                required_sources=("oi_ratios",),
                min_warmup_bars=1,
                unit="log_ratio",
                description="Log of same-file metrics taker buy/sell volume ratio (0 = balanced).",
                notes="Strictly bound to sum_taker_long_short_vol_ratio; distinct from kline taker_buy_imbalance.",
                compute=_feat_same_file_ratio_log("oi_sum_taker_long_short_vol_ratio"),
            ),
            # ---------------------------------------------------------------
            # 5. Cross-Asset (BTC Benchmark Context; Null for Self-Benchmark BTC)
            # ---------------------------------------------------------------
            FeatureSpec(
                name="rel_return_vs_btc_6",
                category="cross_asset",
                version="v1",
                required_columns=("close", "xasset_btc_close"),
                required_sources=("klines", "cross_asset_btc"),
                min_warmup_bars=7,
                unit="log_return_spread",
                description="6-bar log return spread relative to causally as-of aligned BTC benchmark.",
                compute=_feat_rel_return_vs_btc_6,
            ),
            FeatureSpec(
                name="rel_return_vs_btc_24",
                category="cross_asset",
                version="v1",
                required_columns=("close", "xasset_btc_close"),
                required_sources=("klines", "cross_asset_btc"),
                min_warmup_bars=25,
                unit="log_return_spread",
                description="24-bar log return spread relative to causally as-of aligned BTC benchmark.",
                compute=_feat_rel_return_vs_btc_24,
            ),
            FeatureSpec(
                name="rolling_corr_btc_24",
                category="cross_asset",
                version="v1",
                required_columns=("close", "xasset_btc_close"),
                required_sources=("klines", "cross_asset_btc"),
                min_warmup_bars=25,
                unit="correlation",
                description="24-bar causal rolling correlation of 1-bar log returns vs BTC.",
                compute=_feat_rolling_corr_btc_24,
            ),
            FeatureSpec(
                name="rolling_beta_btc_24",
                category="cross_asset",
                version="v1",
                required_columns=("close", "xasset_btc_close"),
                required_sources=("klines", "cross_asset_btc"),
                min_warmup_bars=25,
                unit="beta",
                description="24-bar causal rolling OLS beta of 1-bar log returns relative to BTC.",
                compute=_feat_rolling_beta_btc_24,
            ),
            FeatureSpec(
                name="btc_residual_return_24",
                category="cross_asset",
                version="v1",
                required_columns=("close", "xasset_btc_close"),
                required_sources=("klines", "cross_asset_btc"),
                min_warmup_bars=26,
                unit="log_return",
                description="1-bar idiosyncratic return residual using 1-bar lagged 24-bar causal BTC beta.",
                compute=_feat_btc_residual_return_24,
            ),
            FeatureSpec(
                name="btc_context_ret_6",
                category="cross_asset",
                version="v1",
                required_columns=("xasset_btc_close",),
                required_sources=("cross_asset_btc",),
                min_warmup_bars=7,
                unit="log_return",
                description="Causal as-of aligned BTC 6-bar log return context for non-BTC assets.",
                compute=_feat_btc_context_ret_6,
            ),
            FeatureSpec(
                name="btc_context_vol_24",
                category="cross_asset",
                version="v1",
                required_columns=("xasset_btc_close",),
                required_sources=("cross_asset_btc",),
                min_warmup_bars=25,
                unit="log_return_std",
                description="Causal as-of aligned BTC 24-bar realized volatility context for non-BTC assets.",
                compute=_feat_btc_context_vol_24,
            ),
            # ---------------------------------------------------------------
            # 6. Regime & Asset Profile (Descriptive Causal Characterization, Not Fitted Classifier)
            # ---------------------------------------------------------------
            FeatureSpec(
                name="vol_regime_pct_rank_30",
                category="regime",
                version="v1",
                required_columns=("high", "low", "close"),
                required_sources=("klines",),
                min_warmup_bars=44,
                unit="percentile_0_1",
                description="Trailing 30-bar causal percentile rank of Wilder NATR(14).",
                compute=_feat_vol_regime_pct_rank_30,
            ),
            FeatureSpec(
                name="trend_efficiency_20",
                category="regime",
                version="v1",
                required_columns=("close",),
                required_sources=("klines",),
                min_warmup_bars=21,
                unit="ratio_0_1",
                description="20-bar Kaufman efficiency ratio separating directional trend vs range.",
                compute=_feat_trend_efficiency_20,
            ),
            FeatureSpec(
                name="regime_state_code",
                category="regime",
                version="v1",
                required_columns=("high", "low", "close"),
                required_sources=("klines",),
                min_warmup_bars=25,
                unit="code_neg1_0_1",
                description="Candidate descriptive primary regime state: 1=TREND, 0=TRANSITION, -1=RANGE (causal, unfitted).",
                notes="Descriptive characterization only; not a fitted classifier or universal trading rule.",
                compute=_feat_regime_state_code,
            ),
            FeatureSpec(
                name="vol_overlay_code",
                category="regime",
                version="v1",
                required_columns=("high", "low", "close"),
                required_sources=("klines",),
                min_warmup_bars=44,
                unit="code_neg1_0_1",
                description="Causal volatility overlay: -1=LOW_VOL (<=25th pct), 0=NORMAL_VOL, 1=HIGH_VOL (>=75th pct).",
                compute=_feat_vol_overlay_code,
            ),
            FeatureSpec(
                name="liquidity_overlay_pct_rank_30",
                category="regime",
                version="v1",
                required_columns=("quote_volume",),
                required_sources=("klines",),
                min_warmup_bars=30,
                unit="percentile_0_1",
                description="Causal trailing 30-bar percentile rank of quote turnover (liquidity activity overlay).",
                compute=_feat_liquidity_overlay_pct_rank_30,
            ),
            FeatureSpec(
                name="crowding_overlay_score",
                category="regime",
                version="v1",
                required_columns=("funding_evt_carry_zscore_30", "oi_sum_open_interest"),
                required_sources=("funding", "oi_metrics"),
                min_warmup_bars=36,
                unit="zscore_composite",
                description="Causal descriptive crowding overlay: mean of 30-event funding carry z-score and 30-bar OI-change z-score.",
                notes="Uses distinct-settlement event z-score for funding (non-degenerate on 5m/15m); remains null when funding or OI inputs are unavailable.",
                compute=_feat_crowding_overlay_score,
            ),
            FeatureSpec(
                name="asset_scale_log_qvol_30",
                category="regime",
                version="v1",
                required_columns=("quote_volume",),
                required_sources=("klines",),
                min_warmup_bars=30,
                unit="log_usdt",
                description="Asset-aware causal liquidity scale: trailing 30-bar median of log1p(quote_volume).",
                compute=_feat_asset_scale_log_qvol_30,
            ),
            FeatureSpec(
                name="asset_vol_baseline_60",
                category="regime",
                version="v1",
                required_columns=("close", "bar_width_ms"),
                required_sources=("klines",),
                min_warmup_bars=80,
                unit="daily_log_vol",
                description="Asset-aware causal volatility baseline: trailing 60-bar median of daily-equivalent realized vol.",
                compute=_feat_asset_vol_baseline_60,
            ),
        )
    )


def verify_append_future_invariance(
    registry: FeatureRegistry,
    base_df: pd.DataFrame,
    future_df: pd.DataFrame,
    *,
    features: Sequence[str] | None = None,
    atol: float = 1e-12,
) -> dict[str, Any]:
    """Verify strict append-future invariance: appending arbitrary future rows never alters past rows."""
    if base_df.empty:
        raise ResearchError("base_df must be non-empty for append-future invariance verification")
    combined = pd.concat([base_df, future_df], ignore_index=True)
    res_base = registry.compute(base_df, features=features, on_missing="skip")
    res_comb = registry.compute(combined, features=res_base.computed_features, on_missing="skip")
    n_base = len(base_df)

    mismatches: list[dict[str, Any]] = []
    for feat in res_base.computed_features:
        s_base = res_base.data[feat].to_numpy(dtype="float64", copy=False)
        s_comb = res_comb.data[feat].iloc[:n_base].to_numpy(dtype="float64", copy=False)
        both_nan = np.isnan(s_base) & np.isnan(s_comb)
        diff_nan = np.isnan(s_base) != np.isnan(s_comb)
        val_diff = (~both_nan) & (~diff_nan) & (np.abs(s_base - s_comb) > atol)
        bad_idx = np.flatnonzero(diff_nan | val_diff)
        if bad_idx.size > 0:
            i = int(bad_idx[0])
            mismatches.append(
                {
                    "feature": feat,
                    "row_index": i,
                    "base_value": None if np.isnan(s_base[i]) else float(s_base[i]),
                    "extended_value": None if np.isnan(s_comb[i]) else float(s_comb[i]),
                }
            )
    if mismatches:
        raise LookaheadError(
            f"Append-future causal invariance failed for {len(mismatches)} features: {mismatches[0]}"
        )
    return {
        "passed": True,
        "base_rows": n_base,
        "future_rows_appended": len(future_df),
        "features_checked": len(res_base.computed_features),
        "mismatches": 0,
    }
