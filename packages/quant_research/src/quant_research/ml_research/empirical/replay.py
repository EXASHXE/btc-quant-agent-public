"""Causal 5m bar-modeled replay, funding accrual, occupancy, and daily MTM conservation engine."""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from ..._common import DAY, HOUR, D, ResearchError, exact
from ...causal import atr_series, round_grid
from ...records import Kline, LookaheadError
from .contracts import (
    CANONICAL_TICK_SIZES,
    EXEC_FRAME_MS,
    EXIT_A_MAX_HOLD_BARS_5M,
    EXIT_A_TAKE_PROFIT_R,
    EXIT_B_MAX_HOLD_BARS_5M,
    HOLDOUT_CUTOFF_MS,
    MTM_CONSERVATION_TOL,
    PRIMARY_EXIT_ID,
    RISK_ATR_MULT,
    RISK_FLOOR_PCT,
    SCENARIO_BY_ID,
    SECONDARY_EXIT_ID,
    ExecutionScenarioSpec,
)

if TYPE_CHECKING:
    from ...v2.contracts import ExitSpec

UNIT_RISK = D(1)
SYNTHETIC_EVENT_ID_PREFIX: str = "SYNTH:"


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
    remaining_qty: float = 0.0


@dataclass(frozen=True, slots=True)
class FillEvent:
    """Quantity changes in position units (positive entry, negative reduction)."""

    timestamp: int
    qty_delta: float
    raw_px: float
    fill_px: float
    fee: float
    reason: str
    before_settlement: bool = True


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
    fills: tuple[FillEvent, ...] = ()
    strategy_id: str = ""
    disposition: str = "EXECUTED"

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
    daily_marks: dict[int, float] = field(init=False, repr=False)

    def __post_init__(self):
        # Index once at ingestion. A close at midnight belongs to the preceding day.
        self.daily_marks = {}
        latest = {}
        for times, prices in (
            (self.close_ms, self.close_px),
            (self.mark_close_ms, self.mark_close_px),
        ):
            if not len(times):
                continue
            days = (times - 1) // DAY * DAY
            ends = np.flatnonzero(np.r_[days[1:] != days[:-1], True])
            for i in ends:
                day = int(days[i])
                if times[i] >= latest.get(day, -1) and math.isfinite(prices[i]):
                    self.daily_marks[day] = float(prices[i])
                    latest[day] = times[i]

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
        holdout_cutoff_ms = min(holdout_cutoff_ms, HOLDOUT_CUTOFF_MS)
        if klines_5m.empty:
            raise ResearchError(f"Empty 5m klines frame for {symbol}")
        k = klines_5m.sort_values("open_ms", kind="mergesort").reset_index(drop=True)
        o_ms = k["open_ms"].to_numpy(dtype="int64", copy=False)
        c_ms = k["close_ms"].to_numpy(dtype="int64", copy=False)
        if (o_ms >= c_ms).any():
            raise LookaheadError(f"{symbol} 5m klines contain open_ms >= close_ms")
        if (c_ms >= holdout_cutoff_ms).any():
            raise ResearchError(
                f"{symbol} 5m klines cross sealed holdout boundary ({holdout_cutoff_ms})"
            )
        if "available_ms" in k.columns:
            avail = k["available_ms"].to_numpy(dtype="int64", copy=False)
            if (avail < c_ms).any():
                raise LookaheadError(f"{symbol} 5m klines contain available_ms < close_ms")
            if (avail >= holdout_cutoff_ms).any():
                raise ResearchError(
                    f"{symbol} 5m klines available_ms reaches or exceeds holdout boundary ({holdout_cutoff_ms})"
                )

        if mark_klines_5m is not None and not mark_klines_5m.empty:
            m = mark_klines_5m.sort_values("close_ms", kind="mergesort").reset_index(drop=True)
            mc_ms = m["close_ms"].to_numpy(dtype="int64", copy=False)
            if "available_ms" in m and (
                (m.available_ms >= holdout_cutoff_ms).any()
                or not m.available_ms.eq(m.close_ms).all()
            ):
                raise ResearchError("Mark availability invalid or reaches holdout")
            if (mc_ms >= holdout_cutoff_ms).any():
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
            if "available_ms" in f and (
                (f.available_ms >= holdout_cutoff_ms).any() or not f.available_ms.eq(f[t_col]).all()
            ):
                raise ResearchError("Funding availability invalid or reaches holdout")
            if (f_ms >= holdout_cutoff_ms).any():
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
            close_px=pd.to_numeric(k["close"], errors="coerce").to_numpy(
                dtype="float64", copy=True
            ),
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
            raise ResearchError(
                f"No closed 5m bar available for {self.symbol} at or before {ts_ms}"
            )
        return float(self.close_px[idx])


@dataclass(slots=True)
class SyntheticMarketSeries(IndexedMarketSeries):
    """Indexed market series constructed from synthetic numeric inputs."""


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
    """Build a pre-cutoff market series from in-memory numeric inputs."""
    holdout_cutoff_ms = min(holdout_cutoff_ms, HOLDOUT_CUTOFF_MS)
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
    if (c_ms >= holdout_cutoff_ms).any():
        raise ResearchError(
            f"{symbol} synthetic 5m bars cross sealed holdout boundary ({holdout_cutoff_ms})"
        )

    if mark_close_ms is not None and mark_close_px is not None:
        mc_ms = np.asarray(mark_close_ms, dtype="int64").copy()
        mc_px = np.asarray(mark_close_px, dtype="float64").copy()
        if len(mc_ms) != len(mc_px):
            raise ResearchError("Synthetic mark_close_ms and mark_close_px lengths differ")
        if len(mc_ms) > 0:
            m_ord = np.argsort(mc_ms, kind="mergesort")
            mc_ms, mc_px = mc_ms[m_ord], mc_px[m_ord]
            if (mc_ms >= holdout_cutoff_ms).any():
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
            if (f_ms >= holdout_cutoff_ms).any():
                raise ResearchError(f"{symbol} synthetic funding crosses sealed holdout boundary")
    else:
        f_ms = np.empty(0, dtype="int64")
        f_rt = np.empty(0, dtype="float64")

    return SyntheticMarketSeries(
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
    )


def _compute_funding_events(
    series: IndexedMarketSeries | SyntheticMarketSeries,
    *,
    entry_open_ms: int,
    exit_time_ms: int,
    direction: int,
    fills: Sequence[FillEvent],
    funding_mode: str,
) -> tuple[tuple[FundingCashflowEvent, ...], float, int, int]:
    """Merge settlements with fills. Gaps at the next open and time exits follow settlement."""
    if len(series.funding_time_ms) == 0 or exit_time_ms <= entry_open_ms:
        return (), 0.0, 0, 0
    lo = int(np.searchsorted(series.funding_time_ms, entry_open_ms, side="right"))
    hi = int(np.searchsorted(series.funding_time_ms, exit_time_ms, side="right"))
    if hi <= lo:
        return (), 0.0, 0, 0

    events: list[FundingCashflowEvent] = []
    mark_cnt = 0
    proxy_cnt = 0
    next_exit = 1
    remaining = fills[0].qty_delta
    for idx in range(lo, hi):
        ft_ms = int(series.funding_time_ms[idx])
        while next_exit < len(fills):
            event = fills[next_exit]
            if event.timestamp > ft_ms or (
                event.timestamp == ft_ms and not event.before_settlement
            ):
                break
            remaining += event.qty_delta
            next_exit += 1
        if next_exit == len(fills):
            break
        rate = float(series.funding_rate[idx])
        if not math.isfinite(rate):
            raise ResearchError("Missing settlement rate")
        mark_px, src = series.lookup_mark_price(ft_ms)
        if src == "DATA03_R2_MARK_KLINES":
            mark_cnt += 1
        else:
            proxy_cnt += 1
        raw_cf_r = -float(direction) * rate * mark_px * remaining
        if funding_mode == "SIGNED_1X":
            applied = raw_cf_r
        elif funding_mode == "ADVERSE_ONLY_1X":
            applied = min(0.0, raw_cf_r)
        elif funding_mode == "ADVERSE_ONLY_1_5X":
            applied = 1.5 * min(0.0, raw_cf_r)
        else:
            raise ResearchError(f"Unsupported funding_mode: {funding_mode!r}")
        events.append(
            FundingCashflowEvent(
                funding_time_ms=ft_ms,
                rate=rate,
                mark_price=mark_px,
                mark_source=src,
                raw_cashflow_r=raw_cf_r,
                applied_cashflow_r=applied,
                remaining_qty=remaining,
            )
        )
    return tuple(events), math.fsum(e.applied_cashflow_r for e in events), mark_cnt, proxy_cnt


def account_fills(
    *,
    series,
    scenario,
    event_id,
    strategy_id,
    direction,
    decision_ms,
    actionable_ms,
    exit_id,
    stop,
    target,
    stop_dist_pct,
    distance,
    fills,
    ambiguous,
    bars_held,
):
    """Rebase modeled or native simulator fills on the same R and settlement rules."""
    opened, terminal = fills[0], fills[-1]
    funding, funding_r, marks, proxies = _compute_funding_events(
        series,
        entry_open_ms=opened.timestamp,
        exit_time_ms=terminal.timestamp,
        direction=direction,
        fills=fills,
        funding_mode=scenario.funding_mode,
    )
    gross = math.fsum(-f.qty_delta * direction * (f.fill_px - opened.fill_px) for f in fills[1:])
    fees = math.fsum(f.fee for f in fills[1:])
    return ReplayedTradeOutcome(
        event_id=event_id,
        strategy_id=strategy_id,
        symbol=series.symbol,
        side="LONG" if direction == 1 else "SHORT",
        direction=direction,
        decision_ms=decision_ms,
        actionable_ms=actionable_ms,
        entry_open_ms=opened.timestamp,
        exit_time_ms=terminal.timestamp,
        exit_contract_id=exit_id,
        scenario_id=scenario.scenario_id,
        entry_open_price=opened.raw_px,
        entry_fill_price=opened.fill_px,
        hard_stop_price=stop,
        take_profit_price=target,
        stop_dist_pct=stop_dist_pct,
        risk_1r_price_dist=distance,
        exit_raw_price=terminal.raw_px,
        exit_fill_price=terminal.fill_px,
        exit_reason=terminal.reason,
        ambiguous_intrabar_tie=ambiguous,
        bars_held_5m=bars_held,
        gross_r=gross,
        entry_fee_r=opened.fee,
        exit_fee_r=fees,
        funding_r=funding_r,
        net_r=math.fsum((gross, -opened.fee, -fees, funding_r)),
        funding_events=funding,
        mark_kline_funding_count=marks,
        proxy_5m_funding_count=proxies,
        fills=tuple(fills),
    )


@exact
def replay_candidate_event(
    event_row: Mapping[str, Any],
    series: IndexedMarketSeries | SyntheticMarketSeries,
    *,
    scenario: ExecutionScenarioSpec | str = "S1_BASE",
    exit_contract_id: str = PRIMARY_EXIT_ID,
    exit_spec: ExitSpec | None = None,
    risk_weight: Decimal = UNIT_RISK,
    hourly: Sequence[Kline] = (),
    holdout_cutoff_ms: int = HOLDOUT_CUTOFF_MS,
) -> ReplayedTradeOutcome:
    """Replay one candidate using in-memory execution bars, marks, and funding."""
    holdout_cutoff_ms = min(holdout_cutoff_ms, HOLDOUT_CUTOFF_MS)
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
    decision_ms = int(event_row["decision_ms"])
    actionable_ms = int(event_row["actionable_ms"])
    base_entry_ms = int(event_row["next_eligible_5m_open_ms"])
    if actionable_ms < decision_ms:
        raise LookaheadError(f"Event {event_row['event_id']} has actionable_ms < decision_ms")
    if base_entry_ms < actionable_ms:
        raise LookaheadError(
            f"Event {event_row['event_id']} has next_eligible_5m_open_ms < actionable_ms"
        )
    entry_open_ms = base_entry_ms + sc.entry_delay_bars_5m * EXEC_FRAME_MS

    max_bars = (
        EXIT_A_MAX_HOLD_BARS_5M
        if exit_contract_id == PRIMARY_EXIT_ID
        else EXIT_B_MAX_HOLD_BARS_5M
        if exit_contract_id == SECONDARY_EXIT_ID
        else -1
    )
    if exit_spec is not None:
        exit_contract_id = exit_spec.exit_id
        max_bars = exit_spec.max_hold_ms // EXEC_FRAME_MS
    if max_bars <= 0:
        raise ResearchError(f"Unsupported exit_contract_id: {exit_contract_id!r}")

    horizon_end_ms = entry_open_ms + max_bars * EXEC_FRAME_MS
    if horizon_end_ms >= holdout_cutoff_ms:
        raise ResearchError(
            f"Event {event_row['event_id']} horizon_end_ms ({horizon_end_ms}) reaches or exceeds holdout ({holdout_cutoff_ms})"
        )

    start_idx = int(np.searchsorted(series.open_ms, entry_open_ms, side="left"))
    if start_idx >= len(series.open_ms) or int(series.open_ms[start_idx]) != entry_open_ms:
        raise ResearchError(
            f"Missing exact 5m entry bar at {entry_open_ms} for {symbol} ({event_row['event_id']})"
        )

    horizon_idx = int(np.searchsorted(series.open_ms, horizon_end_ms, side="left"))
    end_idx = min(start_idx + max_bars, horizon_idx)
    if (series.close_ms[start_idx:end_idx] >= holdout_cutoff_ms).any():
        raise ResearchError(f"{symbol} replay bars reach or exceed holdout")
    if (series.close_ms[start_idx:end_idx] > horizon_end_ms).any():
        raise LookaheadError(f"{symbol} replay bars close after the candidate horizon")

    atr = D(str(event_row["atr_pct_14"]))
    if not atr.is_finite() or atr < 0 or (not exit_spec and not atr) or risk_weight <= 0:
        raise ResearchError("Invalid ATR or risk weight")
    entry = D(str(series.open_px[start_idx]))
    # Historical observed opens may use a finer grid than current order levels.
    if exit_spec is not None and (not entry.is_finite() or entry <= 0):
        raise ResearchError("Invalid entry price")
    pct = max(RISK_ATR_MULT * atr, RISK_FLOOR_PCT)
    raw_stop = entry * (1 - direction * pct)
    legacy_staged = exit_spec is None and exit_contract_id == SECONDARY_EXIT_ID
    if exit_spec:
        stop = round_grid(raw_stop, tick, up=direction < 0)
        distance = abs(entry - stop)
        targets = [
            (
                t.label,
                round_grid(entry + direction * distance * t.r_multiple, tick, up=direction > 0),
                t.fraction,
            )
            for t in exit_spec.targets
        ]
    else:
        # Retain archived rounding and raw-distance target anchors for legacy callers.
        stop = D(str(round_tick_adverse_stop(float(raw_stop), tick, direction)))
        distance = abs(entry - stop)
        multiple = D("1.5") if legacy_staged else EXIT_A_TAKE_PROFIT_R
        price = round_tick_conservative_tp(
            float(entry * (1 + direction * multiple * pct)), tick, direction
        )
        targets = [
            (
                "TP1" if legacy_staged else "TAKE_PROFIT_2R",
                D(str(price)),
                D("0.5") if legacy_staged else D(1),
            )
        ]
    if stop <= 0 or distance <= 0 or any(price <= 0 for _, price, _ in targets):
        raise ResearchError("Invalid stop or target geometry")
    quantity = risk_weight / distance
    slip = D(str(sc.slip_side_bps)) / 10000
    fee = D(str(sc.fee_side_bps)) / 10000
    entry_fill = entry * (1 + direction * slip)
    fills = [
        FillEvent(
            entry_open_ms,
            float(quantity),
            float(entry),
            float(entry_fill),
            float(entry_fill * quantity * fee),
            "ENTRY",
        )
    ]
    remaining = quantity

    def close(when, raw, qty, reason, *, before=True):
        nonlocal remaining
        price = raw * (1 - direction * slip)
        fills.append(
            FillEvent(
                when,
                -float(qty),
                float(raw),
                float(price),
                float(price * qty * fee),
                reason,
                before,
            )
        )
        remaining -= qty

    active, reason = stop, "HARD_STOP"
    best = direction * entry
    taken = set()
    ambiguous = False
    for idx in range(start_idx, end_idx):
        offset = idx - start_idx
        now = int(series.close_ms[idx])
        opened = int(series.open_ms[idx])
        if opened != entry_open_ms + offset * EXEC_FRAME_MS or now != opened + EXEC_FRAME_MS:
            raise ResearchError("Missing or irregular execution bar")
        op = D(str(series.open_px[idx]))
        high, low = D(str(series.high_px[idx])), D(str(series.low_px[idx]))
        favorable, adverse = (high, low) if direction > 0 else (low, high)
        prefix = "EXIT_B_" if legacy_staged else ""
        if direction * (op - active) <= 0:
            close(opened, op, remaining, prefix + reason + "_GAP", before=False)
            break
        pending = targets[len(taken) :]
        if direction * (adverse - active) <= 0:
            ambiguous = bool(pending and direction * (favorable - pending[0][1]) >= 0)
            if ambiguous and not exit_spec:
                reason = "STOP_TIE_AMBIGUOUS" if legacy_staged else "HARD_STOP_TIE_AMBIGUOUS"
            close(now, active, remaining, prefix + reason)
            break
        for label, price, fraction in pending:
            if direction * (favorable - price) < 0:
                break
            last = (
                label == targets[-1][0]
                and not legacy_staged
                and (not exit_spec or not exit_spec.residual_fraction)
            )
            close(now, price, remaining if last else quantity * fraction, label)
            taken.add(label)
        if not remaining:
            break
        # All changes below become visible on the next bar only.
        best = max(best, direction * favorable)
        if legacy_staged and taken:
            active, reason = direction * max(direction * entry, best - distance), "TRAIL_STOP"
        if exit_spec:
            if exit_spec.breakeven_after in taken and direction * (entry_fill - active) > 0:
                active, reason = entry_fill, "BREAKEVEN_STOP"
            rule = exit_spec.trail
            if rule and rule.activate_after in taken and now % HOUR == 0:
                end = bisect_right(hourly, now, key=lambda row: row.available_ms)
                history = hourly[max(0, end - rule.lookback) : end]
                if len(history) != rule.lookback or any(
                    row.close_ms != now - i * HOUR or row.symbol != symbol or row.frame != "1h"
                    for i, row in enumerate(reversed(history))
                ):
                    raise ResearchError("Missing hourly trail warmup")
                level = direction * (best - rule.multiplier * atr_series(history, rule.period)[-1])
                trail = round_grid(level, tick, up=direction < 0)
                if direction * (trail - active) > 0:
                    active, reason = trail, "TRAILING_STOP"
        if now == horizon_end_ms:
            label = (
                "TIME_EXIT"
                if exit_spec
                else ("EXIT_B_TIME_48H" if legacy_staged else "TIME_EXIT_24H")
            )
            close(now, D(str(series.close_px[idx])), remaining, label, before=False)
            break
    else:
        raise ResearchError("Missing final execution bar before time exit")

    return account_fills(
        series=series,
        scenario=sc,
        event_id=str(event_row["event_id"]),
        strategy_id=event_row.get("strategy_id", ""),
        direction=direction,
        decision_ms=decision_ms,
        actionable_ms=actionable_ms,
        exit_id=exit_contract_id,
        stop=float(stop),
        target=float(targets[0][1]),
        stop_dist_pct=float(pct),
        distance=float(distance),
        fills=fills,
        ambiguous=ambiguous,
        bars_held=offset + 1,
    )


def replay_synthetic_candidate(
    event_row: Mapping[str, Any],
    series: SyntheticMarketSeries,
    *,
    scenario: ExecutionScenarioSpec | str = "S1_BASE",
    exit_contract_id: str = PRIMARY_EXIT_ID,
    holdout_cutoff_ms: int = HOLDOUT_CUTOFF_MS,
) -> ReplayedTradeOutcome:
    """Replay a synthetic event using the same math as indexed market series."""
    if not isinstance(series, SyntheticMarketSeries) or not str(event_row["event_id"]).startswith(
        SYNTHETIC_EVENT_ID_PREFIX
    ):
        raise ResearchError("Expected a synthetic market series and event")
    return replay_candidate_event(
        event_row,
        series,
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
    active_exposure: tuple[bool, ...] = ()


def build_daily_mtm_panel(
    trades: Sequence[ReplayedTradeOutcome],
    series_by_symbol: Mapping[str, IndexedMarketSeries | SyntheticMarketSeries],
    *,
    start_ms: int,
    end_ms: int,
    conservation_tol: float = MTM_CONSERVATION_TOL,
    holdout_cutoff_ms: int = HOLDOUT_CUTOFF_MS,
) -> DailyMtmPanel:
    """Build a pre-holdout UTC daily MTM panel and check trade P&L conservation."""
    if holdout_cutoff_ms > HOLDOUT_CUTOFF_MS or end_ms > holdout_cutoff_ms:
        raise ResearchError("Daily MTM window exceeds holdout")
    if end_ms <= start_ms or start_ms % DAY or end_ms % DAY:
        raise ResearchError("Daily MTM requires positive whole UTC days")
    n_days = (end_ms - start_ms) // DAY
    day_starts = tuple(range(start_ms, end_ms, DAY))
    active = np.zeros(n_days + 1, dtype=np.int64)
    overnight = np.zeros_like(active)
    cash = np.zeros(n_days, dtype=np.longdouble)
    # Per-symbol deltas for signed open quantity and its entry cost basis.
    changes = {}
    for tr in trades:
        if (
            not start_ms <= tr.entry_open_ms < tr.exit_time_ms < end_ms
            or any(
                not tr.entry_open_ms < f.funding_time_ms <= tr.exit_time_ms
                for f in tr.funding_events
            )
            or any(not tr.entry_open_ms <= f.timestamp <= tr.exit_time_ms for f in tr.fills)
        ):
            raise ResearchError("Trade or settlement outside calendar or reaches holdout")
        first = (tr.entry_open_ms - start_ms) // DAY
        last = (tr.exit_time_ms - start_ms - 1) // DAY
        active[first] += 1
        active[last + 1] -= 1
        cash[last] += tr.net_r
        if first == last:
            continue
        overnight[first] += 1
        overnight[last] -= 1
        if tr.symbol not in changes:
            changes[tr.symbol] = np.zeros((3, n_days), dtype=np.longdouble)
        qty, basis, count = changes[tr.symbol]
        count[first] += 1
        count[last] -= 1
        remaining = np.longdouble(tr.fills[0].qty_delta if tr.fills else 1 / tr.risk_1r_price_dist)
        entry = np.longdouble(tr.entry_fill_price)
        qty[first] += tr.direction * remaining
        basis[first] += tr.direction * remaining * entry

        # Move previously booked components out of terminal net R into their own days.
        cash[first] -= tr.entry_fee_r
        cash[last] += tr.entry_fee_r
        for fill in tr.fills[1:-1]:
            day = (fill.timestamp - start_ms - 1) // DAY
            if day < last:
                delta = tr.direction * np.longdouble(fill.qty_delta)
                qty[day] += delta
                basis[day] += delta * entry
                remaining += fill.qty_delta
                realized = -delta * (fill.fill_px - entry) - fill.fee
                cash[day] += realized
                cash[last] -= realized
        for flow in tr.funding_events:
            day = (flow.funding_time_ms - start_ms - 1) // DAY
            if day < last:
                cash[day] += flow.applied_cashflow_r
                cash[last] -= flow.applied_cashflow_r
        qty[last] -= tr.direction * remaining
        basis[last] -= tr.direction * remaining * entry

    unrealized = np.zeros_like(cash)
    for symbol, deltas in changes.items():
        marks = series_by_symbol[symbol].daily_marks
        qty, basis, count = deltas.cumsum(axis=1)
        for day in np.flatnonzero(count):
            mark = marks.get(day_starts[day])
            if mark is None:
                raise ResearchError(f"Missing daily mark for {symbol} on {day_starts[day]}")
            unrealized[day] += qty[day] * mark - basis[day]
    exposure = active.cumsum()[:-1] > 0
    active_days = int(exposure.sum())
    open_at_close_days = int((overnight.cumsum() > 0).sum())
    daily_r = (cash + np.diff(unrealized, prepend=np.longdouble(0))).astype(float)
    cum_eq = daily_r.cumsum(dtype=np.longdouble).astype(float)
    sum_daily = math.fsum(daily_r)
    sum_trades = math.fsum(tr.net_r for tr in trades)
    abs_diff = abs(sum_daily - sum_trades)
    if not abs_diff < MTM_CONSERVATION_TOL:
        raise ResearchError(f"Daily MTM conservation failed: {abs_diff}")
    nonzero_days = int(np.count_nonzero(daily_r))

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
        active_exposure=tuple(map(bool, exposure)),
    )


def build_synthetic_daily_mtm_panel(
    trades: Sequence[ReplayedTradeOutcome],
    series_by_symbol: Mapping[str, SyntheticMarketSeries],
    *,
    start_ms: int,
    end_ms: int,
    conservation_tol: float = MTM_CONSERVATION_TOL,
) -> DailyMtmPanel:
    """Build a daily panel from synthetic series and outcomes."""
    if any(not isinstance(series, SyntheticMarketSeries) for series in series_by_symbol.values()):
        raise ResearchError("Expected synthetic market series")
    if any(not trade.event_id.startswith(SYNTHETIC_EVENT_ID_PREFIX) for trade in trades):
        raise ResearchError("Expected synthetic trade outcomes")
    return build_daily_mtm_panel(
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
    "replay_candidate_event",
    "replay_synthetic_candidate",
    "round_tick_adverse_stop",
    "round_tick_conservative_tp",
]
