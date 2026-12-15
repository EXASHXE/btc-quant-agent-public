"""Streaming strictly-causal 4H-clock feature extractor for R22 S2 mechanism screens.

Design properties:
  - Streams 5m perp, spot, premium_klines, and released funding events chronologically
    with bounded O(1) memory per asset (< 100 MiB RSS across 53 DEV months).
  - Exact parity with all 17 verified causal H5-A G-T/G-V features on 4H decision clocks
    (reusing ``s2_h5_features`` indicator math and gap-reset semantics).
  - Strictly enforces ``available_ms <= decision_ms < DEV_CUTOFF_MS`` on every bar and
    funding settlement (never snaps late-ms Binance funding settlements backward!).
  - Explicitly leaves unsupported microstructure fields (order-book depth, liquidation
    sweep confirmation, crowding imbalance) as ``None`` / ``missing_flags=True``.
  - Persists feature caches separately from outcome caches as compact gzip JSONL/JSON.
"""

from __future__ import annotations

import gzip
import json
import math
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from .._common import HOUR, ZERO, ResearchError
from ..records import LookaheadError
from . import market
from .s2_h5_contracts import (
    DEV_CUTOFF_MS,
    H5_FEATURE_NAMES,
    CleanOhlcBar,
    H5FeatureConfig,
    ObservedBar,
    validate_bar_numeric_payload,
)
from .s2_h5_features import (
    _D_TEN_THOUSAND,
    _D_TWO,
    _aggregate_bucket,
    _basis_bps,
    _finite_float_or_none,
    _kaufman_er,
    _median_decimal,
    _percentile_rank_last,
    _realized_vol_float,
    _ResampledBar,
    _Slot5m,
    _true_range,
)
from .s2_mech_contracts import (
    DATA03_INVENTORY_SHA256,
    DATA03_MANIFEST_PATH,
    DEV_START_MS,
    EVAL_START_MS,
    M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS,
    MECH_ALL_FEATURE_NAMES,
    MECH_CONTRACT_VERSION,
    MS_1H,
    MS_4H,
    MS_5M,
    MS_15M,
    MS_DAY,
    SUPPORTED_ASSETS,
    MechClockRow,
    enforce_dev_clock,
    utc_year,
)

_ZSCORE_WINDOW_4H = 180  # 30 days of 4H bars
_ZSCORE_MIN_OBS_4H = 60  # 10 days minimum warm-up observations
_FUNDING_WINDOW_30D_MS = 30 * MS_DAY
_FUNDING_WINDOW_24H_MS = MS_DAY
_FUNDING_ZSCORE_MIN_OBS = 30


@dataclass(frozen=True, slots=True)
class FundingObservation:
    """Strictly causal funding settlement observation."""

    funding_time_ms: int
    available_ms: int
    funding_rate: float
    interval_hours: int

    def __post_init__(self) -> None:
        if type(self.funding_time_ms) is not int or type(self.available_ms) is not int:
            raise ResearchError("Funding timestamps must be integer ms")
        if self.available_ms < self.funding_time_ms:
            raise LookaheadError("Funding available_ms precedes funding_time_ms")
        if self.funding_time_ms >= DEV_CUTOFF_MS or self.available_ms >= DEV_CUTOFF_MS:
            raise LookaheadError("Funding observation reaches or exceeds Holdout cutoff")
        if not math.isfinite(self.funding_rate):
            raise ResearchError("Non-finite funding_rate")
        if self.interval_hours not in (1, 2, 4, 8):
            raise ResearchError(f"Unsupported funding interval_hours: {self.interval_hours}")


@dataclass(frozen=True, slots=True)
class PremiumBar5m:
    """Strictly causal 5m premium index observation."""

    open_ms: int
    close_ms: int
    available_ms: int
    close: float


@dataclass(frozen=True, slots=True)
class StreamSlot5m:
    """Aligned 5m causal market slot for streaming feature extraction."""

    perp: ObservedBar
    spot: ObservedBar | None = None
    premium_close: float | None = None
    premium_available_ms: int | None = None


def _rolling_zscore(history: Sequence[float | None], current: float | None, min_obs: int) -> float | None:
    if current is None or not math.isfinite(current):
        return None
    vals = [x for x in history if x is not None and math.isfinite(x)]
    if len(vals) < min_obs:
        return None
    mean = sum(vals) / len(vals)
    var = sum((x - mean) ** 2 for x in vals) / (len(vals) - 1)
    if var <= 0.0:
        return None
    return (current - mean) / math.sqrt(var)


def _bb_width_last(closes_f: Sequence[float], period: int) -> float:
    win = list(closes_f)[-period:]
    mean = sum(win) / period
    if mean <= 0.0:
        return 0.0
    var = sum((x - mean) ** 2 for x in win) / period
    return 4.0 * math.sqrt(max(var, 0.0)) / mean


@dataclass(slots=True)
class _PriorCompSnapshot:
    close_ms: int
    available_ms: int
    atr_4h_pct_rank: float | None
    rv_ratio_1h: float | None
    bb_width_rank_1h: float | None
    coil_ema_dist_1h_atr: float | None
    comp_streak_1h: float | None
    box_width_15m_atr_1h: float | None
    comp_active: float | None
    comp_score: float | None


class StreamingMechFeatureEngine:
    """Single-pass streaming causal feature engine matching H5-A and adding M1/M2/M3 features.

    Processes 5m slots strictly chronologically and emits a ``MechClockRow`` at each completed
    regular 4H UTC bar close ``>= eval_start_ms``.
    """

    def __init__(
        self,
        asset: str,
        *,
        eval_start_ms: int = EVAL_START_MS,
        h5_config: H5FeatureConfig | None = None,
        funding_events: Sequence[FundingObservation] = (),
    ) -> None:
        if asset not in SUPPORTED_ASSETS:
            raise ResearchError(f"Unsupported asset: {asset!r}")
        self.asset = asset
        self.eval_start_ms = eval_start_ms
        self.cfg = h5_config or H5FeatureConfig()

        # Validate & sort strictly pre-cutoff funding events by available_ms
        self._funding: tuple[FundingObservation, ...] = tuple(
            sorted(funding_events, key=lambda f: (f.available_ms, f.funding_time_ms))
        )
        self._fund_idx = 0
        self._released_funding: deque[FundingObservation] = deque()

        # Resampler state (exact parity with s2_h5_features._CausalMultiClockResampler)
        self._last_5m_close_ms: int | None = None
        self.gap_resets: int = 0
        self._buckets: dict[int, list[_Slot5m]] = {MS_15M: [], MS_1H: [], MS_4H: []}
        self._prem_4h_bucket: list[tuple[int, float]] = []  # (avail_ms, prem_close)
        self._basis_4h_bucket: list[tuple[int, float]] = []  # (avail_ms, basis_bps)

        # Completed bar histories & incremental Wilder/EMA accumulators (reset on perp gap!)
        self._reset_perp_state(count_reset=False)

        # Rolling M3 / M1 / price-only histories across 4H bars (persist across perp gaps?
        # No: perp-derived rolling stats reset on perp gap; basis/premium histories store
        # valid completed 4H values within bounded 180-bar window).
        self._basis_twap_hist: deque[float | None] = deque(maxlen=_ZSCORE_WINDOW_4H)
        self._prem_twap_hist: deque[float | None] = deque(maxlen=_ZSCORE_WINDOW_4H)
        self._perp_ret24_hist: deque[float | None] = deque(maxlen=_ZSCORE_WINDOW_4H)
        self._perp_stretch_hist: deque[float | None] = deque(maxlen=_ZSCORE_WINDOW_4H)
        self._atr_pct_hist: deque[float] = deque(maxlen=_ZSCORE_WINDOW_4H)

    def _reset_perp_state(self, *, count_reset: bool = True) -> None:
        if count_reset:
            self.gap_resets += 1
        for f in (MS_15M, MS_1H, MS_4H):
            self._buckets[f].clear()
        self._prem_4h_bucket.clear()
        self._basis_4h_bucket.clear()

        # 15m state
        self._m15_bars: deque[_ResampledBar] = deque(maxlen=64)
        self._m15_count: int = 0
        self._m15_prev_perp: CleanOhlcBar | None = None
        self._m15_tr_seed: list[Decimal] = []
        self._m15_atr: Decimal | None = None
        self._m15_avail_max: int = 0

        # 1h state
        self._h1_bars: deque[_ResampledBar] = deque(maxlen=128)
        self._h1_closes: deque[Decimal] = deque(maxlen=128)
        self._h1_closes_f: deque[float] = deque(maxlen=128)
        self._h1_count: int = 0
        self._h1_prev_perp: CleanOhlcBar | None = None
        self._h1_tr_seed: list[Decimal] = []
        self._h1_atr: Decimal | None = None
        self._h1_ema_seed: list[Decimal] = []
        self._h1_ema_hist: deque[Decimal] = deque(maxlen=16)
        self._h1_bb_hist: deque[float] = deque(maxlen=self.cfg.bb_rank_1h_window + 8)
        self._h1_comp_streak: int | None = None
        self._h1_avail_max: int = 0

        # 4h state
        self._h4_bars: deque[_ResampledBar] = deque(maxlen=64)
        self._h4_closes: deque[Decimal] = deque(maxlen=64)
        self._h4_count: int = 0
        self._h4_prev_perp: CleanOhlcBar | None = None
        self._h4_tr_seed: list[Decimal] = []
        self._h4_atr: Decimal | None = None
        self._h4_prev_atr: Decimal | None = None
        self._h4_ema_seed: list[Decimal] = []
        self._h4_ema_hist: deque[Decimal] = deque(maxlen=16)
        self._h4_prev_ema: Decimal | None = None
        self._h4_avail_max: int = 0
        self._prior_comp: _PriorCompSnapshot | None = None

    def _on_complete_15m(self, bar: _ResampledBar) -> None:
        self._m15_bars.append(bar)
        self._m15_count += 1
        self._m15_avail_max = max(self._m15_avail_max, bar.perp.available_ms)
        if self._m15_prev_perp is not None:
            tr = _true_range(self._m15_prev_perp, bar.perp)
            p = self.cfg.atr_15m_period
            if self._m15_atr is None:
                self._m15_tr_seed.append(tr)
                if len(self._m15_tr_seed) == p:
                    self._m15_atr = sum(self._m15_tr_seed, ZERO) / Decimal(p)
            else:
                self._m15_atr = (Decimal(p - 1) * self._m15_atr + tr) / Decimal(p)
        self._m15_prev_perp = bar.perp

    def _on_complete_1h(self, bar: _ResampledBar) -> None:
        cfg = self.cfg
        self._h1_bars.append(bar)
        self._h1_closes.append(bar.perp.close)
        self._h1_closes_f.append(float(bar.perp.close))
        self._h1_count += 1
        self._h1_avail_max = max(self._h1_avail_max, bar.perp.available_ms)

        # Wilder ATR(14) incremental
        if self._h1_prev_perp is not None:
            tr = _true_range(self._h1_prev_perp, bar.perp)
            p = cfg.atr_1h_period
            if self._h1_atr is None:
                self._h1_tr_seed.append(tr)
                if len(self._h1_tr_seed) == p:
                    self._h1_atr = sum(self._h1_tr_seed, ZERO) / Decimal(p)
            else:
                self._h1_atr = (Decimal(p - 1) * self._h1_atr + tr) / Decimal(p)
        self._h1_prev_perp = bar.perp

        # EMA(20) incremental
        ep = cfg.ema_1h_period
        if not self._h1_ema_hist:
            self._h1_ema_seed.append(bar.perp.close)
            if len(self._h1_ema_seed) == ep:
                self._h1_ema_hist.append(sum(self._h1_ema_seed, ZERO) / Decimal(ep))
        else:
            alpha = _D_TWO / Decimal(ep + 1)
            prev_e = self._h1_ema_hist[-1]
            self._h1_ema_hist.append(prev_e + alpha * (bar.perp.close - prev_e))

        # Bollinger Band width
        if self._h1_count >= cfg.bb_1h_period:
            self._h1_bb_hist.append(_bb_width_last(self._h1_closes_f, cfg.bb_1h_period))

        # G-V compression streak (exact parity with s2_h5_features lines 503-535)
        min_1h_comp = max(
            cfg.ema_1h_period,
            cfg.atr_1h_period + 1,
            cfg.rv_long_1h_period + 1,
            cfg.bb_1h_period + cfg.bb_rank_1h_window - 1,
        )
        if (
            self._h1_count >= min_1h_comp
            and self._h1_atr is not None
            and self._h1_ema_hist
            and len(self._h1_bb_hist) >= cfg.bb_rank_1h_window
        ):
            if self._h1_comp_streak is None:
                self._h1_comp_streak = 0
            atr_k = self._h1_atr
            if atr_k <= ZERO:
                self._h1_comp_streak = 0
            else:
                h1_closes_list = list(self._h1_closes)
                rv_s = _realized_vol_float(h1_closes_list, cfg.rv_short_1h_period)
                rv_l = _realized_vol_float(h1_closes_list, cfg.rv_long_1h_period)
                rv_ok = (rv_l > 0.0) and ((rv_s / rv_l) <= cfg.comp_rv_ratio_max)
                bb_r = _percentile_rank_last(list(self._h1_bb_hist), cfg.bb_rank_1h_window)
                ema_k = self._h1_ema_hist[-1]
                near_eq = abs(bar.perp.close - ema_k) <= cfg.coil_ema_max_atr_1h * atr_k
                if (rv_ok or bb_r <= cfg.comp_bb_rank_max) and near_eq:
                    self._h1_comp_streak += 1
                else:
                    self._h1_comp_streak = 0

    def _on_complete_4h(
        self,
        bar: _ResampledBar,
        *,
        basis_4h_vals: Sequence[tuple[int, float]],
        basis_complete: bool,
        prem_4h_vals: Sequence[tuple[int, float]],
        prem_complete: bool,
        last_spot_close: Decimal | None,
        last_spot_avail_ms: int | None,
    ) -> MechClockRow | None:
        cfg = self.cfg
        dec_ms = bar.close_ms
        if dec_ms >= DEV_CUTOFF_MS:
            raise LookaheadError(f"4H bar close_ms ({dec_ms}) reaches Holdout cutoff")

        # Preserve prior bar's ATR & EMA BEFORE updating with the current 4H bar
        prev_atr_4h = self._h4_atr
        prev_ema_4h = self._h4_ema_hist[-1] if self._h4_ema_hist else None
        prev_4h_bars = list(self._h4_bars)  # strictly before current bar

        self._h4_bars.append(bar)
        self._h4_closes.append(bar.perp.close)
        self._h4_count += 1
        self._h4_avail_max = max(self._h4_avail_max, bar.perp.available_ms)

        # Wilder ATR(14) on 4H
        if self._h4_prev_perp is not None:
            tr = _true_range(self._h4_prev_perp, bar.perp)
            p = cfg.atr_4h_period
            if self._h4_atr is None:
                self._h4_tr_seed.append(tr)
                if len(self._h4_tr_seed) == p:
                    self._h4_atr = sum(self._h4_tr_seed, ZERO) / Decimal(p)
            else:
                self._h4_atr = (Decimal(p - 1) * self._h4_atr + tr) / Decimal(p)
        prev_perp_4h = self._h4_prev_perp
        self._h4_prev_perp = bar.perp

        # EMA(20) on 4H
        ep = cfg.ema_4h_period
        if not self._h4_ema_hist:
            self._h4_ema_seed.append(bar.perp.close)
            if len(self._h4_ema_seed) == ep:
                self._h4_ema_hist.append(sum(self._h4_ema_seed, ZERO) / Decimal(ep))
        else:
            alpha = _D_TWO / Decimal(ep + 1)
            prev_e = self._h4_ema_hist[-1]
            self._h4_ema_hist.append(prev_e + alpha * (bar.perp.close - prev_e))

        # Advance strictly released funding events (available_ms <= dec_ms AND funding_time_ms <= dec_ms)
        while self._fund_idx < len(self._funding):
            f_ev = self._funding[self._fund_idx]
            if f_ev.available_ms <= dec_ms and f_ev.funding_time_ms <= dec_ms:
                self._released_funding.append(f_ev)
                self._fund_idx += 1
            else:
                break
        # Prune funding older than 30d + 8h buffer
        cutoff_30d = dec_ms - _FUNDING_WINDOW_30D_MS
        while self._released_funding and self._released_funding[0].funding_time_ms < cutoff_30d:
            self._released_funding.popleft()

        # Prepare feature map and exact per-feature availability
        features: dict[str, float | None] = {name: None for name in MECH_ALL_FEATURE_NAMES}
        max_avail: int | None = None

        def _set(name: str, raw_val: Decimal | float | None, avail_ms: int) -> None:
            nonlocal max_avail
            if raw_val is None:
                return
            clean = _finite_float_or_none(raw_val)
            if clean is None:
                return
            if avail_ms > dec_ms:
                raise LookaheadError(
                    f"Feature {name!r} avail_ms ({avail_ms}) exceeds decision_ms ({dec_ms})"
                )
            if avail_ms >= DEV_CUTOFF_MS:
                raise LookaheadError(f"Feature {name!r} avail_ms ({avail_ms}) >= Holdout cutoff")
            features[name] = clean
            max_avail = avail_ms if max_avail is None else max(max_avail, avail_ms)

        # -------------------------------------------------------------------
        # 1) All 17 canonical H5-A G-T / G-V causal features
        # -------------------------------------------------------------------
        h4_list = list(self._h4_bars)
        h1_list = list(self._h1_bars)
        m15_list = list(self._m15_bars)

        if len(h4_list) >= cfg.er_4h_period + 1:
            er_win = h4_list[-(cfg.er_4h_period + 1) :]
            er_avail = max(b.perp.available_ms for b in er_win)
            _set("g_t_er_4h", _kaufman_er(list(self._h4_closes), cfg.er_4h_period), er_avail)

        atr_4h_pos: Decimal | None = (
            self._h4_atr if (self._h4_atr is not None and self._h4_atr > ZERO) else None
        )
        if atr_4h_pos is not None and prev_perp_4h is not None:
            tr4 = _true_range(prev_perp_4h, bar.perp)
            _set("g_t_shock_tr_ratio_4h", tr4 / atr_4h_pos, self._h4_avail_max)

        ema_stretch_4h_val: float | None = None
        if atr_4h_pos is not None and self._h4_ema_hist:
            stretch4 = (bar.perp.close - self._h4_ema_hist[-1]) / atr_4h_pos
            _set("g_t_ema_stretch_4h_atr", stretch4, self._h4_avail_max)
            ema_stretch_4h_val = _finite_float_or_none(stretch4)
            if len(self._h4_ema_hist) >= 1 + cfg.ema_4h_slope_lookback:
                slope4 = self._h4_ema_hist[-1] - self._h4_ema_hist[-(1 + cfg.ema_4h_slope_lookback)]
                _set("g_t_ema_slope_4h_atr", slope4 / atr_4h_pos, self._h4_avail_max)

        atr_1h_pos: Decimal | None = (
            self._h1_atr if (self._h1_atr is not None and self._h1_atr > ZERO) else None
        )
        if self._h1_ema_hist and atr_1h_pos is not None:
            _set(
                "g_v_coil_ema_dist_1h_atr",
                abs(self._h1_closes[-1] - self._h1_ema_hist[-1]) / atr_1h_pos,
                self._h1_avail_max,
            )
            if len(self._h1_ema_hist) >= 1 + cfg.ema_1h_slope_lookback:
                slope1 = self._h1_ema_hist[-1] - self._h1_ema_hist[-(1 + cfg.ema_1h_slope_lookback)]
                _set("g_t_ema_slope_1h_atr", slope1 / atr_1h_pos, self._h1_avail_max)

        if self._h1_count >= cfg.rv_long_1h_period + 1:
            rv_win = h1_list[-(cfg.rv_long_1h_period + 1) :]
            rv_avail = max(b.perp.available_ms for b in rv_win)
            h1_closes_list = list(self._h1_closes)
            rv_short = _realized_vol_float(h1_closes_list, cfg.rv_short_1h_period)
            rv_long = _realized_vol_float(h1_closes_list, cfg.rv_long_1h_period)
            if rv_long > 0.0:
                _set("g_v_rv_ratio_1h", rv_short / rv_long, rv_avail)

        if self._h1_count >= cfg.bb_1h_period + cfg.bb_rank_1h_window - 1:
            bb_span = cfg.bb_1h_period + cfg.bb_rank_1h_window - 1
            bb_avail = max(b.perp.available_ms for b in h1_list[-bb_span:])
            bb_rank = _percentile_rank_last(list(self._h1_bb_hist), cfg.bb_rank_1h_window)
            _set("g_v_bb_width_rank_1h", bb_rank, bb_avail)

        if self._h1_comp_streak is not None and atr_1h_pos is not None:
            _set("g_v_comp_streak_1h", float(self._h1_comp_streak), self._h1_avail_max)

        atr_15m_pos: Decimal | None = (
            self._m15_atr if (self._m15_atr is not None and self._m15_atr > ZERO) else None
        )
        if atr_15m_pos is not None and m15_list:
            last_15m = m15_list[-1].perp
            _set(
                "g_v_expand_range_15m_atr",
                (last_15m.high - last_15m.low) / atr_15m_pos,
                self._m15_avail_max,
            )
            if len(m15_list) >= cfg.pause_15m_bars:
                pause_slice = [b.perp for b in m15_list[-cfg.pause_15m_bars :]]
                mean_pause_range = sum((b.high - b.low for b in pause_slice), ZERO) / Decimal(
                    len(pause_slice)
                )
                _set("g_t_pause_range_rel_15m", mean_pause_range / atr_15m_pos, self._m15_avail_max)

        if len(m15_list) >= max(cfg.pause_15m_bars, cfg.qvol_15m_median_period):
            qvol_span = max(cfg.pause_15m_bars, cfg.qvol_15m_median_period)
            qvol_avail = max(b.perp.available_ms for b in m15_list[-qvol_span:])
            med_qvol = _median_decimal(
                [b.perp.quote_volume for b in m15_list[-cfg.qvol_15m_median_period :]]
            )
            if med_qvol > ZERO:
                mean_pause_qvol = sum(
                    (b.perp.quote_volume for b in m15_list[-cfg.pause_15m_bars :]), ZERO
                ) / Decimal(cfg.pause_15m_bars)
                _set("g_t_pause_qvol_rel_15m", mean_pause_qvol / med_qvol, qvol_avail)

        if len(m15_list) >= cfg.box_15m_bars and atr_1h_pos is not None:
            box_slice = [b.perp for b in m15_list[-cfg.box_15m_bars :]]
            box_avail = max(self._h1_avail_max, max(b.available_ms for b in box_slice))
            box_width = max(b.high for b in box_slice) - min(b.low for b in box_slice)
            _set("g_v_box_width_15m_atr_1h", box_width / atr_1h_pos, box_avail)

        if len(m15_list) >= cfg.ticket_15m_median_period:
            ticket_slice = [b.perp for b in m15_list[-cfg.ticket_15m_median_period :]]
            if all(b.trade_count > 0 for b in ticket_slice):
                tickets = [b.quote_volume / Decimal(b.trade_count) for b in ticket_slice]
                med_ticket = _median_decimal(tickets)
                if med_ticket > ZERO:
                    ticket_avail = max(b.available_ms for b in ticket_slice)
                    _set("g_v_ticket_rel_15m", tickets[-1] / med_ticket, ticket_avail)

        if m15_list:
            latest_15m = m15_list[-1]
            if latest_15m.spot_complete and latest_15m.spot is not None:
                latest_ps_avail = max(latest_15m.perp.available_ms, latest_15m.spot.available_ms)
                curr_basis_15m = _basis_bps(latest_15m.perp.close, latest_15m.spot.close)
                _set("g_t_basis_15m_bps", curr_basis_15m, latest_ps_avail)
                perp_ret = (latest_15m.perp.close - latest_15m.perp.open) / latest_15m.perp.open
                spot_ret = (latest_15m.spot.close - latest_15m.spot.open) / latest_15m.spot.open
                _set(
                    "g_v_perp_spot_ret_diff_15m_bps",
                    _D_TEN_THOUSAND * (perp_ret - spot_ret),
                    latest_ps_avail,
                )
                if len(m15_list) >= cfg.impulse_15m_bars + cfg.pause_15m_bars:
                    imp_slice = m15_list[
                        -(cfg.impulse_15m_bars + cfg.pause_15m_bars) : -cfg.pause_15m_bars
                    ]
                    if all(b.spot_complete and b.spot is not None for b in imp_slice):
                        imp_mean = sum(
                            (
                                _basis_bps(b.perp.close, b.spot.close)
                                for b in imp_slice
                                if b.spot is not None
                            ),
                            ZERO,
                        ) / Decimal(len(imp_slice))
                        imp_avail = max(
                            max(b.perp.available_ms, b.spot.available_ms)
                            for b in imp_slice
                            if b.spot is not None
                        )
                        _set(
                            "g_t_basis_delta_15m_bps",
                            curr_basis_15m - imp_mean,
                            max(latest_ps_avail, imp_avail),
                        )

        # -------------------------------------------------------------------
        # 2) M1 · Volatility Compression Breakout features
        # -------------------------------------------------------------------
        curr_atr_pct_rank: float | None = None
        if atr_4h_pos is not None:
            _set("m1_atr_4h_abs", atr_4h_pos, self._h4_avail_max)
            atr_pct_f = _finite_float_or_none(atr_4h_pos / bar.perp.close)
            _set("m1_atr_4h_pct", atr_pct_f, self._h4_avail_max)
            if atr_pct_f is not None:
                self._atr_pct_hist.append(atr_pct_f)
                if len(self._atr_pct_hist) >= _ZSCORE_MIN_OBS_4H:
                    atr_list = list(self._atr_pct_hist)
                    curr_atr_pct_rank = _percentile_rank_last(atr_list, len(atr_list))

        # Emit strictly PRIOR 4H bar's compression state (before current breakout bar!)
        prior = self._prior_comp
        if prior is not None and prior.close_ms == bar.open_ms:
            p_av = prior.available_ms
            _set("m1_prior_atr_4h_pct_rank", prior.atr_4h_pct_rank, p_av)
            _set("m1_prior_rv_ratio_1h", prior.rv_ratio_1h, p_av)
            _set("m1_prior_bb_width_rank_1h", prior.bb_width_rank_1h, p_av)
            _set("m1_prior_coil_ema_dist_1h_atr", prior.coil_ema_dist_1h_atr, p_av)
            _set("m1_prior_comp_streak_1h", prior.comp_streak_1h, p_av)
            _set("m1_prior_box_width_15m_atr_1h", prior.box_width_15m_atr_1h, p_av)
            _set("m1_prior_comp_active", prior.comp_active, p_av)
            _set("m1_prior_comp_score", prior.comp_score, p_av)

        prev_atr_pos = prev_atr_4h if (prev_atr_4h is not None and prev_atr_4h > ZERO) else None
        if prev_atr_pos is not None:
            _set(
                "m1_range_expansion_4h",
                (bar.perp.high - bar.perp.low) / prev_atr_pos,
                self._h4_avail_max,
            )
            if len(prev_4h_bars) >= 12:
                win12 = [b.perp for b in prev_4h_bars[-12:]]
                hi12 = max(b.high for b in win12)
                lo12 = min(b.low for b in win12)
                if bar.perp.close > hi12:
                    _set("m1_breakout_dir_12", 1.0, self._h4_avail_max)
                    _set(
                        "m1_breakout_dist_12_atr",
                        (bar.perp.close - hi12) / prev_atr_pos,
                        self._h4_avail_max,
                    )
                elif bar.perp.close < lo12:
                    _set("m1_breakout_dir_12", -1.0, self._h4_avail_max)
                    _set(
                        "m1_breakout_dist_12_atr",
                        -(lo12 - bar.perp.close) / prev_atr_pos,
                        self._h4_avail_max,
                    )
                else:
                    _set("m1_breakout_dir_12", 0.0, self._h4_avail_max)
                    _set("m1_breakout_dist_12_atr", 0.0, self._h4_avail_max)
                if hi12 > lo12:
                    mid12 = (hi12 + lo12) / _D_TWO
                    half12 = (hi12 - lo12) / _D_TWO
                    _set("m1_channel_pos_12", (bar.perp.close - mid12) / half12, self._h4_avail_max)

            if len(prev_4h_bars) >= 24:
                win24 = [b.perp for b in prev_4h_bars[-24:]]
                hi24 = max(b.high for b in win24)
                lo24 = min(b.low for b in win24)
                if bar.perp.close > hi24:
                    _set("m1_breakout_dir_24", 1.0, self._h4_avail_max)
                    _set(
                        "m1_breakout_dist_24_atr",
                        (bar.perp.close - hi24) / prev_atr_pos,
                        self._h4_avail_max,
                    )
                elif bar.perp.close < lo24:
                    _set("m1_breakout_dir_24", -1.0, self._h4_avail_max)
                    _set(
                        "m1_breakout_dist_24_atr",
                        -(lo24 - bar.perp.close) / prev_atr_pos,
                        self._h4_avail_max,
                    )
                else:
                    _set("m1_breakout_dir_24", 0.0, self._h4_avail_max)
                    _set("m1_breakout_dist_24_atr", 0.0, self._h4_avail_max)

        # Save current 4H compression snapshot for NEXT 4H bar's m1_prior_* features
        curr_rv = features["g_v_rv_ratio_1h"]
        curr_bb = features["g_v_bb_width_rank_1h"]
        curr_streak = features["g_v_comp_streak_1h"]
        curr_comp_active = None if curr_streak is None else (1.0 if curr_streak >= 1.0 else 0.0)
        curr_comp_score: float | None = None
        if curr_rv is not None and curr_bb is not None and curr_atr_pct_rank is not None:
            c1 = max(0.0, min(1.0, 1.0 - curr_rv / 1.5))
            c2 = max(0.0, min(1.0, 1.0 - curr_bb))
            c3 = max(0.0, min(1.0, 1.0 - curr_atr_pct_rank))
            curr_comp_score = (c1 + c2 + c3) / 3.0
        self._prior_comp = _PriorCompSnapshot(
            close_ms=bar.close_ms,
            available_ms=max(bar.perp.available_ms, self._h1_avail_max, self._h4_avail_max),
            atr_4h_pct_rank=curr_atr_pct_rank,
            rv_ratio_1h=curr_rv,
            bb_width_rank_1h=curr_bb,
            coil_ema_dist_1h_atr=features["g_v_coil_ema_dist_1h_atr"],
            comp_streak_1h=curr_streak,
            box_width_15m_atr_1h=features["g_v_box_width_15m_atr_1h"],
            comp_active=curr_comp_active,
            comp_score=curr_comp_score,
        )

        # -------------------------------------------------------------------
        # 3) M2 · Extreme Excursion & Bar-Close Rejection features (OHLC only!)
        # -------------------------------------------------------------------
        if prev_atr_pos is not None and prev_ema_4h is not None:
            stretch_hi = (bar.perp.high - prev_ema_4h) / prev_atr_pos
            stretch_lo = (prev_ema_4h - bar.perp.low) / prev_atr_pos
            _set("m2_stretch_high_atr", stretch_hi, self._h4_avail_max)
            _set("m2_stretch_low_atr", stretch_lo, self._h4_avail_max)
            rng_z = (bar.perp.high - bar.perp.low) / prev_atr_pos
            _set("m2_range_zscore_4h", rng_z, self._h4_avail_max)

            exc_dir = 0
            abs_exc = max(stretch_hi, stretch_lo)
            if stretch_hi > stretch_lo and stretch_hi > ZERO:
                exc_dir = 1
            elif stretch_lo > stretch_hi and stretch_lo > ZERO:
                exc_dir = -1

            _set("m2_excursion_dir", float(exc_dir), self._h4_avail_max)
            _set("m2_abs_excursion_atr", abs_exc, self._h4_avail_max)
            _set("m2_signed_excursion_atr", Decimal(exc_dir) * abs_exc, self._h4_avail_max)

            if len(prev_4h_bars) >= 6:
                win6 = [b.perp for b in prev_4h_bars[-6:]]
                if exc_dir == 1:
                    hi6 = max(b.high for b in win6)
                    _set("m2_break_prior_6_atr", (bar.perp.high - hi6) / prev_atr_pos, self._h4_avail_max)
                elif exc_dir == -1:
                    lo6 = min(b.low for b in win6)
                    _set("m2_break_prior_6_atr", (lo6 - bar.perp.low) / prev_atr_pos, self._h4_avail_max)
                else:
                    _set("m2_break_prior_6_atr", 0.0, self._h4_avail_max)

            bar_range = bar.perp.high - bar.perp.low
            if exc_dir != 0 and bar_range > ZERO:
                if exc_dir == 1:
                    pullback = bar.perp.high - bar.perp.close
                    wick = bar.perp.high - max(bar.perp.open, bar.perp.close)
                else:
                    pullback = bar.perp.close - bar.perp.low
                    wick = min(bar.perp.open, bar.perp.close) - bar.perp.low
                rej_ratio = pullback / bar_range
                wick_ratio = wick / bar_range
                rej_atr = pullback / prev_atr_pos
                _set("m2_rejection_ratio", rej_ratio, self._h4_avail_max)
                _set("m2_wick_ratio", wick_ratio, self._h4_avail_max)
                _set("m2_rejection_atr", rej_atr, self._h4_avail_max)
                _set(
                    "m2_signed_rejection_score",
                    -Decimal(exc_dir) * rej_ratio * abs_exc,
                    self._h4_avail_max,
                )

        # Unsupported microstructure fields remain strictly None
        for u_name in M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS:
            features[u_name] = None

        # -------------------------------------------------------------------
        # 4) M3 · Spot-Perp Basis, Premium Index, Strictly Released Funding & Price-Only Peer
        # -------------------------------------------------------------------
        if last_spot_close is not None and last_spot_avail_ms is not None:
            _set(
                "m3_basis_close_bps",
                _basis_bps(bar.perp.close, last_spot_close),
                max(bar.perp.available_ms, last_spot_avail_ms),
            )

        basis_twap_val: float | None = None
        basis_twap_avail: int | None = None
        if basis_complete and basis_4h_vals:
            basis_twap_val = sum(v for _, v in basis_4h_vals) / len(basis_4h_vals)
            basis_twap_avail = max(av for av, _ in basis_4h_vals)
            _set("m3_basis_twap_4h_bps", basis_twap_val, basis_twap_avail)
            if len(self._basis_twap_hist) >= 6:
                prev6 = list(self._basis_twap_hist)[-6:]
                if all(x is not None for x in prev6):
                    _set(
                        "m3_basis_delta_24h_bps",
                        basis_twap_val - sum(x for x in prev6 if x is not None) / 6.0,
                        basis_twap_avail,
                    )
        self._basis_twap_hist.append(basis_twap_val)
        if basis_twap_val is not None and basis_twap_avail is not None:
            _set(
                "m3_basis_zscore_30d",
                _rolling_zscore(self._basis_twap_hist, basis_twap_val, _ZSCORE_MIN_OBS_4H),
                basis_twap_avail,
            )

        prem_twap_val: float | None = None
        prem_twap_avail: int | None = None
        if prem_complete and prem_4h_vals:
            prem_twap_val = 10_000.0 * (sum(v for _, v in prem_4h_vals) / len(prem_4h_vals))
            prem_twap_avail = max(av for av, _ in prem_4h_vals)
            _set("m3_premium_twap_4h_bps", prem_twap_val, prem_twap_avail)
        self._prem_twap_hist.append(prem_twap_val)
        if prem_twap_val is not None and prem_twap_avail is not None:
            _set(
                "m3_premium_zscore_30d",
                _rolling_zscore(self._prem_twap_hist, prem_twap_val, _ZSCORE_MIN_OBS_4H),
                prem_twap_avail,
            )

        # Strictly released funding features (available_ms <= dec_ms)
        if self._released_funding:
            latest_f = self._released_funding[-1]
            f_avail = latest_f.available_ms
            _set("m3_funding_last_bps", latest_f.funding_rate * 10_000.0, f_avail)
            _set(
                "m3_funding_ann_rate_pct",
                latest_f.funding_rate * (24.0 / latest_f.interval_hours) * 365.0 * 100.0,
                f_avail,
            )
            _set("m3_funding_interval_hours", float(latest_f.interval_hours), f_avail)
            _set("m3_ms_since_last_funding", float(dec_ms - latest_f.funding_time_ms), f_avail)

            # 8h-equivalent bps per settlement (normalizes SOL 2h/4h/8h cadence cleanly!)
            eq8_24h = [
                f.funding_rate * (8.0 / f.interval_hours) * 10_000.0
                for f in self._released_funding
                if f.funding_time_ms > dec_ms - _FUNDING_WINDOW_24H_MS
            ]
            if eq8_24h:
                _set("m3_funding_mean_24h_bps", sum(eq8_24h) / len(eq8_24h), f_avail)

            eq8_30d = [
                f.funding_rate * (8.0 / f.interval_hours) * 10_000.0
                for f in self._released_funding
                if f.funding_time_ms > dec_ms - _FUNDING_WINDOW_30D_MS
            ]
            if len(eq8_30d) >= _FUNDING_ZSCORE_MIN_OBS:
                curr_eq8 = eq8_30d[-1]
                _set(
                    "m3_funding_zscore_30d",
                    _rolling_zscore(eq8_30d, curr_eq8, _FUNDING_ZSCORE_MIN_OBS),
                    f_avail,
                )

        # Composite basis + premium + released funding dislocation z-score
        fz = features["m3_funding_zscore_30d"]
        bz = features["m3_basis_zscore_30d"]
        pz = features["m3_premium_zscore_30d"]
        if fz is not None and (bz is not None or pz is not None):
            comps = [x for x in (bz, pz, fz) if x is not None]
            comp_avail = max(
                av
                for av in (
                    self._released_funding[-1].available_ms if self._released_funding else None,
                    basis_twap_avail if bz is not None else None,
                    prem_twap_avail if pz is not None else None,
                )
                if av is not None
            )
            _set("m3_basis_funding_composite_z", sum(comps) / len(comps), comp_avail)

        # Matched price-only peer features (zero spot/premium/funding inputs!)
        ret_24h_val: float | None = None
        if len(prev_4h_bars) >= 6:
            c_prev6 = prev_4h_bars[-6].perp.close
            if c_prev6 > ZERO:
                ret_24h_val = float((bar.perp.close - c_prev6) / c_prev6)
        self._perp_ret24_hist.append(ret_24h_val)
        if ret_24h_val is not None:
            _set(
                "m3_perp_ret_24h_zscore",
                _rolling_zscore(self._perp_ret24_hist, ret_24h_val, _ZSCORE_MIN_OBS_4H),
                self._h4_avail_max,
            )

        self._perp_stretch_hist.append(ema_stretch_4h_val)
        if ema_stretch_4h_val is not None:
            _set(
                "m3_perp_ema_stretch_zscore",
                _rolling_zscore(self._perp_stretch_hist, ema_stretch_4h_val, _ZSCORE_MIN_OBS_4H),
                self._h4_avail_max,
            )

        utc_h = (dec_ms // MS_1H) % 24
        _set("m3_utc_hour", float(utc_h), bar.perp.available_ms)
        _set("m3_is_settlement_clock", 1.0 if utc_h in (0, 8, 16) else 0.0, bar.perp.available_ms)

        if dec_ms < self.eval_start_ms:
            return None

        missing_flags = {name: (features[name] is None) for name in MECH_ALL_FEATURE_NAMES}
        return MechClockRow(
            asset=self.asset,
            decision_ms=dec_ms,
            year=utc_year(dec_ms),
            perp_close=bar.perp.close,
            atr_4h=atr_4h_pos,
            feature_available_ms=max_avail,
            features=features,
            missing_flags=missing_flags,
        )

    def push_slot(self, raw_slot: StreamSlot5m) -> MechClockRow | None:
        """Consume one chronological 5m slot; returns a ``MechClockRow`` when a 4H bar closes."""
        p_obs = raw_slot.perp
        if p_obs.instrument != self.asset:
            raise ResearchError(f"Mixed instrument {p_obs.instrument!r} != {self.asset!r}")
        if (
            p_obs.open_ms >= DEV_CUTOFF_MS
            or p_obs.close_ms >= DEV_CUTOFF_MS
            or p_obs.available_ms >= DEV_CUTOFF_MS
        ):
            raise LookaheadError("Perp bar reaches or exceeds Holdout cutoff")
        if p_obs.close_ms - p_obs.open_ms != MS_5M:
            raise ResearchError(f"Expected 5m bar, got span {p_obs.close_ms - p_obs.open_ms}")

        perp_clean = validate_bar_numeric_payload(p_obs)
        if perp_clean is None:
            return None

        spot_clean: CleanOhlcBar | None = None
        if raw_slot.spot is not None:
            s_obs = raw_slot.spot
            if s_obs.available_ms >= DEV_CUTOFF_MS or s_obs.close_ms >= DEV_CUTOFF_MS:
                raise LookaheadError("Spot bar reaches or exceeds Holdout cutoff")
            if (
                s_obs.instrument == self.asset
                and s_obs.open_ms == perp_clean.open_ms
                and s_obs.close_ms == perp_clean.close_ms
                and s_obs.available_ms <= perp_clean.close_ms
            ):
                spot_clean = validate_bar_numeric_payload(s_obs)

        if self._last_5m_close_ms is not None:
            if perp_clean.open_ms < self._last_5m_close_ms:
                raise ResearchError("Non-monotonic 5m stream")
            if perp_clean.open_ms != self._last_5m_close_ms:
                self._reset_perp_state(count_reset=True)
        self._last_5m_close_ms = perp_clean.close_ms

        slot = _Slot5m(
            open_ms=perp_clean.open_ms,
            close_ms=perp_clean.close_ms,
            perp=perp_clean,
            spot=spot_clean,
        )

        # Track 4H bucket auxiliary basis/premium accumulators aligned to MS_4H grid
        bucket_open_4h = (slot.open_ms // MS_4H) * MS_4H
        b4 = self._buckets[MS_4H]
        if b4 and (b4[0].open_ms // MS_4H) * MS_4H != bucket_open_4h:
            b4.clear()
            self._basis_4h_bucket.clear()
            self._prem_4h_bucket.clear()

        # Append into 15m, 1h, 4h buckets identically to s2_h5_features._CausalMultiClockResampler
        emitted: MechClockRow | None = None
        for frame_ms in (MS_15M, MS_1H, MS_4H):
            needed = frame_ms // MS_5M
            bucket = self._buckets[frame_ms]
            bucket_open = (slot.open_ms // frame_ms) * frame_ms
            if bucket and (bucket[0].open_ms // frame_ms) * frame_ms != bucket_open:
                bucket.clear()
                if frame_ms == MS_4H:
                    self._basis_4h_bucket.clear()
                    self._prem_4h_bucket.clear()
            if not bucket and slot.open_ms != bucket_open:
                continue
            bucket.append(slot)
            if frame_ms == MS_4H:
                if spot_clean is not None:
                    b_bps = float(_basis_bps(perp_clean.close, spot_clean.close))
                    if math.isfinite(b_bps):
                        self._basis_4h_bucket.append(
                            (max(perp_clean.available_ms, spot_clean.available_ms), b_bps)
                        )
                if (
                    raw_slot.premium_close is not None
                    and raw_slot.premium_available_ms is not None
                    and math.isfinite(raw_slot.premium_close)
                    and raw_slot.premium_available_ms <= perp_clean.close_ms
                    and raw_slot.premium_available_ms < DEV_CUTOFF_MS
                ):
                    self._prem_4h_bucket.append(
                        (raw_slot.premium_available_ms, float(raw_slot.premium_close))
                    )

            if len(bucket) == needed and slot.close_ms == bucket_open + frame_ms:
                resampled = _aggregate_bucket(frame_ms, bucket)
                bucket.clear()
                if frame_ms == MS_15M:
                    self._on_complete_15m(resampled)
                elif frame_ms == MS_1H:
                    self._on_complete_1h(resampled)
                else:
                    basis_complete = len(self._basis_4h_bucket) == needed
                    prem_complete = len(self._prem_4h_bucket) == needed
                    emitted = self._on_complete_4h(
                        resampled,
                        basis_4h_vals=list(self._basis_4h_bucket),
                        basis_complete=basis_complete,
                        prem_4h_vals=list(self._prem_4h_bucket),
                        prem_complete=prem_complete,
                        last_spot_close=spot_clean.close if spot_clean is not None else None,
                        last_spot_avail_ms=(
                            spot_clean.available_ms if spot_clean is not None else None
                        ),
                    )
                    self._basis_4h_bucket.clear()
                    self._prem_4h_bucket.clear()
        return emitted


def extract_mech_features_from_slots(
    asset: str,
    slots: Iterable[StreamSlot5m],
    *,
    funding_events: Sequence[FundingObservation] = (),
    eval_start_ms: int = EVAL_START_MS,
    h5_config: H5FeatureConfig | None = None,
) -> tuple[MechClockRow, ...]:
    """Run the streaming feature engine over an ordered iterable of 5m slots."""
    engine = StreamingMechFeatureEngine(
        asset,
        eval_start_ms=eval_start_ms,
        h5_config=h5_config,
        funding_events=funding_events,
    )
    rows: list[MechClockRow] = []
    for slot in slots:
        row = engine.push_slot(slot)
        if row is not None:
            rows.append(row)
    return tuple(rows)


# ---------------------------------------------------------------------------
# DATA-03 Streaming Parquet Loader (Strictly < DEV_CUTOFF_MS, zero OI/aggTrades)
# ---------------------------------------------------------------------------


def _load_funding_observations_data03(
    asset: str,
    *,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    start_ms: int = DEV_START_MS,
    end_ms: int = DEV_CUTOFF_MS,
) -> tuple[FundingObservation, ...]:
    paths, _, _ = market.resolve_data03_partitions(
        manifest_path,
        symbol=asset,
        dataset="funding",
        frame="settlement",
        market_type="perp",
        start_ms=start_ms,
        end_ms=end_ms,
        expected_manifest_sha256=expected_manifest_sha256,
        cutoff_ms=DEV_CUTOFF_MS,
    )
    events: list[FundingObservation] = []
    cols = ["funding_time_ms", "available_ms", "funding_rate", "interval_hours"]
    for p in paths:
        tbl = pq.ParquetFile(p).read(columns=cols)
        ft_l = tbl.column("funding_time_ms").to_pylist()
        av_l = tbl.column("available_ms").to_pylist()
        fr_l = tbl.column("funding_rate").to_pylist()
        ih_l = tbl.column("interval_hours").to_pylist()
        for ft, av, fr, ih in zip(ft_l, av_l, fr_l, ih_l, strict=True):
            ft_i = int(ft)
            av_i = int(av)
            if ft_i >= end_ms or av_i >= end_ms:
                continue
            if ft_i < start_ms:
                continue
            events.append(
                FundingObservation(
                    funding_time_ms=ft_i,
                    available_ms=av_i,
                    funding_rate=float(fr),
                    interval_hours=int(ih),
                )
            )
    events.sort(key=lambda x: (x.available_ms, x.funding_time_ms))
    return tuple(events)


def _iter_data03_monthly_slots(
    asset: str,
    *,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    start_ms: int = DEV_START_MS,
    end_ms: int = DEV_CUTOFF_MS,
) -> Iterable[StreamSlot5m]:
    """Stream month-by-month aligned 5m perp/spot/premium slots with low peak RSS."""
    perp_paths, _, _ = market.resolve_data03_partitions(
        manifest_path,
        symbol=asset,
        dataset="klines",
        frame="5m",
        market_type="perp",
        start_ms=start_ms,
        end_ms=end_ms,
        expected_manifest_sha256=expected_manifest_sha256,
        cutoff_ms=DEV_CUTOFF_MS,
    )
    spot_paths, _, _ = market.resolve_data03_partitions(
        manifest_path,
        symbol=asset,
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=start_ms,
        end_ms=end_ms,
        expected_manifest_sha256=expected_manifest_sha256,
        cutoff_ms=DEV_CUTOFF_MS,
    )
    prem_paths, _, _ = market.resolve_data03_partitions(
        manifest_path,
        symbol=asset,
        dataset="premium_klines",
        frame="5m",
        market_type="perp",
        start_ms=start_ms,
        end_ms=end_ms,
        expected_manifest_sha256=expected_manifest_sha256,
        cutoff_ms=DEV_CUTOFF_MS,
    )

    spot_by_period = {p.parent.name: p for p in spot_paths}
    prem_by_period = {p.parent.name: p for p in prem_paths}
    kline_cols = [
        "open_ms",
        "close_ms",
        "available_ms",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "trade_count",
    ]
    prem_cols = ["open_ms", "close_ms", "available_ms", "close"]

    for perp_p in sorted(perp_paths, key=lambda x: x.parent.name):
        period = perp_p.parent.name
        # Load spot map for this single month only (~8.9k rows -> tiny memory)
        spot_map: dict[int, ObservedBar] = {}
        sp_path = spot_by_period.get(period)
        if sp_path is not None:
            stbl = pq.ParquetFile(sp_path).read(columns=kline_cols)
            s_data = [stbl.column(c).to_pylist() for c in kline_cols]
            for om, cm, av, o, h, lo, c, v, qv, tc in zip(*s_data, strict=True):
                cm_i = int(cm)
                av_i = int(av)
                if cm_i >= end_ms or av_i >= end_ms or int(om) < start_ms:
                    continue
                spot_map[int(om)] = ObservedBar(
                    instrument=asset,
                    source="spot",
                    open_ms=int(om),
                    close_ms=cm_i,
                    available_ms=av_i,
                    open=o,
                    high=h,
                    low=lo,
                    close=c,
                    volume=v,
                    quote_volume=qv,
                    trade_count=tc,
                    provenance="data03_r2_parquet:spot",
                )

        # Load premium map for this single month only
        prem_map: dict[int, tuple[int, float]] = {}
        pr_path = prem_by_period.get(period)
        if pr_path is not None:
            ptbl = pq.ParquetFile(pr_path).read(columns=prem_cols)
            for om, cm, av, c in zip(
                ptbl.column("open_ms").to_pylist(),
                ptbl.column("close_ms").to_pylist(),
                ptbl.column("available_ms").to_pylist(),
                ptbl.column("close").to_pylist(),
                strict=True,
            ):
                cm_i = int(cm)
                av_i = int(av)
                if cm_i >= end_ms or av_i >= end_ms or int(om) < start_ms:
                    continue
                if c is not None and math.isfinite(float(c)):
                    prem_map[int(om)] = (av_i, float(c))

        # Stream perp rows for this month
        tbl = pq.ParquetFile(perp_p).read(columns=kline_cols)
        p_data = [tbl.column(c).to_pylist() for c in kline_cols]
        for om, cm, av, o, h, lo, c, v, qv, tc in zip(*p_data, strict=True):
            om_i = int(om)
            cm_i = int(cm)
            av_i = int(av)
            if cm_i >= end_ms or av_i >= end_ms or om_i < start_ms:
                continue
            p_bar = ObservedBar(
                instrument=asset,
                source="perp",
                open_ms=om_i,
                close_ms=cm_i,
                available_ms=av_i,
                open=o,
                high=h,
                low=lo,
                close=c,
                volume=v,
                quote_volume=qv,
                trade_count=tc,
                provenance="data03_r2_parquet:perp",
            )
            prem_tup = prem_map.get(om_i)
            yield StreamSlot5m(
                perp=p_bar,
                spot=spot_map.get(om_i),
                premium_close=prem_tup[1] if prem_tup is not None else None,
                premium_available_ms=prem_tup[0] if prem_tup is not None else None,
            )


def build_data03_mech_features(
    asset: str,
    *,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    eval_start_ms: int = EVAL_START_MS,
) -> tuple[tuple[MechClockRow, ...], dict[str, Any]]:
    """Build strictly causal 4H-clock features for one asset directly from DATA-03 Parquet."""
    enforce_dev_clock(eval_start_ms, name="eval_start_ms")
    funding = _load_funding_observations_data03(
        asset,
        manifest_path=manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    engine = StreamingMechFeatureEngine(
        asset,
        eval_start_ms=eval_start_ms,
        funding_events=funding,
    )
    rows: list[MechClockRow] = []
    slot_count = 0
    spot_missing_5m = 0
    prem_missing_5m = 0
    for slot in _iter_data03_monthly_slots(
        asset,
        manifest_path=manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
    ):
        slot_count += 1
        if slot.spot is None:
            spot_missing_5m += 1
        if slot.premium_close is None:
            prem_missing_5m += 1
        row = engine.push_slot(slot)
        if row is not None:
            rows.append(row)

    # Funding cadence summary for auditability (highlights SOL 8h->4h->2h->8h shifts!)
    cadence_changes: list[list[int]] = []
    prev_ih: int | None = None
    late_ms_count = 0
    for f in funding:
        if f.interval_hours != prev_ih:
            cadence_changes.append([f.funding_time_ms, f.interval_hours])
            prev_ih = f.interval_hours
        if f.funding_time_ms % HOUR != 0:
            late_ms_count += 1

    meta = {
        "contract_version": MECH_CONTRACT_VERSION,
        "asset": asset,
        "manifest_sha256": expected_manifest_sha256,
        "eval_start_ms": eval_start_ms,
        "cutoff_ms": DEV_CUTOFF_MS,
        "slots_5m_read": slot_count,
        "spot_missing_5m": spot_missing_5m,
        "premium_missing_5m": prem_missing_5m,
        "perp_gap_resets": engine.gap_resets,
        "funding_settlements_read": len(funding),
        "funding_late_ms_count": late_ms_count,
        "funding_cadence_changes": cadence_changes,
        "clock_rows_4h": len(rows),
        "first_decision_ms": rows[0].decision_ms if rows else None,
        "last_decision_ms": rows[-1].decision_ms if rows else None,
        "feature_count": len(MECH_ALL_FEATURE_NAMES),
        "h5_feature_count": len(H5_FEATURE_NAMES),
        "unsupported_microstructure_fields": list(M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS),
    }
    return tuple(rows), meta


# ---------------------------------------------------------------------------
# Feature Cache Persistence (strictly separate from outcome caches)
# ---------------------------------------------------------------------------


def save_feature_cache(
    cache_path: Path,
    rows: Sequence[MechClockRow],
    meta: Mapping[str, Any],
) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta": dict(meta),
        "rows": [r.to_cache_dict() for r in rows],
    }
    with gzip.open(cache_path, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, sort_keys=True, allow_nan=False, separators=(",", ":"))


def load_feature_cache(cache_path: Path) -> tuple[tuple[MechClockRow, ...], dict[str, Any]]:
    with gzip.open(cache_path, "rt", encoding="utf-8") as fh:
        payload = json.load(fh)
    meta = dict(payload["meta"])
    rows = tuple(MechClockRow.from_cache_dict(r) for r in payload["rows"])
    for r in rows:
        if r.decision_ms >= DEV_CUTOFF_MS:
            raise LookaheadError("Cached feature row reaches or exceeds Holdout cutoff")
    return rows, meta


def load_or_build_data03_features(
    asset: str,
    cache_dir: Path,
    *,
    force_rebuild: bool = False,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
) -> tuple[tuple[MechClockRow, ...], dict[str, Any], bool]:
    cache_path = cache_dir / f"features_{asset}_4h.json.gz"
    if not force_rebuild and cache_path.is_file():
        rows, meta = load_feature_cache(cache_path)
        if (
            meta.get("contract_version") == MECH_CONTRACT_VERSION
            and meta.get("asset") == asset
            and meta.get("manifest_sha256") == expected_manifest_sha256
        ):
            return rows, meta, True
    rows, meta = build_data03_mech_features(
        asset,
        manifest_path=manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    save_feature_cache(cache_path, rows, meta)
    return rows, meta, False
