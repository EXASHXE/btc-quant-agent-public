"""Causal 5m bar-modeled replay, funding accrual, occupancy, and daily MTM conservation engine."""

from __future__ import annotations

import math
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Self

import numpy as np
import pandas as pd

from ..._common import DAY, D, ResearchError
from ...records import LookaheadError
from .contracts import (
    CANONICAL_TICK_SIZES,
    EXEC_FRAME_MS,
    EXIT_A_MAX_HOLD_BARS_5M,
    EXIT_A_TAKE_PROFIT_R,
    EXIT_B_MAX_HOLD_BARS_5M,
    HOLDOUT_CUTOFF_MS,
    ML02B_PRIMARY_EXIT_ID,
    ML02B_SECONDARY_DIAG_EXIT_ID,
    MTM_CONSERVATION_TOL,
    RISK_ATR_MULT,
    RISK_FLOOR_PCT,
    SCENARIO_BY_ID,
    ExecutionScenarioSpec,
    PilotIdentityDigests,
)
from .ledger import LedgerAccessCapability, verify_access_capability

SYNTHETIC_EVENT_ID_PREFIX: str = "SYNTH:"
_SYNTHETIC_ORIGIN_TOKEN: object = object()
_ISSUED_SYNTHETIC_SERIES: weakref.WeakSet[Any] = weakref.WeakSet()
_REAL_SOURCE_CLASS_NAMES: frozenset[str] = frozenset(
    {
        "DataCatalog",
        "FeatureStoreReader",
        "ReadResult",
        "CandidateScanResult",
        "PartitionKey",
        "IndexedMarketSeries",
        "DataFrame",
        "Series",
    }
)


def round_tick_adverse_stop(raw_price: float, tick: Decimal, direction: int) -> float:
    """Round hard stop price to tick grid conservatively/adversely (closer to entry)."""
    if raw_price <= 0.0 or not math.isfinite(raw_price):
        raise ResearchError(f"Invalid stop price for tick rounding: {raw_price!r}")
    p = D(str(raw_price))
    # LONG (d=+1): stop is below entry -> adverse means higher (ROUND_CEILING)
    # SHORT (d=-1): stop is above entry -> adverse means lower (ROUND_FLOOR)
    rounding = ROUND_CEILING if direction == 1 else ROUND_FLOOR
    units = (p / tick).to_integral_value(rounding=rounding)
    return float(units * tick)


def round_tick_conservative_tp(raw_price: float, tick: Decimal, direction: int) -> float:
    """Round take-profit price to tick grid conservatively (slightly harder to reach)."""
    if raw_price <= 0.0 or not math.isfinite(raw_price):
        raise ResearchError(f"Invalid TP price for tick rounding: {raw_price!r}")
    p = D(str(raw_price))
    # LONG (d=+1): TP is above entry -> conservative (harder to reach) = ROUND_CEILING
    # SHORT (d=-1): TP is below entry -> conservative (harder to reach) = ROUND_FLOOR
    rounding = ROUND_CEILING if direction == 1 else ROUND_FLOOR
    units = (p / tick).to_integral_value(rounding=rounding)
    return float(units * tick)


@dataclass(frozen=True, slots=True)
class FundingCashflowEvent:
    """One chronological funding settlement accrued by an open position (in R units)."""

    funding_time_ms: int
    rate: float
    mark_price: float
    mark_source: str  # "DATA03_R2_MARK_KLINES" | "LAST_CLOSED_5M_PROXY"
    raw_cashflow_r: float
    applied_cashflow_r: float


@dataclass(frozen=True, slots=True)
class ReplayedTradeOutcome:
    """Immutable 5m bar-modeled replay outcome for one candidate event under one scenario & exit."""

    event_id: str
    symbol: str
    side: str
    direction: int
    decision_ms: int
    actionable_ms: int
    entry_open_ms: int
    exit_time_ms: int
    exit_contract_id: str
    scenario_id: str
    entry_open_price: float
    entry_fill_price: float
    hard_stop_price: float
    take_profit_price: float
    stop_dist_pct: float
    risk_1r_price_dist: float
    exit_raw_price: float
    exit_fill_price: float
    exit_reason: str
    ambiguous_intrabar_tie: bool
    bars_held_5m: int
    gross_r: float
    entry_fee_r: float
    exit_fee_r: float
    funding_r: float
    net_r: float
    funding_events: tuple[FundingCashflowEvent, ...]
    mark_kline_funding_count: int
    proxy_5m_funding_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "symbol": self.symbol,
            "side": self.side,
            "direction": self.direction,
            "decision_ms": self.decision_ms,
            "actionable_ms": self.actionable_ms,
            "entry_open_ms": self.entry_open_ms,
            "exit_time_ms": self.exit_time_ms,
            "exit_contract_id": self.exit_contract_id,
            "scenario_id": self.scenario_id,
            "entry_open_price": round(self.entry_open_price, 8),
            "entry_fill_price": round(self.entry_fill_price, 8),
            "hard_stop_price": round(self.hard_stop_price, 8),
            "take_profit_price": round(self.take_profit_price, 8),
            "stop_dist_pct": round(self.stop_dist_pct, 8),
            "risk_1r_price_dist": round(self.risk_1r_price_dist, 8),
            "exit_raw_price": round(self.exit_raw_price, 8),
            "exit_fill_price": round(self.exit_fill_price, 8),
            "exit_reason": self.exit_reason,
            "ambiguous_intrabar_tie": self.ambiguous_intrabar_tie,
            "bars_held_5m": self.bars_held_5m,
            "gross_r": round(self.gross_r, 8),
            "entry_fee_r": round(self.entry_fee_r, 8),
            "exit_fee_r": round(self.exit_fee_r, 8),
            "funding_r": round(self.funding_r, 8),
            "net_r": round(self.net_r, 8),
            "mark_kline_funding_count": self.mark_kline_funding_count,
            "proxy_5m_funding_count": self.proxy_5m_funding_count,
        }


@dataclass(slots=True)
class IndexedMarketSeries:
    """Sorted numpy-backed 5m execution bars, 5m mark closes, and funding settlements for one symbol."""

    symbol: str
    open_ms: np.ndarray
    close_ms: np.ndarray
    open_px: np.ndarray
    high_px: np.ndarray
    low_px: np.ndarray
    close_px: np.ndarray
    mark_close_ms: np.ndarray
    mark_close_px: np.ndarray
    funding_time_ms: np.ndarray
    funding_rate: np.ndarray

    @classmethod
    def from_dataframes(
        cls,
        symbol: str,
        klines_5m: pd.DataFrame,
        *,
        mark_klines_5m: pd.DataFrame | None = None,
        funding_df: pd.DataFrame | None = None,
        holdout_cutoff_ms: int = HOLDOUT_CUTOFF_MS,
    ) -> IndexedMarketSeries:
        """Build verified, strictly pre-cutoff numpy arrays from normalized 5m klines/mark/funding."""
        if klines_5m.empty:
            raise ResearchError(f"Empty 5m klines frame for {symbol}")
        k = klines_5m.sort_values("open_ms", kind="mergesort").reset_index(drop=True)
        o_ms = k["open_ms"].to_numpy(dtype="int64", copy=False)
        c_ms = k["close_ms"].to_numpy(dtype="int64", copy=False)
        if (o_ms >= c_ms).any():
            raise LookaheadError(f"{symbol} 5m klines contain open_ms >= close_ms")
        if (c_ms > holdout_cutoff_ms).any():
            raise ResearchError(
                f"{symbol} 5m klines cross sealed holdout boundary ({holdout_cutoff_ms})"
            )
        if "available_ms" in k.columns:
            avail = k["available_ms"].to_numpy(dtype="int64", copy=False)
            if (avail < c_ms).any():
                raise LookaheadError(f"{symbol} 5m klines contain available_ms < close_ms")
            if (avail > holdout_cutoff_ms).any():
                raise ResearchError(
                    f"{symbol} 5m klines available_ms exceeds holdout boundary ({holdout_cutoff_ms})"
                )

        if mark_klines_5m is not None and not mark_klines_5m.empty:
            m = mark_klines_5m.sort_values("close_ms", kind="mergesort").reset_index(drop=True)
            mc_ms = m["close_ms"].to_numpy(dtype="int64", copy=False)
            if (mc_ms > holdout_cutoff_ms).any():
                raise ResearchError(f"{symbol} mark_klines cross sealed holdout boundary")
            mc_px = pd.to_numeric(m["close"], errors="coerce").to_numpy(dtype="float64", copy=True)
        else:
            mc_ms = np.empty(0, dtype="int64")
            mc_px = np.empty(0, dtype="float64")

        if funding_df is not None and not funding_df.empty:
            t_col = "funding_time_ms" if "funding_time_ms" in funding_df.columns else "event_ms"
            r_col = "funding_rate" if "funding_rate" in funding_df.columns else "rate"
            f = funding_df.sort_values(t_col, kind="mergesort").reset_index(drop=True)
            f_ms = f[t_col].to_numpy(dtype="int64", copy=False)
            if (f_ms > holdout_cutoff_ms).any():
                raise ResearchError(f"{symbol} funding crosses sealed holdout boundary")
            f_rate = pd.to_numeric(f[r_col], errors="coerce").to_numpy(dtype="float64", copy=True)
        else:
            f_ms = np.empty(0, dtype="int64")
            f_rate = np.empty(0, dtype="float64")

        return cls(
            symbol=symbol.upper(),
            open_ms=o_ms.copy(),
            close_ms=c_ms.copy(),
            open_px=pd.to_numeric(k["open"], errors="coerce").to_numpy(dtype="float64", copy=True),
            high_px=pd.to_numeric(k["high"], errors="coerce").to_numpy(dtype="float64", copy=True),
            low_px=pd.to_numeric(k["low"], errors="coerce").to_numpy(dtype="float64", copy=True),
            close_px=pd.to_numeric(k["close"], errors="coerce").to_numpy(dtype="float64", copy=True),
            mark_close_ms=mc_ms.copy(),
            mark_close_px=mc_px,
            funding_time_ms=f_ms.copy(),
            funding_rate=f_rate,
        )

    def lookup_mark_price(self, ts_ms: int) -> tuple[float, str]:
        """Lookup mark price at or immediately before ts_ms using DATA03 R2 mark_klines else 5m close proxy."""
        if len(self.mark_close_ms) > 0:
            idx = int(np.searchsorted(self.mark_close_ms, ts_ms, side="right")) - 1
            if idx >= 0 and math.isfinite(float(self.mark_close_px[idx])):
                return float(self.mark_close_px[idx]), "DATA03_R2_MARK_KLINES"
        idx_k = int(np.searchsorted(self.close_ms, ts_ms, side="right")) - 1
        if idx_k >= 0 and math.isfinite(float(self.close_px[idx_k])):
            return float(self.close_px[idx_k]), "LAST_CLOSED_5M_PROXY"
        raise ResearchError(f"No mark or 5m close price available for {self.symbol} at {ts_ms}")

    def lookup_close_at_or_before(self, ts_ms: int) -> float:
        """Return last closed 5m close price with close_ms <= ts_ms for daily MTM valuation."""
        idx = int(np.searchsorted(self.close_ms, ts_ms, side="right")) - 1
        if idx < 0:
            raise ResearchError(f"No closed 5m bar available for {self.symbol} at or before {ts_ms}")
        return float(self.close_px[idx])


def _reject_real_source_object(obj: Any, *, field_name: str) -> None:
    """Fail closed if a caller attempts to pass real-source / file / DataFrame objects into synthetic APIs."""
    if obj is None:
        return
    if isinstance(obj, (Path, str, bytes, pd.DataFrame, pd.Series, IndexedMarketSeries)):
        raise ResearchError(
            f"Synthetic path rejects real/unverified source object for {field_name!r}: "
            f"{type(obj).__name__}"
        )
    cls_name = type(obj).__name__
    if cls_name in _REAL_SOURCE_CLASS_NAMES:
        raise ResearchError(
            f"Synthetic path rejects real-source type {cls_name!r} for {field_name!r}"
        )
    for forbidden_attr in ("store_root", "manifest_path", "inventory_path", "partition_key"):
        if hasattr(obj, forbidden_attr):
            raise ResearchError(
                f"Synthetic path rejects object with real-source attribute {forbidden_attr!r} "
                f"for {field_name!r}"
            )


class SyntheticMarketSeries:
    """Sealed synthetic-only 5m series for isolated tests; cannot wrap or accept real-source objects."""

    __slots__ = (
        "__weakref__",
        "_synthetic_token",
        "close_ms",
        "close_px",
        "funding_rate",
        "funding_time_ms",
        "high_px",
        "low_px",
        "mark_close_ms",
        "mark_close_px",
        "open_ms",
        "open_px",
        "symbol",
    )

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("SyntheticMarketSeries cannot be subclassed")

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if kwargs.get("_token") is not _SYNTHETIC_ORIGIN_TOKEN:
            raise ResearchError(
                "SyntheticMarketSeries must be constructed via build_synthetic_market_series()"
            )
        return super().__new__(cls)

    def __init__(
        self,
        *,
        symbol: str,
        open_ms: np.ndarray,
        close_ms: np.ndarray,
        open_px: np.ndarray,
        high_px: np.ndarray,
        low_px: np.ndarray,
        close_px: np.ndarray,
        mark_close_ms: np.ndarray,
        mark_close_px: np.ndarray,
        funding_time_ms: np.ndarray,
        funding_rate: np.ndarray,
        _token: object = None,
    ) -> None:
        if _token is not _SYNTHETIC_ORIGIN_TOKEN:
            raise ResearchError(
                "SyntheticMarketSeries must be constructed via build_synthetic_market_series()"
            )
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "open_ms", open_ms)
        object.__setattr__(self, "close_ms", close_ms)
        object.__setattr__(self, "open_px", open_px)
        object.__setattr__(self, "high_px", high_px)
        object.__setattr__(self, "low_px", low_px)
        object.__setattr__(self, "close_px", close_px)
        object.__setattr__(self, "mark_close_ms", mark_close_ms)
        object.__setattr__(self, "mark_close_px", mark_close_px)
        object.__setattr__(self, "funding_time_ms", funding_time_ms)
        object.__setattr__(self, "funding_rate", funding_rate)
        object.__setattr__(self, "_synthetic_token", _token)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("SyntheticMarketSeries is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("SyntheticMarketSeries is immutable")

    def __copy__(self) -> SyntheticMarketSeries:
        raise ResearchError("SyntheticMarketSeries cannot be copied")

    def __deepcopy__(self, memo: Any) -> SyntheticMarketSeries:
        raise ResearchError("SyntheticMarketSeries cannot be deep-copied")

    def __reduce__(self) -> Any:
        raise ResearchError("SyntheticMarketSeries cannot be pickled")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise ResearchError("SyntheticMarketSeries cannot be pickled")

    def __getstate__(self) -> Any:
        raise ResearchError("SyntheticMarketSeries cannot be pickled")

    def __setstate__(self, state: Any) -> None:
        raise ResearchError("SyntheticMarketSeries cannot be unpickled")

    def lookup_mark_price(self, ts_ms: int) -> tuple[float, str]:
        if len(self.mark_close_ms) > 0:
            idx = int(np.searchsorted(self.mark_close_ms, ts_ms, side="right")) - 1
            if idx >= 0 and math.isfinite(float(self.mark_close_px[idx])):
                return float(self.mark_close_px[idx]), "DATA03_R2_MARK_KLINES"
        idx_k = int(np.searchsorted(self.close_ms, ts_ms, side="right")) - 1
        if idx_k >= 0 and math.isfinite(float(self.close_px[idx_k])):
            return float(self.close_px[idx_k]), "LAST_CLOSED_5M_PROXY"
        raise ResearchError(f"No mark or 5m close price available for {self.symbol} at {ts_ms}")

    def lookup_close_at_or_before(self, ts_ms: int) -> float:
        idx = int(np.searchsorted(self.close_ms, ts_ms, side="right")) - 1
        if idx < 0:
            raise ResearchError(f"No closed 5m bar available for {self.symbol} at or before {ts_ms}")
        return float(self.close_px[idx])


def build_synthetic_market_series(
    symbol: str,
    *,
    open_ms: Sequence[int] | np.ndarray,
    close_ms: Sequence[int] | np.ndarray,
    open_px: Sequence[float] | np.ndarray,
    high_px: Sequence[float] | np.ndarray,
    low_px: Sequence[float] | np.ndarray,
    close_px: Sequence[float] | np.ndarray,
    mark_close_ms: Sequence[int] | np.ndarray | None = None,
    mark_close_px: Sequence[float] | np.ndarray | None = None,
    funding_time_ms: Sequence[int] | np.ndarray | None = None,
    funding_rate: Sequence[float] | np.ndarray | None = None,
    holdout_cutoff_ms: int = HOLDOUT_CUTOFF_MS,
) -> SyntheticMarketSeries:
    """Build an isolated in-memory synthetic market series strictly from numeric sequences/arrays.

    Rejects real-source objects (DataFrames, IndexedMarketSeries, Paths, DataCatalog, FeatureStoreReader).
    """
    for fname, val in (
        ("open_ms", open_ms),
        ("close_ms", close_ms),
        ("open_px", open_px),
        ("high_px", high_px),
        ("low_px", low_px),
        ("close_px", close_px),
        ("mark_close_ms", mark_close_ms),
        ("mark_close_px", mark_close_px),
        ("funding_time_ms", funding_time_ms),
        ("funding_rate", funding_rate),
    ):
        _reject_real_source_object(val, field_name=fname)

    o_ms = np.asarray(open_ms, dtype="int64").copy()
    c_ms = np.asarray(close_ms, dtype="int64").copy()
    o_px = np.asarray(open_px, dtype="float64").copy()
    h_px = np.asarray(high_px, dtype="float64").copy()
    l_px = np.asarray(low_px, dtype="float64").copy()
    c_px = np.asarray(close_px, dtype="float64").copy()
    if len(o_ms) == 0:
        raise ResearchError(f"Empty synthetic 5m series for {symbol}")
    if not (len(o_ms) == len(c_ms) == len(o_px) == len(h_px) == len(l_px) == len(c_px)):
        raise ResearchError("Synthetic OHLCV arrays must have identical length")
    order = np.argsort(o_ms, kind="mergesort")
    o_ms, c_ms = o_ms[order], c_ms[order]
    o_px, h_px, l_px, c_px = o_px[order], h_px[order], l_px[order], c_px[order]
    if (o_ms >= c_ms).any():
        raise LookaheadError(f"{symbol} synthetic 5m bars contain open_ms >= close_ms")
    if (c_ms > holdout_cutoff_ms).any():
        raise ResearchError(f"{symbol} synthetic 5m bars cross sealed holdout boundary ({holdout_cutoff_ms})")

    if mark_close_ms is not None and mark_close_px is not None:
        mc_ms = np.asarray(mark_close_ms, dtype="int64").copy()
        mc_px = np.asarray(mark_close_px, dtype="float64").copy()
        if len(mc_ms) != len(mc_px):
            raise ResearchError("Synthetic mark_close_ms and mark_close_px lengths differ")
        if len(mc_ms) > 0:
            m_ord = np.argsort(mc_ms, kind="mergesort")
            mc_ms, mc_px = mc_ms[m_ord], mc_px[m_ord]
            if (mc_ms > holdout_cutoff_ms).any():
                raise ResearchError(f"{symbol} synthetic mark_klines cross sealed holdout boundary")
    else:
        mc_ms = np.empty(0, dtype="int64")
        mc_px = np.empty(0, dtype="float64")

    if funding_time_ms is not None and funding_rate is not None:
        f_ms = np.asarray(funding_time_ms, dtype="int64").copy()
        f_rt = np.asarray(funding_rate, dtype="float64").copy()
        if len(f_ms) != len(f_rt):
            raise ResearchError("Synthetic funding_time_ms and funding_rate lengths differ")
        if len(f_ms) > 0:
            f_ord = np.argsort(f_ms, kind="mergesort")
            f_ms, f_rt = f_ms[f_ord], f_rt[f_ord]
            if (f_ms > holdout_cutoff_ms).any():
                raise ResearchError(f"{symbol} synthetic funding crosses sealed holdout boundary")
    else:
        f_ms = np.empty(0, dtype="int64")
        f_rt = np.empty(0, dtype="float64")

    series = SyntheticMarketSeries(
        symbol=symbol.upper(),
        open_ms=o_ms,
        close_ms=c_ms,
        open_px=o_px,
        high_px=h_px,
        low_px=l_px,
        close_px=c_px,
        mark_close_ms=mc_ms,
        mark_close_px=mc_px,
        funding_time_ms=f_ms,
        funding_rate=f_rt,
        _token=_SYNTHETIC_ORIGIN_TOKEN,
    )
    _ISSUED_SYNTHETIC_SERIES.add(series)
    return series


def _assert_synthetic_series(series: Any) -> SyntheticMarketSeries:
    if type(series) is not SyntheticMarketSeries:
        raise ResearchError(
            "Isolated synthetic replay rejects real or non-synthetic market series "
            f"(got {type(series).__name__!r})"
        )
    try:
        tok = object.__getattribute__(series, "_synthetic_token")
    except AttributeError as exc:
        raise ResearchError("Malformed or uninitialized SyntheticMarketSeries rejected") from exc
    if tok is not _SYNTHETIC_ORIGIN_TOKEN or series not in _ISSUED_SYNTHETIC_SERIES:
        raise ResearchError("SyntheticMarketSeries provenance check failed (forged/copied)")
    return series


def _assert_synthetic_event_id(event_id: Any) -> None:
    eid = str(event_id)
    if eid.startswith("VCR1:") or not eid.startswith(SYNTHETIC_EVENT_ID_PREFIX):
        raise ResearchError(
            f"Isolated synthetic path rejects non-synthetic or real-manifest event_id {eid!r}; "
            f"must start with {SYNTHETIC_EVENT_ID_PREFIX!r}"
        )


def _assert_synthetic_event_row(event_row: Any) -> Mapping[str, Any]:
    if not isinstance(event_row, Mapping):
        raise ResearchError(
            f"Isolated synthetic replay expects an in-memory mapping, got {type(event_row).__name__!r}"
        )
    if "event_id" not in event_row:
        raise ResearchError("Synthetic event_row missing required 'event_id'")
    _assert_synthetic_event_id(event_row["event_id"])
    return event_row


def _compute_funding_events(
    series: IndexedMarketSeries | SyntheticMarketSeries,
    *,
    entry_open_ms: int,
    exit_time_ms: int,
    direction: int,
    qty_per_1r: float,
    funding_mode: str,
) -> tuple[tuple[FundingCashflowEvent, ...], float, int, int]:
    """Accrue chronological funding settlements strictly in (entry_open_ms, exit_time_ms]."""
    if len(series.funding_time_ms) == 0 or exit_time_ms <= entry_open_ms:
        return (), 0.0, 0, 0
    lo = int(np.searchsorted(series.funding_time_ms, entry_open_ms, side="right"))
    hi = int(np.searchsorted(series.funding_time_ms, exit_time_ms, side="right"))
    if hi <= lo:
        return (), 0.0, 0, 0

    events: list[FundingCashflowEvent] = []
    total_r = 0.0
    mark_cnt = 0
    proxy_cnt = 0
    for idx in range(lo, hi):
        ft_ms = int(series.funding_time_ms[idx])
        rate = float(series.funding_rate[idx])
        if not math.isfinite(rate):
            continue
        mark_px, src = series.lookup_mark_price(ft_ms)
        if src == "DATA03_R2_MARK_KLINES":
            mark_cnt += 1
        else:
            proxy_cnt += 1
        raw_cf_r = -float(direction) * rate * mark_px * qty_per_1r
        if funding_mode == "SIGNED_1X":
            applied = raw_cf_r
        elif funding_mode == "ADVERSE_ONLY_1X":
            applied = min(0.0, raw_cf_r)
        elif funding_mode == "ADVERSE_ONLY_1_5X":
            applied = 1.5 * min(0.0, raw_cf_r)
        else:
            raise ResearchError(f"Unsupported funding_mode: {funding_mode!r}")
        total_r += applied
        events.append(
            FundingCashflowEvent(
                funding_time_ms=ft_ms,
                rate=rate,
                mark_price=mark_px,
                mark_source=src,
                raw_cashflow_r=raw_cf_r,
                applied_cashflow_r=applied,
            )
        )
    return tuple(events), total_r, mark_cnt, proxy_cnt


def _replay_single_candidate_impl(
    event_row: Mapping[str, Any],
    series: IndexedMarketSeries | SyntheticMarketSeries,
    *,
    scenario: ExecutionScenarioSpec | str = "S1_BASE",
    exit_contract_id: str = ML02B_PRIMARY_EXIT_ID,
    holdout_cutoff_ms: int = HOLDOUT_CUTOFF_MS,
    access_capability: LedgerAccessCapability | None = None,
    expected_digests: PilotIdentityDigests | None = None,
    verify_live_ledger: bool = True,
) -> ReplayedTradeOutcome:
    """Internal 5m bar-modeled replay implementation; enforces capability or synthetic boundary unconditionally."""
    if type(series) is SyntheticMarketSeries:
        _assert_synthetic_series(series)
        _assert_synthetic_event_row(event_row)
    elif type(series) is IndexedMarketSeries:
        verify_access_capability(
            access_capability,
            expected_digests=expected_digests,
            verify_live_ledger=verify_live_ledger,
        )
    else:
        raise ResearchError(f"Unsupported series type for replay: {type(series).__name__!r}")
    sc = SCENARIO_BY_ID[scenario] if isinstance(scenario, str) else scenario
    symbol = str(event_row["symbol"]).upper()
    if symbol != series.symbol:
        raise ResearchError(f"Symbol mismatch: event {symbol} vs series {series.symbol}")
    tick = CANONICAL_TICK_SIZES.get(symbol)
    if tick is None:
        raise ResearchError(f"Unsupported symbol without canonical tick geometry: {symbol}")

    direction = int(event_row["direction"])
    if direction not in (-1, 1):
        raise ResearchError(f"Invalid direction {direction!r}")
    side = "LONG" if direction == 1 else "SHORT"
    decision_ms = int(event_row["decision_ms"])
    actionable_ms = int(event_row["actionable_ms"])
    base_entry_ms = int(event_row["next_eligible_5m_open_ms"])
    if base_entry_ms < actionable_ms:
        raise LookaheadError(
            f"Event {event_row['event_id']} has next_eligible_5m_open_ms < actionable_ms"
        )
    entry_open_ms = base_entry_ms + sc.entry_delay_bars_5m * EXEC_FRAME_MS

    max_bars = (
        EXIT_A_MAX_HOLD_BARS_5M
        if exit_contract_id == ML02B_PRIMARY_EXIT_ID
        else EXIT_B_MAX_HOLD_BARS_5M
        if exit_contract_id == ML02B_SECONDARY_DIAG_EXIT_ID
        else -1
    )
    if max_bars <= 0:
        raise ResearchError(f"Unsupported exit_contract_id: {exit_contract_id!r}")

    horizon_end_ms = entry_open_ms + max_bars * EXEC_FRAME_MS
    if horizon_end_ms > holdout_cutoff_ms:
        raise ResearchError(
            f"Event {event_row['event_id']} horizon_end_ms ({horizon_end_ms}) exceeds holdout ({holdout_cutoff_ms})"
        )

    start_idx = int(np.searchsorted(series.open_ms, entry_open_ms, side="left"))
    if start_idx >= len(series.open_ms) or int(series.open_ms[start_idx]) != entry_open_ms:
        raise ResearchError(
            f"Missing exact 5m entry bar at {entry_open_ms} for {symbol} ({event_row['event_id']})"
        )

    atr_pct = float(event_row["atr_pct_14"])
    if not math.isfinite(atr_pct) or atr_pct <= 0.0:
        raise ResearchError(f"Non-finite or non-positive atr_pct_14={atr_pct!r}")

    entry_open_px = float(series.open_px[start_idx])
    stop_dist_pct = max(float(RISK_ATR_MULT) * atr_pct, float(RISK_FLOOR_PCT))
    raw_stop = entry_open_px * (1.0 - direction * stop_dist_pct)
    raw_tp = entry_open_px * (1.0 + direction * float(EXIT_A_TAKE_PROFIT_R) * stop_dist_pct)

    hard_stop_px = round_tick_adverse_stop(raw_stop, tick, direction)
    take_profit_px = round_tick_conservative_tp(raw_tp, tick, direction)
    risk_1r_dist = abs(entry_open_px - hard_stop_px)
    if risk_1r_dist <= 0.0:
        raise ResearchError(f"Degenerate zero 1R price distance on {event_row['event_id']}")
    qty_per_1r = 1.0 / risk_1r_dist

    slip_frac = sc.slip_side_bps / 10_000.0
    fee_frac = sc.fee_side_bps / 10_000.0
    entry_fill_px = entry_open_px * (1.0 + direction * slip_frac)

    # Walk 5m bars up to max_bars (capped at horizon_end_ms)
    end_idx = min(start_idx + max_bars, len(series.open_ms))
    exit_raw_px: float | None = None
    exit_time_ms: int | None = None
    exit_reason = ""
    ambiguous = False
    bars_held = 0

    if exit_contract_id == ML02B_PRIMARY_EXIT_ID:
        for offset, idx in enumerate(range(start_idx, end_idx)):
            if int(series.open_ms[idx]) >= horizon_end_ms:
                break
            bars_held = offset + 1
            b_open = float(series.open_px[idx])
            b_high = float(series.high_px[idx])
            b_low = float(series.low_px[idx])
            b_close = float(series.close_px[idx])
            b_close_ms = int(series.close_ms[idx])

            # 1. Opening adverse gap-through stop takes immediate precedence.
            gap_stop = (direction == 1 and b_open <= hard_stop_px) or (
                direction == -1 and b_open >= hard_stop_px
            )
            if gap_stop:
                exit_raw_px = b_open  # ADVERSE_OPEN_OR_STOP
                exit_time_ms = int(series.open_ms[idx]) if offset > 0 else b_close_ms
                exit_reason = "HARD_STOP_GAP"
                break

            stop_hit = (direction == 1 and b_low <= hard_stop_px) or (
                direction == -1 and b_high >= hard_stop_px
            )
            tp_hit = (direction == 1 and b_high >= take_profit_px) or (
                direction == -1 and b_low <= take_profit_px
            )

            # 2. Intrabar simultaneous touch -> STOP_BEFORE_ORDERED_TARGETS (marked ambiguous)
            if stop_hit and tp_hit:
                exit_raw_px = hard_stop_px
                exit_time_ms = b_close_ms
                exit_reason = "HARD_STOP_TIE_AMBIGUOUS"
                ambiguous = True
                break
            if stop_hit:
                exit_raw_px = hard_stop_px
                exit_time_ms = b_close_ms
                exit_reason = "HARD_STOP"
                break
            if tp_hit:
                exit_raw_px = take_profit_px
                exit_time_ms = b_close_ms
                exit_reason = "TAKE_PROFIT_2R"
                break

            # 3. Terminal bar check (HARD_STOP_BEFORE_TIME_EXIT already handled above)
            is_last_bar = (offset + 1 == max_bars) or (idx + 1 == end_idx) or (
                int(series.open_ms[idx + 1]) >= horizon_end_ms
            )
            if is_last_bar:
                exit_raw_px = b_close
                exit_time_ms = b_close_ms
                exit_reason = "TIME_EXIT_24H"
                break
    else:
        # Diagnostic EXIT_B_STAGED_TRAIL_48H: 50% TP1 at +1.5R + breakeven + 1.0R trail up to 48h
        tp1_px = round_tick_conservative_tp(
            entry_open_px * (1.0 + direction * 1.5 * stop_dist_pct), tick, direction
        )
        tp1_taken = False
        active_stop = hard_stop_px
        best_fav = entry_open_px
        realized_part_r = 0.0
        rem_weight = 1.0

        for offset, idx in enumerate(range(start_idx, end_idx)):
            if int(series.open_ms[idx]) >= horizon_end_ms:
                break
            bars_held = offset + 1
            b_open = float(series.open_px[idx])
            b_high = float(series.high_px[idx])
            b_low = float(series.low_px[idx])
            b_close = float(series.close_px[idx])
            b_close_ms = int(series.close_ms[idx])

            gap_stop = (direction == 1 and b_open <= active_stop) or (
                direction == -1 and b_open >= active_stop
            )
            if gap_stop:
                exit_raw_px = b_open
                exit_time_ms = int(series.open_ms[idx]) if offset > 0 else b_close_ms
                exit_reason = "EXIT_B_TRAIL_STOP_GAP" if tp1_taken else "EXIT_B_HARD_STOP_GAP"
                break

            stop_hit = (direction == 1 and b_low <= active_stop) or (
                direction == -1 and b_high >= active_stop
            )
            tp1_hit = (not tp1_taken) and (
                (direction == 1 and b_high >= tp1_px) or (direction == -1 and b_low <= tp1_px)
            )
            if stop_hit and tp1_hit:
                exit_raw_px = active_stop
                exit_time_ms = b_close_ms
                exit_reason = "EXIT_B_STOP_TIE_AMBIGUOUS"
                ambiguous = True
                break
            if stop_hit:
                exit_raw_px = active_stop
                exit_time_ms = b_close_ms
                exit_reason = "EXIT_B_TRAIL_STOP" if tp1_taken else "EXIT_B_HARD_STOP"
                break
            if tp1_hit:
                tp1_taken = True
                tp1_fill = tp1_px * (1.0 - direction * slip_frac)
                realized_part_r += 0.5 * direction * (tp1_fill - entry_fill_px) * qty_per_1r
                rem_weight = 0.5
                best_fav = max(best_fav, b_high) if direction == 1 else min(best_fav, b_low)
                active_stop = entry_open_px  # Move stop to breakeven after TP1

            if tp1_taken:
                best_fav = max(best_fav, b_high) if direction == 1 else min(best_fav, b_low)
                trail_lvl = best_fav - direction * risk_1r_dist
                active_stop = (
                    max(active_stop, trail_lvl) if direction == 1 else min(active_stop, trail_lvl)
                )

            is_last_bar = (offset + 1 == max_bars) or (idx + 1 == end_idx) or (
                int(series.open_ms[idx + 1]) >= horizon_end_ms
            )
            if is_last_bar:
                exit_raw_px = b_close
                exit_time_ms = b_close_ms
                exit_reason = "EXIT_B_TIME_48H"
                break

        if exit_raw_px is not None and exit_time_ms is not None:
            rem_fill = exit_raw_px * (1.0 - direction * slip_frac)
            gross_r = realized_part_r + rem_weight * direction * (rem_fill - entry_fill_px) * qty_per_1r
            entry_fee_r = entry_fill_px * qty_per_1r * fee_frac
            exit_fee_r = (
                (0.5 * tp1_px * (1.0 - direction * slip_frac) + 0.5 * rem_fill)
                if tp1_taken
                else rem_fill
            ) * qty_per_1r * fee_frac
            fund_evts, funding_r, mk_cnt, px_cnt = _compute_funding_events(
                series,
                entry_open_ms=entry_open_ms,
                exit_time_ms=exit_time_ms,
                direction=direction,
                qty_per_1r=qty_per_1r,
                funding_mode=sc.funding_mode,
            )
            net_r = gross_r - entry_fee_r - exit_fee_r + funding_r
            return ReplayedTradeOutcome(
                event_id=str(event_row["event_id"]),
                symbol=symbol,
                side=side,
                direction=direction,
                decision_ms=decision_ms,
                actionable_ms=actionable_ms,
                entry_open_ms=entry_open_ms,
                exit_time_ms=exit_time_ms,
                exit_contract_id=exit_contract_id,
                scenario_id=sc.scenario_id,
                entry_open_price=entry_open_px,
                entry_fill_price=entry_fill_px,
                hard_stop_price=hard_stop_px,
                take_profit_price=take_profit_px,
                stop_dist_pct=stop_dist_pct,
                risk_1r_price_dist=risk_1r_dist,
                exit_raw_price=exit_raw_px,
                exit_fill_price=rem_fill,
                exit_reason=exit_reason,
                ambiguous_intrabar_tie=ambiguous,
                bars_held_5m=bars_held,
                gross_r=gross_r,
                entry_fee_r=entry_fee_r,
                exit_fee_r=exit_fee_r,
                funding_r=funding_r,
                net_r=net_r,
                funding_events=fund_evts,
                mark_kline_funding_count=mk_cnt,
                proxy_5m_funding_count=px_cnt,
            )

    if exit_raw_px is None or exit_time_ms is None:
        raise ResearchError(f"Replay failed to resolve exit for {event_row['event_id']}")

    exit_fill_px = exit_raw_px * (1.0 - direction * slip_frac)
    gross_r = direction * (exit_fill_px - entry_fill_px) * qty_per_1r
    entry_fee_r = entry_fill_px * qty_per_1r * fee_frac
    exit_fee_r = exit_fill_px * qty_per_1r * fee_frac
    fund_evts, funding_r, mk_cnt, px_cnt = _compute_funding_events(
        series,
        entry_open_ms=entry_open_ms,
        exit_time_ms=exit_time_ms,
        direction=direction,
        qty_per_1r=qty_per_1r,
        funding_mode=sc.funding_mode,
    )
    net_r = gross_r - entry_fee_r - exit_fee_r + funding_r

    return ReplayedTradeOutcome(
        event_id=str(event_row["event_id"]),
        symbol=symbol,
        side=side,
        direction=direction,
        decision_ms=decision_ms,
        actionable_ms=actionable_ms,
        entry_open_ms=entry_open_ms,
        exit_time_ms=exit_time_ms,
        exit_contract_id=exit_contract_id,
        scenario_id=sc.scenario_id,
        entry_open_price=entry_open_px,
        entry_fill_price=entry_fill_px,
        hard_stop_price=hard_stop_px,
        take_profit_price=take_profit_px,
        stop_dist_pct=stop_dist_pct,
        risk_1r_price_dist=risk_1r_dist,
        exit_raw_price=exit_raw_px,
        exit_fill_price=exit_fill_px,
        exit_reason=exit_reason,
        ambiguous_intrabar_tie=ambiguous,
        bars_held_5m=bars_held,
        gross_r=gross_r,
        entry_fee_r=entry_fee_r,
        exit_fee_r=exit_fee_r,
        funding_r=funding_r,
        net_r=net_r,
        funding_events=fund_evts,
        mark_kline_funding_count=mk_cnt,
        proxy_5m_funding_count=px_cnt,
    )


def replay_single_candidate(
    event_row: Mapping[str, Any],
    series: IndexedMarketSeries,
    *,
    access_capability: LedgerAccessCapability,
    expected_digests: PilotIdentityDigests | None = None,
    scenario: ExecutionScenarioSpec | str = "S1_BASE",
    exit_contract_id: str = ML02B_PRIMARY_EXIT_ID,
    holdout_cutoff_ms: int = HOLDOUT_CUTOFF_MS,
) -> ReplayedTradeOutcome:
    """Replay one candidate event on real market series strictly after live capability verification."""
    if type(series) is not IndexedMarketSeries:
        raise ResearchError(
            f"replay_single_candidate requires IndexedMarketSeries, got {type(series).__name__!r}"
        )
    verify_access_capability(access_capability, expected_digests=expected_digests)
    return _replay_single_candidate_impl(
        event_row,
        series,
        scenario=scenario,
        exit_contract_id=exit_contract_id,
        holdout_cutoff_ms=holdout_cutoff_ms,
        access_capability=access_capability,
        expected_digests=expected_digests,
        verify_live_ledger=False,
    )


def replay_synthetic_candidate(
    event_row: Mapping[str, Any],
    series: SyntheticMarketSeries,
    *,
    scenario: ExecutionScenarioSpec | str = "S1_BASE",
    exit_contract_id: str = ML02B_PRIMARY_EXIT_ID,
    holdout_cutoff_ms: int = HOLDOUT_CUTOFF_MS,
) -> ReplayedTradeOutcome:
    """Isolated synthetic-only candidate replay; rejects real IndexedMarketSeries and VCR1 events."""
    syn_series = _assert_synthetic_series(series)
    syn_row = _assert_synthetic_event_row(event_row)
    return _replay_single_candidate_impl(
        syn_row,
        syn_series,
        scenario=scenario,
        exit_contract_id=exit_contract_id,
        holdout_cutoff_ms=holdout_cutoff_ms,
    )


# ---------------------------------------------------------------------------
# Downstream SINGLE_POSITION_PER_SYMBOL Occupancy & Daily MTM Equity Engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OccupancyReplayResult:
    """Result of applying downstream SINGLE_POSITION_PER_SYMBOL occupancy to selected candidates."""

    executed_trades: tuple[ReplayedTradeOutcome, ...]
    occupancy_blocked_ids: tuple[str, ...]
    rejection_reasons: dict[str, str]  # event_id -> "BELOW_THRESHOLD" | "OCCUPANCY_BLOCKED"


def apply_single_position_per_symbol_occupancy(
    candidate_event_ids: Sequence[str],
    selected_flags: Mapping[str, bool],
    outcomes_by_id: Mapping[str, ReplayedTradeOutcome],
) -> OccupancyReplayResult:
    """Apply downstream SINGLE_POSITION_PER_SYMBOL occupancy strictly chronologically per symbol.

    Candidate generation remains 100% occupancy-free; occupancy is simulated ONLY here.
    """
    ordered_ids = sorted(
        candidate_event_ids,
        key=lambda eid: (
            outcomes_by_id[eid].entry_open_ms,
            outcomes_by_id[eid].symbol,
            eid,
        ),
    )
    active_exit_ms: dict[str, int] = {}
    executed: list[ReplayedTradeOutcome] = []
    occ_blocked: list[str] = []
    reasons: dict[str, str] = {}

    for eid in ordered_ids:
        if not selected_flags.get(eid, False):
            reasons[eid] = "BELOW_THRESHOLD"
            continue
        tr = outcomes_by_id[eid]
        cur_exit = active_exit_ms.get(tr.symbol)
        if cur_exit is not None and tr.entry_open_ms < cur_exit:
            occ_blocked.append(eid)
            reasons[eid] = "OCCUPANCY_BLOCKED"
            continue
        executed.append(tr)
        active_exit_ms[tr.symbol] = tr.exit_time_ms

    return OccupancyReplayResult(
        executed_trades=tuple(executed),
        occupancy_blocked_ids=tuple(occ_blocked),
        rejection_reasons=reasons,
    )


@dataclass(frozen=True, slots=True)
class DailyMtmPanel:
    """Synchronized UTC daily marked-to-market R-return series with exact conservation check."""

    day_start_ms: tuple[int, ...]
    daily_mtm_r: np.ndarray
    cumulative_equity_r: np.ndarray
    active_position_days: int
    open_at_close_days: int
    nonzero_mtm_days: int
    sum_daily_mtm_r: float
    sum_trade_net_r: float
    conservation_abs_diff: float
    conservation_passed: bool


def _build_daily_mtm_panel_impl(
    trades: Sequence[ReplayedTradeOutcome],
    series_by_symbol: Mapping[str, IndexedMarketSeries | SyntheticMarketSeries],
    *,
    start_ms: int,
    end_ms: int,
    conservation_tol: float = MTM_CONSERVATION_TOL,
    access_capability: LedgerAccessCapability | None = None,
    expected_digests: PilotIdentityDigests | None = None,
    verify_live_ledger: bool = True,
) -> DailyMtmPanel:
    """Internal telescoping UTC daily MTM equity engine; enforces capability or synthetic boundary unconditionally."""
    series_list = list(series_by_symbol.values())
    if series_list and all(type(s) is SyntheticMarketSeries for s in series_list):
        for s in series_list:
            _assert_synthetic_series(s)
        for tr in trades:
            _assert_synthetic_event_id(tr.event_id)
    else:
        verify_access_capability(
            access_capability,
            expected_digests=expected_digests,
            verify_live_ledger=verify_live_ledger,
        )
        for sym, s in series_by_symbol.items():
            if type(s) is not IndexedMarketSeries:
                raise ResearchError(
                    f"Real daily MTM panel requires IndexedMarketSeries for {sym!r}, "
                    f"got {type(s).__name__!r}"
                )
    if end_ms <= start_ms or (end_ms - start_ms) % DAY != 0:
        raise ResearchError(
            f"Daily MTM window [{start_ms}, {end_ms}) must be positive whole UTC days"
        )
    n_days = (end_ms - start_ms) // DAY
    day_starts = tuple(start_ms + d * DAY for d in range(n_days))
    cum_eq = np.zeros(n_days, dtype="float64")
    active_days = 0
    open_at_close_days = 0

    for d_idx, d_start in enumerate(day_starts):
        d_end = d_start + DAY
        eq_val = 0.0
        any_active = False
        any_open_close = False

        for tr in trades:
            if tr.entry_open_ms < d_end and tr.exit_time_ms > d_start:
                any_active = True
            if tr.exit_time_ms <= d_end:
                eq_val += tr.net_r
            elif tr.entry_open_ms < d_end:
                any_open_close = True
                series = series_by_symbol[tr.symbol]
                mark_px = series.lookup_close_at_or_before(d_end)
                qty = 1.0 / tr.risk_1r_price_dist
                unrl_r = tr.direction * (mark_px - tr.entry_fill_price) * qty
                fund_so_far = sum(
                    fe.applied_cashflow_r for fe in tr.funding_events if fe.funding_time_ms <= d_end
                )
                eq_val += unrl_r - tr.entry_fee_r + fund_so_far

        cum_eq[d_idx] = eq_val
        if any_active:
            active_days += 1
        if any_open_close:
            open_at_close_days += 1

    daily_r = np.empty(n_days, dtype="float64")
    daily_r[0] = cum_eq[0]
    if n_days > 1:
        daily_r[1:] = np.diff(cum_eq)

    sum_daily = float(np.sum(daily_r))
    sum_trades = float(sum(tr.net_r for tr in trades))
    abs_diff = abs(sum_daily - sum_trades)
    nonzero_days = int(np.sum(np.abs(daily_r) > 0.0))

    return DailyMtmPanel(
        day_start_ms=day_starts,
        daily_mtm_r=daily_r,
        cumulative_equity_r=cum_eq,
        active_position_days=active_days,
        open_at_close_days=open_at_close_days,
        nonzero_mtm_days=nonzero_days,
        sum_daily_mtm_r=sum_daily,
        sum_trade_net_r=sum_trades,
        conservation_abs_diff=abs_diff,
        conservation_passed=abs_diff < conservation_tol,
    )


def build_daily_mtm_panel(
    trades: Sequence[ReplayedTradeOutcome],
    series_by_symbol: Mapping[str, IndexedMarketSeries],
    *,
    access_capability: LedgerAccessCapability,
    start_ms: int,
    end_ms: int,
    expected_digests: PilotIdentityDigests | None = None,
    conservation_tol: float = MTM_CONSERVATION_TOL,
) -> DailyMtmPanel:
    """Build daily MTM equity panel on real market series strictly after capability verification."""
    verify_access_capability(access_capability, expected_digests=expected_digests)
    for sym, series in series_by_symbol.items():
        if type(series) is not IndexedMarketSeries:
            raise ResearchError(
                f"build_daily_mtm_panel requires IndexedMarketSeries for {sym!r}, "
                f"got {type(series).__name__!r}"
            )
    return _build_daily_mtm_panel_impl(
        trades,
        series_by_symbol,
        start_ms=start_ms,
        end_ms=end_ms,
        conservation_tol=conservation_tol,
        access_capability=access_capability,
        expected_digests=expected_digests,
        verify_live_ledger=False,
    )


def build_synthetic_daily_mtm_panel(
    trades: Sequence[ReplayedTradeOutcome],
    series_by_symbol: Mapping[str, SyntheticMarketSeries],
    *,
    start_ms: int,
    end_ms: int,
    conservation_tol: float = MTM_CONSERVATION_TOL,
) -> DailyMtmPanel:
    """Isolated synthetic-only daily MTM panel builder; rejects real series and VCR1 trades."""
    for series in series_by_symbol.values():
        _assert_synthetic_series(series)
    for tr in trades:
        _assert_synthetic_event_id(tr.event_id)
    return _build_daily_mtm_panel_impl(
        trades,
        series_by_symbol,
        start_ms=start_ms,
        end_ms=end_ms,
        conservation_tol=conservation_tol,
    )


__all__ = [
    "SYNTHETIC_EVENT_ID_PREFIX",
    "DailyMtmPanel",
    "FundingCashflowEvent",
    "IndexedMarketSeries",
    "OccupancyReplayResult",
    "ReplayedTradeOutcome",
    "SyntheticMarketSeries",
    "apply_single_position_per_symbol_occupancy",
    "build_daily_mtm_panel",
    "build_synthetic_daily_mtm_panel",
    "build_synthetic_market_series",
    "replay_single_candidate",
    "replay_synthetic_candidate",
    "round_tick_adverse_stop",
    "round_tick_conservative_tp",
]
