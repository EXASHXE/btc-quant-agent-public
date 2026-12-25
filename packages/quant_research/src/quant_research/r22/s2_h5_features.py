"""R22 S2-H5-A causal G-T / G-V feature extractor and plain H12-v1 row join adapter.

Provenance:
  Selected causal indicator primitives and multi-clock resampling semantics are adapted
  from pinned S2-G reference commit ``94cf0960a3398071d4d12af98362f0bca91bae5c``
  (branch ``feat/r22-s2-g-trend-volatility-20261214``):
    - ``s2_g_contracts.py``: ``MultiClockResampler``, ``_aggregate_bucket``
    - ``s2_g_mechanisms.py``: ``_ema``, ``_wilder_atr``, ``_true_range``, ``_kaufman_er``,
      ``_median_decimal``, ``_basis_bps``, ``_realized_vol_float``, ``_bb_width_series``,
      ``_percentile_rank_last``, plus G-T/G-V continuous state metrics.

Intentional, documented differences from S2-G's standalone strategy state machines:
  1. Stateless with respect to trades, holdings, cooldowns, and G entry thresholds:
     every H12 opportunity row receives continuous pre-decision features without
     requiring G signal confirmation or an open position.
  2. Does not require mark klines to compute price-trend / volatility-compression context
     (mark gaps do not drop perp/spot context; perp gaps still fail-closed and spot gaps
     mask only spot-derived features).
  3. Continuous signed directional metrics (``g_t_ema_slope_*``, ``g_t_ema_stretch_4h_atr``,
     ``g_t_basis_delta_15m_bps``, ``g_v_perp_spot_ret_diff_15m_bps``) omit G's hard
     thresholded direction multiplier so downstream H12/H5-B models see smooth inputs.
  4. When ``rv_long == 0.0``, ``g_v_rv_ratio_1h`` emits ``None`` with ``missing=True``
     rather than G-V's ``999.0`` boolean-gate sentinel.
"""

from __future__ import annotations

import copy
import itertools
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .._common import ZERO, ResearchError
from ..records import LookaheadError
from .s2_h5_contracts import (
    DEV_CUTOFF_MS,
    G_SOURCE_PIN_COMMIT,
    H5_CONTRACT_VERSION,
    H5_FEATURE_NAMES,
    CleanOhlcBar,
    H5FeatureConfig,
    H5FeatureDiagnostics,
    H5FeatureOutput,
    ObservedBar,
    normalize_timestamp_ms,
    resolve_effective_cutoff_ms,
    validate_bar_numeric_payload,
    validate_h5_output_bounds,
    validate_h12_row,
)

_D_TEN_THOUSAND = Decimal("10000")
_D_TWO = Decimal("2")


# ---------------------------------------------------------------------------
# Minimal extracted causal primitives from pinned S2-G (94cf0960a3398071d4d12af98362f0bca91bae5c)
# ---------------------------------------------------------------------------


def _ema(values: Sequence[Decimal], period: int) -> list[Decimal]:
    """Causal EMA matching pinned ``s2_g_mechanisms._ema``."""
    if len(values) < period or period <= 0:
        raise ResearchError("Insufficient bars for EMA")
    seed = sum(values[:period], ZERO) / Decimal(period)
    out = [seed]
    alpha = _D_TWO / Decimal(period + 1)
    for val in values[period:]:
        out.append(out[-1] + alpha * (val - out[-1]))
    return out


def _true_range(prev: CleanOhlcBar, curr: CleanOhlcBar) -> Decimal:
    """True range matching pinned ``s2_g_mechanisms._true_range``."""
    return max(curr.high - curr.low, abs(curr.high - prev.close), abs(curr.low - prev.close))


def _wilder_atr_series(bars: Sequence[CleanOhlcBar], period: int) -> list[Decimal]:
    """Causal Wilder ATR series whose prefix endpoints match pinned ``s2_g_mechanisms._wilder_atr``."""
    if len(bars) < period + 1 or period <= 0:
        raise ResearchError("Insufficient bars for Wilder ATR")
    trs = [_true_range(prev, curr) for prev, curr in itertools.pairwise(bars)]
    val = sum(trs[:period], ZERO) / Decimal(period)
    out = [val]
    p_dec = Decimal(period)
    p_m1 = Decimal(period - 1)
    for tr in trs[period:]:
        val = (p_m1 * val + tr) / p_dec
        out.append(val)
    return out


def _kaufman_er(closes: Sequence[Decimal], period: int) -> Decimal:
    """Causal Kaufman efficiency ratio matching pinned ``s2_g_mechanisms._kaufman_er``."""
    if len(closes) < period + 1 or period <= 0:
        raise ResearchError("Insufficient closes for Kaufman ER")
    segment = closes[-(period + 1) :]
    net = abs(segment[-1] - segment[0])
    path = sum((abs(b - a) for a, b in itertools.pairwise(segment)), ZERO)
    if path <= ZERO:
        return ZERO
    return net / path


def _median_decimal(values: Sequence[Decimal]) -> Decimal:
    """Exact Decimal median matching pinned ``s2_g_mechanisms._median_decimal``."""
    if not values:
        raise ResearchError("Empty sequence for median")
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / _D_TWO


def _basis_bps(perp_close: Decimal, spot_close: Decimal) -> Decimal:
    """Perp-spot basis in bps matching pinned ``s2_g_mechanisms._basis_bps``."""
    return _D_TEN_THOUSAND * (perp_close - spot_close) / spot_close


def _realized_vol_float(closes: Sequence[Decimal], period: int) -> float:
    """Trailing sample log-return volatility matching pinned ``s2_g_mechanisms._realized_vol_float``."""
    if len(closes) < period + 1 or period < 2:
        raise ResearchError("Insufficient closes for realized volatility")
    seg = closes[-(period + 1) :]
    rets = [math.log(float(b) / float(a)) for a, b in itertools.pairwise(seg)]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(max(var, 0.0))


def _bb_width_series(closes: Sequence[Decimal], period: int) -> list[float]:
    """Causal Bollinger Band width series matching pinned ``s2_g_mechanisms._bb_width_series``."""
    if len(closes) < period or period < 2:
        raise ResearchError("Insufficient closes for Bollinger width")
    fcloses = [float(c) for c in closes]
    out: list[float] = []
    for idx in range(period - 1, len(fcloses)):
        win = fcloses[idx - period + 1 : idx + 1]
        mean = sum(win) / period
        if mean <= 0.0:
            out.append(0.0)
            continue
        var = sum((x - mean) ** 2 for x in win) / period
        out.append(4.0 * math.sqrt(max(var, 0.0)) / mean)
    return out


def _percentile_rank_last(values: Sequence[float], window: int) -> float:
    """Trailing empirical percentile rank matching pinned ``s2_g_mechanisms._percentile_rank_last``."""
    if len(values) < window or window <= 0:
        raise ResearchError("Insufficient values for percentile rank")
    tail = values[-window:]
    curr = tail[-1]
    return sum(1 for x in tail if x <= curr) / len(tail)


# ---------------------------------------------------------------------------
# Causal multi-clock resampling (completed trailing windows only, gap-reset)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Slot5m:
    open_ms: int
    close_ms: int
    perp: CleanOhlcBar
    spot: CleanOhlcBar | None


@dataclass(frozen=True, slots=True)
class _ResampledBar:
    frame_ms: int
    open_ms: int
    close_ms: int
    perp: CleanOhlcBar
    spot: CleanOhlcBar | None
    spot_complete: bool


def _aggregate_bucket(frame_ms: int, slots: Sequence[_Slot5m]) -> _ResampledBar:
    first = slots[0]
    last = slots[-1]
    perps = [s.perp for s in slots]
    perp_bar = CleanOhlcBar(
        open_ms=first.open_ms,
        close_ms=last.close_ms,
        available_ms=max(b.available_ms for b in perps),
        open=perps[0].open,
        high=max(b.high for b in perps),
        low=min(b.low for b in perps),
        close=perps[-1].close,
        volume=sum((b.volume for b in perps), ZERO),
        quote_volume=sum((b.quote_volume for b in perps), ZERO),
        trade_count=sum(b.trade_count for b in perps),
    )
    spot_complete = all(s.spot is not None for s in slots)
    spot_bar: CleanOhlcBar | None = None
    if spot_complete:
        spots = [s.spot for s in slots if s.spot is not None]
        spot_bar = CleanOhlcBar(
            open_ms=first.open_ms,
            close_ms=last.close_ms,
            available_ms=max(b.available_ms for b in spots),
            open=spots[0].open,
            high=max(b.high for b in spots),
            low=min(b.low for b in spots),
            close=spots[-1].close,
            volume=sum((b.volume for b in spots), ZERO),
            quote_volume=sum((b.quote_volume for b in spots), ZERO),
            trade_count=sum(b.trade_count for b in spots),
        )
    return _ResampledBar(
        frame_ms=frame_ms,
        open_ms=first.open_ms,
        close_ms=last.close_ms,
        perp=perp_bar,
        spot=spot_bar,
        spot_complete=spot_complete,
    )


class _CausalMultiClockResampler:
    """Completed-bar 5m -> 15m/1h/4h resampler with gap-reset and independent spot tracking.

    Adapted from pinned ``s2_g_contracts.MultiClockResampler``. Unlike S2-G's execution
    resampler, mark klines are not required here and spot missingness does not reset perp
    windows (spot-dependent features fail closed to missing while perp features persist).
    """

    def __init__(self, config: H5FeatureConfig) -> None:
        self._base_ms = config.base_frame_ms
        self._frames = (config.frame_15m_ms, config.frame_1h_ms, config.frame_4h_ms)
        self._buckets: dict[int, list[_Slot5m]] = {f: [] for f in self._frames}
        self._completed: dict[int, list[_ResampledBar]] = {f: [] for f in self._frames}
        self._slots_5m: list[_Slot5m] = []
        self._last_close_ms: int | None = None
        self.gap_resets: int = 0

    def _reset_all(self) -> None:
        for f in self._frames:
            self._buckets[f].clear()
            self._completed[f].clear()
        self._slots_5m.clear()
        self.gap_resets += 1

    def update(self, slot: _Slot5m) -> None:
        if self._last_close_ms is not None and slot.open_ms != self._last_close_ms:
            self._reset_all()
        self._last_close_ms = slot.close_ms
        self._slots_5m.append(slot)

        for frame_ms in self._frames:
            needed = frame_ms // self._base_ms
            bucket = self._buckets[frame_ms]
            bucket_open = (slot.open_ms // frame_ms) * frame_ms
            if bucket and (bucket[0].open_ms // frame_ms) * frame_ms != bucket_open:
                bucket.clear()
            if not bucket and slot.open_ms != bucket_open:
                continue
            bucket.append(slot)
            if len(bucket) == needed and slot.close_ms == bucket_open + frame_ms:
                self._completed[frame_ms].append(_aggregate_bucket(frame_ms, bucket))
                bucket.clear()

    def bars(self, frame_ms: int) -> tuple[_ResampledBar, ...]:
        return tuple(self._completed[frame_ms])

    @property
    def contiguous_5m_count(self) -> int:
        return len(self._slots_5m)


# ---------------------------------------------------------------------------
# Public causal feature computation & H12-v1 row join adapter
# ---------------------------------------------------------------------------


def _finite_float_or_none(value: Decimal | float) -> float | None:
    out = float(value)
    if not math.isfinite(out):
        return None
    # Normalize negative zero to canonical +0.0 for deterministic serialization.
    return 0.0 if out == 0.0 else out


def compute_h5_features(
    asset: str,
    decision_ms: int,
    bars: Sequence[ObservedBar | Mapping[str, Any]],
    *,
    config: H5FeatureConfig | None = None,
) -> H5FeatureOutput:
    """Compute causal G-T / G-V pre-decision features for ``(asset, decision_ms)``.

    Strictly excludes any bar with ``close_ms > decision_ms`` or ``available_ms > decision_ms``
    before duplicate/nonfinite evaluation so future perturbations never affect output
    (strict prefix invariance).
    """
    cfg = config or H5FeatureConfig()
    effective_cutoff = resolve_effective_cutoff_ms(cfg.max_allowed_ms)
    if not isinstance(asset, str) or asset not in cfg.allowed_assets:
        raise ResearchError(f"Unsupported asset {asset!r}; allowed={cfg.allowed_assets}")
    dec_ms = normalize_timestamp_ms(
        decision_ms, time_unit="ms", name="decision_ms", max_allowed_ms=effective_cutoff
    )
    if dec_ms >= DEV_CUTOFF_MS or dec_ms >= effective_cutoff:
        raise LookaheadError(
            f"decision_ms ({dec_ms}) reaches or exceeds cutoff ({effective_cutoff})"
        )

    bars_input_total = len(bars)
    excluded_future_close = 0
    excluded_delayed_avail = 0
    excluded_other_asset = 0

    # Stage 1: Parse clocks/units, enforce global Holdout & effective cutoff, apply strict causal horizon FIRST.
    causal_grouped: dict[tuple[str, int], list[ObservedBar]] = defaultdict(list)
    for raw in bars:
        bar = raw if isinstance(raw, ObservedBar) else ObservedBar.from_mapping(raw)
        if (
            bar.open_ms >= DEV_CUTOFF_MS
            or bar.close_ms >= DEV_CUTOFF_MS
            or bar.available_ms >= DEV_CUTOFF_MS
            or bar.open_ms >= effective_cutoff
            or bar.close_ms >= effective_cutoff
            or bar.available_ms >= effective_cutoff
        ):
            raise LookaheadError(
                f"ObservedBar reaches or exceeds Holdout/max cutoff ({effective_cutoff}): "
                f"open_ms={bar.open_ms}, close_ms={bar.close_ms}, available_ms={bar.available_ms}"
            )
        if bar.instrument != asset:
            excluded_other_asset += 1
            continue
        if bar.close_ms > dec_ms:
            excluded_future_close += 1
            continue
        if bar.available_ms > dec_ms:
            excluded_delayed_avail += 1
            continue
        if bar.close_ms - bar.open_ms != cfg.base_frame_ms:
            raise ResearchError(
                f"ObservedBar interval ({bar.close_ms - bar.open_ms} ms) does not match "
                f"base_frame_ms ({cfg.base_frame_ms} ms)"
            )
        causal_grouped[(bar.source, bar.open_ms)].append(bar)

    # Stage 2: Deduplication and nonfinite/numeric hygiene strictly within causal prefix.
    dup_exact = 0
    dup_conflicting = 0
    invalid_perp = 0
    invalid_spot = 0

    valid_perp: dict[int, CleanOhlcBar] = {}
    valid_spot: dict[int, CleanOhlcBar] = {}

    for (source, open_ms), group in sorted(causal_grouped.items()):
        parsed = [validate_bar_numeric_payload(b) for b in group]
        if any(p is None for p in parsed):
            has_valid = any(p is not None for p in parsed)
            if len(group) > 1 and has_valid:
                if cfg.duplicate_policy == "REJECT_CONFLICTING":
                    raise ResearchError(
                        f"Conflicting duplicate with invalid payload for {asset}/{source} at open_ms={open_ms}"
                    )
                dup_conflicting += 1
            if source == "perp":
                invalid_perp += 1
            else:
                invalid_spot += 1
            continue

        clean_list = [p for p in parsed if p is not None]
        keys = {p.payload_key() for p in clean_list}
        if len(keys) > 1:
            if cfg.duplicate_policy == "REJECT_CONFLICTING":
                raise ResearchError(
                    f"Conflicting duplicate bars for {asset}/{source} at open_ms={open_ms}"
                )
            dup_conflicting += 1
            continue

        if len(clean_list) > 1:
            dup_exact += len(clean_list) - 1
        chosen = clean_list[0]
        if source == "perp":
            valid_perp[open_ms] = chosen
        else:
            valid_spot[open_ms] = chosen

    # Stage 3: Strictly chronological completed-bar multi-clock resampling.
    resampler = _CausalMultiClockResampler(cfg)
    for open_ms in sorted(valid_perp):
        perp_bar = valid_perp[open_ms]
        spot_bar = valid_spot.get(open_ms)
        if spot_bar is not None and spot_bar.close_ms != perp_bar.close_ms:
            spot_bar = None
        resampler.update(
            _Slot5m(
                open_ms=perp_bar.open_ms,
                close_ms=perp_bar.close_ms,
                perp=perp_bar,
                spot=spot_bar,
            )
        )

    m15 = resampler.bars(cfg.frame_15m_ms)
    h1 = resampler.bars(cfg.frame_1h_ms)
    h4 = resampler.bars(cfg.frame_4h_ms)

    # Stage 4: Compute all 17 canonical G-T / G-V causal features with exact availability tracking.
    features: dict[str, float | None] = {name: None for name in H5_FEATURE_NAMES}
    per_avail: dict[str, int | None] = {name: None for name in H5_FEATURE_NAMES}

    def _set(name: str, raw_val: Decimal | float | None, avail_ms: int) -> None:
        if raw_val is None:
            return
        clean = _finite_float_or_none(raw_val)
        if clean is None:
            return
        if avail_ms > dec_ms:
            raise LookaheadError(
                f"Feature {name!r} availability {avail_ms} exceeds decision_ms {dec_ms}"
            )
        if avail_ms >= DEV_CUTOFF_MS or avail_ms >= effective_cutoff:
            raise LookaheadError(
                f"Feature {name!r} availability {avail_ms} reaches or exceeds cutoff ({effective_cutoff})"
            )
        features[name] = clean
        per_avail[name] = avail_ms

    # --- 4H G-T features ---
    perp_4h = [b.perp for b in h4]
    closes_4h = [b.close for b in perp_4h]
    avail_4h_all = max((b.available_ms for b in perp_4h), default=0)

    if len(h4) >= cfg.er_4h_period + 1:
        er_win = perp_4h[-(cfg.er_4h_period + 1) :]
        er_avail = max(b.available_ms for b in er_win)
        _set("g_t_er_4h", _kaufman_er(closes_4h, cfg.er_4h_period), er_avail)

    atr_4h: Decimal | None = None
    if len(h4) >= cfg.atr_4h_period + 1:
        atr_4h_val = _wilder_atr_series(perp_4h, cfg.atr_4h_period)[-1]
        if atr_4h_val > ZERO:
            atr_4h = atr_4h_val
            tr4 = _true_range(perp_4h[-2], perp_4h[-1])
            _set("g_t_shock_tr_ratio_4h", tr4 / atr_4h, avail_4h_all)

    if atr_4h is not None and len(h4) >= cfg.ema_4h_period:
        ema_4h = _ema(closes_4h, cfg.ema_4h_period)
        _set("g_t_ema_stretch_4h_atr", (closes_4h[-1] - ema_4h[-1]) / atr_4h, avail_4h_all)
        if len(ema_4h) >= 1 + cfg.ema_4h_slope_lookback:
            slope4 = ema_4h[-1] - ema_4h[-(1 + cfg.ema_4h_slope_lookback)]
            _set("g_t_ema_slope_4h_atr", slope4 / atr_4h, avail_4h_all)

    # --- 1H G-T & G-V features ---
    perp_1h = [b.perp for b in h1]
    closes_1h = [b.close for b in perp_1h]
    avail_1h_all = max((b.available_ms for b in perp_1h), default=0)

    atr_1h_series: list[Decimal] | None = None
    atr_1h: Decimal | None = None
    if len(h1) >= cfg.atr_1h_period + 1:
        atr_1h_series = _wilder_atr_series(perp_1h, cfg.atr_1h_period)
        if atr_1h_series[-1] > ZERO:
            atr_1h = atr_1h_series[-1]

    ema_1h_series: list[Decimal] | None = None
    if len(h1) >= cfg.ema_1h_period:
        ema_1h_series = _ema(closes_1h, cfg.ema_1h_period)
        if atr_1h is not None:
            _set(
                "g_v_coil_ema_dist_1h_atr",
                abs(closes_1h[-1] - ema_1h_series[-1]) / atr_1h,
                avail_1h_all,
            )
            if len(ema_1h_series) >= 1 + cfg.ema_1h_slope_lookback:
                slope1 = ema_1h_series[-1] - ema_1h_series[-(1 + cfg.ema_1h_slope_lookback)]
                _set("g_t_ema_slope_1h_atr", slope1 / atr_1h, avail_1h_all)

    if len(h1) >= cfg.rv_long_1h_period + 1:
        rv_win = perp_1h[-(cfg.rv_long_1h_period + 1) :]
        rv_avail = max(b.available_ms for b in rv_win)
        rv_short = _realized_vol_float(closes_1h, cfg.rv_short_1h_period)
        rv_long = _realized_vol_float(closes_1h, cfg.rv_long_1h_period)
        if rv_long > 0.0:
            _set("g_v_rv_ratio_1h", rv_short / rv_long, rv_avail)

    bb_series: list[float] | None = None
    if len(h1) >= cfg.bb_1h_period + cfg.bb_rank_1h_window - 1:
        bb_span = cfg.bb_1h_period + cfg.bb_rank_1h_window - 1
        bb_avail = max(b.available_ms for b in perp_1h[-bb_span:])
        bb_series = _bb_width_series(closes_1h, cfg.bb_1h_period)
        bb_rank = _percentile_rank_last(bb_series, cfg.bb_rank_1h_window)
        _set("g_v_bb_width_rank_1h", bb_rank, bb_avail)

    min_1h_comp = max(
        cfg.ema_1h_period,
        cfg.atr_1h_period + 1,
        cfg.rv_long_1h_period + 1,
        cfg.bb_1h_period + cfg.bb_rank_1h_window - 1,
    )
    if (
        len(h1) >= min_1h_comp
        and atr_1h is not None
        and atr_1h_series is not None
        and ema_1h_series is not None
        and bb_series is not None
    ):
        streak = 0
        for idx in range(min_1h_comp - 1, len(h1)):
            atr_k = atr_1h_series[idx - cfg.atr_1h_period]
            if atr_k <= ZERO:
                streak = 0
                continue
            prefix_closes = closes_1h[: idx + 1]
            rv_s = _realized_vol_float(prefix_closes, cfg.rv_short_1h_period)
            rv_l = _realized_vol_float(prefix_closes, cfg.rv_long_1h_period)
            rv_ok = (rv_l > 0.0) and ((rv_s / rv_l) <= cfg.comp_rv_ratio_max)
            bb_r = _percentile_rank_last(
                bb_series[: idx - cfg.bb_1h_period + 2], cfg.bb_rank_1h_window
            )
            ema_k = ema_1h_series[idx - cfg.ema_1h_period + 1]
            near_eq = abs(closes_1h[idx] - ema_k) <= cfg.coil_ema_max_atr_1h * atr_k
            if (rv_ok or bb_r <= cfg.comp_bb_rank_max) and near_eq:
                streak += 1
            else:
                streak = 0
        _set("g_v_comp_streak_1h", float(streak), avail_1h_all)

    # --- 15M G-T & G-V features ---
    perp_15m = [b.perp for b in m15]
    avail_15m_all = max((b.available_ms for b in perp_15m), default=0)

    atr_15m: Decimal | None = None
    if len(m15) >= cfg.atr_15m_period + 1:
        atr_15m_val = _wilder_atr_series(perp_15m, cfg.atr_15m_period)[-1]
        if atr_15m_val > ZERO:
            atr_15m = atr_15m_val
            last_15m = perp_15m[-1]
            _set(
                "g_v_expand_range_15m_atr", (last_15m.high - last_15m.low) / atr_15m, avail_15m_all
            )
            if len(m15) >= cfg.pause_15m_bars:
                pause_slice = perp_15m[-cfg.pause_15m_bars :]
                mean_pause_range = sum((b.high - b.low for b in pause_slice), ZERO) / Decimal(
                    len(pause_slice)
                )
                _set("g_t_pause_range_rel_15m", mean_pause_range / atr_15m, avail_15m_all)

    if len(m15) >= max(cfg.pause_15m_bars, cfg.qvol_15m_median_period):
        qvol_span = max(cfg.pause_15m_bars, cfg.qvol_15m_median_period)
        qvol_avail = max(b.available_ms for b in perp_15m[-qvol_span:])
        med_qvol = _median_decimal(
            [b.quote_volume for b in perp_15m[-cfg.qvol_15m_median_period :]]
        )
        if med_qvol > ZERO:
            mean_pause_qvol = sum(
                (b.quote_volume for b in perp_15m[-cfg.pause_15m_bars :]), ZERO
            ) / Decimal(cfg.pause_15m_bars)
            _set("g_t_pause_qvol_rel_15m", mean_pause_qvol / med_qvol, qvol_avail)

    if len(m15) >= cfg.box_15m_bars and atr_1h is not None:
        box_slice = perp_15m[-cfg.box_15m_bars :]
        box_avail = max(avail_1h_all, max(b.available_ms for b in box_slice))
        box_width = max(b.high for b in box_slice) - min(b.low for b in box_slice)
        _set("g_v_box_width_15m_atr_1h", box_width / atr_1h, box_avail)

    if len(m15) >= cfg.ticket_15m_median_period:
        ticket_slice = perp_15m[-cfg.ticket_15m_median_period :]
        if all(b.trade_count > 0 for b in ticket_slice):
            tickets = [b.quote_volume / Decimal(b.trade_count) for b in ticket_slice]
            med_ticket = _median_decimal(tickets)
            if med_ticket > ZERO:
                ticket_avail = max(b.available_ms for b in ticket_slice)
                _set("g_v_ticket_rel_15m", tickets[-1] / med_ticket, ticket_avail)

    # --- 15M Spot-dependent G-T & G-V features ---
    if m15:
        latest_15m = m15[-1]
        if latest_15m.spot_complete and latest_15m.spot is not None:
            latest_ps_avail = max(latest_15m.perp.available_ms, latest_15m.spot.available_ms)
            curr_basis = _basis_bps(latest_15m.perp.close, latest_15m.spot.close)
            _set("g_t_basis_15m_bps", curr_basis, latest_ps_avail)

            perp_ret = (latest_15m.perp.close - latest_15m.perp.open) / latest_15m.perp.open
            spot_ret = (latest_15m.spot.close - latest_15m.spot.open) / latest_15m.spot.open
            _set(
                "g_v_perp_spot_ret_diff_15m_bps",
                _D_TEN_THOUSAND * (perp_ret - spot_ret),
                latest_ps_avail,
            )

            if len(m15) >= cfg.impulse_15m_bars + cfg.pause_15m_bars:
                impulse_slice = m15[
                    -(cfg.impulse_15m_bars + cfg.pause_15m_bars) : -cfg.pause_15m_bars
                ]
                if all(b.spot_complete and b.spot is not None for b in impulse_slice):
                    imp_basis_mean = sum(
                        (
                            _basis_bps(b.perp.close, b.spot.close)
                            for b in impulse_slice
                            if b.spot is not None
                        ),
                        ZERO,
                    ) / Decimal(len(impulse_slice))
                    imp_avail = max(
                        max(b.perp.available_ms, b.spot.available_ms)
                        for b in impulse_slice
                        if b.spot is not None
                    )
                    _set(
                        "g_t_basis_delta_15m_bps",
                        curr_basis - imp_basis_mean,
                        max(latest_ps_avail, imp_avail),
                    )

    missing_flags = {name: (features[name] is None) for name in H5_FEATURE_NAMES}
    included_avails = [av for av in per_avail.values() if av is not None]
    max_included_avail = max(included_avails) if included_avails else None
    if max_included_avail is not None and (
        max_included_avail > dec_ms
        or max_included_avail >= effective_cutoff
        or max_included_avail >= DEV_CUTOFF_MS
    ):
        raise LookaheadError(
            f"H5 feature_available_ms ({max_included_avail}) violates causal/cutoff bound"
        )

    diagnostics = H5FeatureDiagnostics(
        contract_version=H5_CONTRACT_VERSION,
        g_source_pin=G_SOURCE_PIN_COMMIT,
        bars_input_total=bars_input_total,
        bars_excluded_future_close=excluded_future_close,
        bars_excluded_delayed_available=excluded_delayed_avail,
        bars_excluded_other_asset=excluded_other_asset,
        duplicate_exact_deduped=dup_exact,
        duplicate_conflicting_masked=dup_conflicting,
        nonfinite_or_invalid_perp_masked=invalid_perp,
        nonfinite_or_invalid_spot_masked=invalid_spot,
        gap_resets=resampler.gap_resets,
        completed_5m_contiguous=resampler.contiguous_5m_count,
        completed_15m_contiguous=len(m15),
        completed_1h_contiguous=len(h1),
        completed_4h_contiguous=len(h4),
    )

    return H5FeatureOutput(
        asset=asset,
        decision_ms=dec_ms,
        features=features,
        missing_flags=missing_flags,
        feature_available_ms=max_included_avail,
        per_feature_available_ms=per_avail,
        config_digest=cfg.digest(),
        diagnostics=diagnostics,
    )


def compute_h5_features_for_row(
    row: Mapping[str, Any],
    bars: Sequence[ObservedBar | Mapping[str, Any]],
    *,
    config: H5FeatureConfig | None = None,
) -> H5FeatureOutput:
    """Validate an ``H12-v1`` row mapping and compute H5-A causal features at its decision clock."""
    cfg = config or H5FeatureConfig()
    effective_cutoff = resolve_effective_cutoff_ms(cfg.max_allowed_ms)
    identity = validate_h12_row(row, max_allowed_ms=effective_cutoff)
    return compute_h5_features(identity.asset, identity.decision_ms, bars, config=cfg)


def join_h5_features_to_row(
    row: Mapping[str, Any],
    h5_output: H5FeatureOutput,
    *,
    allow_overwrite: bool = False,
    max_allowed_ms: int | None = None,
) -> dict[str, Any]:
    """Return a NEW ``H12-v1`` row mapping enriched with H5-A features (strictly non-mutating).

    Joins by ``(asset, decision_ms)`` identity without modifying the original row, origin
    population, action feasibility, or any outcome labels present on the mapping.
    Independently validates both ``row`` and ``h5_output`` against the immutable global
    ``DEV_CUTOFF_MS`` and any stricter ``max_allowed_ms``.
    """
    effective_cutoff = resolve_effective_cutoff_ms(max_allowed_ms)
    identity = validate_h12_row(row, max_allowed_ms=effective_cutoff)
    h5_decision_ms, h5_feat_avail_ms = validate_h5_output_bounds(
        h5_output, max_allowed_ms=effective_cutoff
    )
    if identity.asset != h5_output.asset:
        raise ResearchError(
            f"Row join asset mismatch: row.asset={identity.asset!r} != h5.asset={h5_output.asset!r}"
        )
    if identity.decision_ms != h5_decision_ms:
        raise ResearchError(
            f"Row join decision_ms mismatch: row.decision_ms={identity.decision_ms} != "
            f"h5.decision_ms={h5_decision_ms}"
        )

    base_features = dict(row["features"])
    base_missing = dict(row["missing_flags"])
    if not allow_overwrite:
        overlap = sorted(set(base_features).intersection(h5_output.features))
        if overlap:
            raise ResearchError(
                f"H5 feature join key collision with existing row features: {overlap}"
            )

    merged_features = {**base_features, **h5_output.features}
    merged_missing = {**base_missing, **h5_output.missing_flags}
    merged_avail = (
        max(identity.feature_available_ms, h5_feat_avail_ms)
        if h5_feat_avail_ms is not None
        else identity.feature_available_ms
    )
    if merged_avail > identity.decision_ms:
        raise LookaheadError(
            f"Joined feature_available_ms ({merged_avail}) exceeds decision_ms ({identity.decision_ms})"
        )
    if merged_avail >= effective_cutoff or merged_avail >= DEV_CUTOFF_MS:
        raise LookaheadError(
            f"Joined feature_available_ms ({merged_avail}) reaches or exceeds cutoff ({effective_cutoff})"
        )

    new_row: dict[str, Any] = {}
    for key, val in row.items():
        if key == "features":
            new_row["features"] = merged_features
        elif key == "missing_flags":
            new_row["missing_flags"] = merged_missing
        elif key == "feature_available_ms":
            new_row["feature_available_ms"] = merged_avail
        else:
            new_row[key] = copy.deepcopy(val)
    return new_row


def adapt_h12_rows_with_h5(
    rows: Sequence[Mapping[str, Any]],
    bars: Sequence[ObservedBar | Mapping[str, Any]],
    *,
    config: H5FeatureConfig | None = None,
    allow_overwrite: bool = False,
) -> list[dict[str, Any]]:
    """Small reference adapter joining H5-A causal features to a batch of ``H12-v1`` rows.

    Preserves exact row ordering, origin population, and immutability of input rows.
    Caches feature evaluations keyed by ``(asset, decision_ms)`` since H5 features depend
    strictly on market observations available at ``(asset, decision_ms)`` (zero dependence
    on episode holdings, action feasibility, or future outcomes).
    """
    cfg = config or H5FeatureConfig()
    effective_cutoff = resolve_effective_cutoff_ms(cfg.max_allowed_ms)
    cache: dict[tuple[str, int], H5FeatureOutput] = {}
    enriched: list[dict[str, Any]] = []
    for row in rows:
        identity = validate_h12_row(row, max_allowed_ms=effective_cutoff)
        key = (identity.asset, identity.decision_ms)
        if key not in cache:
            cache[key] = compute_h5_features(identity.asset, identity.decision_ms, bars, config=cfg)
        enriched.append(
            join_h5_features_to_row(
                row,
                cache[key],
                allow_overwrite=allow_overwrite,
                max_allowed_ms=effective_cutoff,
            )
        )
    return enriched
