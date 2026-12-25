"""Unified WP3-C evaluation, calendar synchronization, bootstrap, power and ledger layer.

Operates on ``DailyNavSeries`` produced by Track A and Track B without modifying any
WP1/WP2/WP3-A module. Strictly reuses ``v2/ledger.py`` 13-field validation and header.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from math import ceil, expm1, floor, fsum, isfinite, log1p, sqrt
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray

from .._common import (
    DAY,
    ResearchError,
    digest_text,
    domain_digest,
    timestamp,
)
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS
from . import ledger
from .contracts import Pool
from .metrics import _boundaries
from .r21_learner import SCORE_START_MS
from .r21_track_a import DailyNavSeries, EventId, TrackARunResult, Trade
from .r21_track_b import TARGET_VOL, PolicyB, TrackBRunResult

ARCHIVED_M_GLOBAL = 34
ARCHIVED_M_2_0_MIN = 1
ARCHIVED_DISCRETE_EXPLORED = 36
ARCHIVED_CONTINUOUS_EXPLORED = 12
_STANDARD_NORMAL = NormalDist()
_VALID_RECORD_TYPES = frozenset({"EXPLORATION", "PARAM_COMPARE", "FROZEN_VERIFY"})


def excess_loss(returns: ArrayLike, *, b: float = TARGET_VOL) -> NDArray[np.float64]:
    """Return daily excess loss l(r) = max(0, -r - b)."""
    if not (isfinite(b) and b >= 0.0):
        raise ResearchError("Excess-loss threshold b must be finite and nonnegative")
    arr = np.asarray(returns, dtype=np.float64)
    if arr.ndim != 1 or (arr.size and not np.isfinite(arr).all()):
        raise ResearchError("Expected finite 1D daily returns")
    return np.maximum(0.0, -arr - b)


def utility(returns: ArrayLike, *, b: float = TARGET_VOL) -> NDArray[np.float64]:
    """Return Blueprint §5 proposed ranking utility U(r) = r - l(r)."""
    arr = np.asarray(returns, dtype=np.float64)
    return arr - excess_loss(arr, b=b)


def _validate_dates(dates: Sequence[int] | NDArray[np.int64]) -> NDArray[np.int64]:
    arr = np.asarray(dates, dtype=np.int64)
    if arr.ndim != 1 or not arr.size:
        raise ResearchError("Expected non-empty 1D UTC midnight calendar")
    if (arr < 0).any() or (arr >= HOLDOUT_CUTOFF_MS).any() or (arr % DAY != 0).any():
        raise ResearchError("Calendar dates must be UTC midnights before holdout cutoff")
    if arr.size > 1 and (np.diff(arr) <= 0).any():
        raise ResearchError("Calendar dates must be strictly increasing")
    return arr


def _validate_daily_nav_series(name: str, series: DailyNavSeries) -> None:
    dates = series.calendar_dates
    n = len(dates)
    if not n:
        raise ResearchError(f"Empty DailyNavSeries: {name}")
    columns = (
        series.valid_date,
        series.invalid_reason,
        series.open_risk_on_day,
        series.nav_start,
        series.nav_end,
        series.daily_return,
        series.daily_turnover,
        series.fee_cost,
        series.slip_cost,
        series.funding_pnl,
        series.gross_price_pnl,
    )
    if any(len(col) != n for col in columns):
        raise ResearchError(f"Misaligned DailyNavSeries columns: {name}")
    for i, d in enumerate(dates):
        if timestamp(d) % DAY or d >= HOLDOUT_CUTOFF_MS:
            raise ResearchError(f"Invalid UTC midnight in {name}")
        if i > 0 and d - dates[i - 1] != DAY:
            raise ResearchError(f"Non-contiguous DailyNavSeries calendar in {name}")
        if series.valid_date[i]:
            r = series.daily_return[i]
            if r is None or not isinstance(r, Decimal) or not r.is_finite():
                raise ResearchError(f"Valid date has missing or non-finite return in {name}")


def _normalize_series_mapping(
    series: Mapping[str, DailyNavSeries] | Sequence[DailyNavSeries],
) -> tuple[tuple[str, DailyNavSeries], ...]:
    if isinstance(series, Mapping):
        if not series:
            raise ResearchError("At least one DailyNavSeries is required")
        items = tuple((str(k), v) for k, v in series.items())
    else:
        seq = tuple(series)
        if not seq:
            raise ResearchError("At least one DailyNavSeries is required")
        items = tuple((f"series_{i}", v) for i, v in enumerate(seq))
    for name, s in items:
        if not isinstance(s, DailyNavSeries):
            raise ResearchError(f"Expected DailyNavSeries for {name}")
        _validate_daily_nav_series(name, s)
    return items


def _resolve_window(
    items: Sequence[tuple[str, DailyNavSeries]],
    start_ms: int | None,
    end_ms: int | None,
) -> tuple[int, int, tuple[slice, ...]]:
    if start_ms is not None or end_ms is not None:
        if start_ms is None or end_ms is None:
            raise ResearchError("Specify both start_ms and end_ms or neither")
        w_start = timestamp(start_ms)
        w_end = timestamp(end_ms)
        if w_start % DAY or w_end % DAY or not w_start < w_end <= HOLDOUT_CUTOFF_MS:
            raise ResearchError("Invalid declared comparison window")
        slices: list[slice] = []
        for name, s in items:
            s_start = s.calendar_dates[0]
            s_end = s.calendar_dates[-1] + DAY
            if w_start < s_start or w_end > s_end:
                raise ResearchError(f"Series {name} does not cover declared window")
            slices.append(slice((w_start - s_start) // DAY, (w_end - s_start) // DAY))
        return w_start, w_end, tuple(slices)

    w_start = max(s.calendar_dates[0] for _, s in items)
    w_end = min(s.calendar_dates[-1] for _, s in items) + DAY
    if w_start >= w_end:
        raise ResearchError("No overlapping UTC calendar window across series")
    slices = [
        slice((w_start - s.calendar_dates[0]) // DAY, (w_end - s.calendar_dates[0]) // DAY)
        for _, s in items
    ]
    return w_start, w_end, tuple(slices)


def nav_drawdown(
    returns: ArrayLike, dates: Sequence[int] | NDArray[np.int64] | None = None
) -> NDArray[np.float64]:
    """Compute compounded fractional NAV drawdown, restarting across calendar gaps."""
    arr = np.asarray(returns, dtype=np.float64)
    if arr.ndim == 0 or not np.isfinite(arr).all():
        raise ResearchError("Invalid returns for NAV drawdown")
    n = arr.shape[-1]
    if dates is not None:
        d_arr = _validate_dates(dates)
        if len(d_arr) != n:
            raise ResearchError("Drawdown calendar length does not match returns")
        bounds = _boundaries(d_arr)
    else:
        bounds = np.array([0, n], dtype=np.int64)
    result = np.empty_like(arr, dtype=np.float64)
    for left, right in itertools.pairwise(bounds):
        seg = arr[..., left:right]
        wealth = np.cumprod(1.0 + seg, axis=-1)
        peak = np.maximum(1.0, np.maximum.accumulate(wealth, axis=-1))
        dd = np.where(peak > 0.0, 1.0 - wealth / peak, 1.0)
        result[..., left:right] = np.clip(dd, 0.0, 1.0)
    return result


def _compounded_wealth(returns: NDArray[np.float64]) -> float:
    if not returns.size:
        return 0.0
    if (returns > -1.0).all():
        return float(expm1(fsum(log1p(float(x)) for x in returns)))
    w = 1.0
    for x in returns:
        w *= 1.0 + float(x)
    return w - 1.0


@dataclass(frozen=True, slots=True)
class OpenRiskGap:
    """Single invalid date with active open risk detected before intersection."""

    series_name: str
    date_ms: int
    reason: str


@dataclass(frozen=True, slots=True)
class OpenRiskGapReport:
    """Pre-intersection open-risk gap check over a declared comparison window."""

    start_ms: int
    end_ms: int
    gaps: tuple[OpenRiskGap, ...]

    @property
    def is_clean(self) -> bool:
        return len(self.gaps) == 0

    @property
    def has_open_risk_gap(self) -> bool:
        return len(self.gaps) > 0

    @property
    def affected_dates(self) -> tuple[int, ...]:
        return tuple(sorted({g.date_ms for g in self.gaps}))

    @property
    def affected_series(self) -> tuple[str, ...]:
        return tuple(sorted({g.series_name for g in self.gaps}))


def check_open_risk_gaps(
    series: Mapping[str, DailyNavSeries] | Sequence[DailyNavSeries],
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> OpenRiskGapReport:
    """Check ``not valid_date and open_risk_on_day`` across all panels BEFORE intersection."""
    items = _normalize_series_mapping(series)
    w_start, w_end, slices = _resolve_window(items, start_ms, end_ms)
    gaps: list[OpenRiskGap] = []
    for (name, s), sl in zip(items, slices, strict=True):
        for day, ok, active, reason in zip(
            s.calendar_dates[sl],
            s.valid_date[sl],
            s.open_risk_on_day[sl],
            s.invalid_reason[sl],
            strict=True,
        ):
            if not ok and active:
                gaps.append(OpenRiskGap(name, day, reason or "UNSPECIFIED_OPEN_RISK_GAP"))
    return OpenRiskGapReport(w_start, w_end, tuple(gaps))


@dataclass(frozen=True, slots=True)
class SeriesMetrics:
    """Daily NAV summary preserving flat days and gap-restarting drawdown."""

    n_days: int
    n_flat_days: int
    compounded_wealth: float | None
    mean_daily_return: float | None
    max_drawdown: float | None
    mean_excess_loss: float | None
    max_excess_loss: float | None
    excess_loss_days: int
    mean_utility: float | None


def _summarize_series(
    dates: NDArray[np.int64],
    returns: NDArray[np.float64],
    open_risk_flags: Sequence[bool],
    *,
    b: float = TARGET_VOL,
) -> SeriesMetrics:
    n = len(returns)
    if n == 0:
        return SeriesMetrics(0, 0, None, None, None, None, None, 0, None)
    n_flat = sum(1 for active in open_risk_flags if not active)
    mean_r = float(fsum(float(x) for x in returns) / n)
    comp = _compounded_wealth(returns)
    mdd = float(nav_drawdown(returns, dates).max())
    losses = excess_loss(returns, b=b)
    utils = returns - losses
    return SeriesMetrics(
        n_days=n,
        n_flat_days=n_flat,
        compounded_wealth=comp,
        mean_daily_return=mean_r,
        max_drawdown=mdd,
        mean_excess_loss=float(fsum(float(x) for x in losses) / n),
        max_excess_loss=float(losses.max()),
        excess_loss_days=int(np.count_nonzero(losses > 0.0)),
        mean_utility=float(fsum(float(x) for x in utils) / n),
    )


@dataclass(frozen=True, slots=True)
class CommonCalendar:
    """Synchronized paired calendar with pre-intersection open-risk gap audit."""

    start_ms: int
    end_ms: int
    series_names: tuple[str, ...]
    gap_report: OpenRiskGapReport
    valid_for_comparison: bool
    common_dates: tuple[int, ...]
    synchronized_returns: tuple[tuple[str, tuple[float, ...]], ...]
    native_metrics: tuple[tuple[str, SeriesMetrics], ...]
    synchronized_metrics: tuple[tuple[str, SeriesMetrics], ...]
    b_threshold: float = TARGET_VOL

    def returns_for(self, name: str) -> NDArray[np.float64]:
        for key, vals in self.synchronized_returns:
            if key == name:
                return np.asarray(vals, dtype=np.float64)
        raise ResearchError(f"Series not in synchronized calendar: {name}")

    def native_for(self, name: str) -> SeriesMetrics:
        for key, m in self.native_metrics:
            if key == name:
                return m
        raise ResearchError(f"Series not in native metrics: {name}")

    def synchronized_for(self, name: str) -> SeriesMetrics:
        for key, m in self.synchronized_metrics:
            if key == name:
                return m
        raise ResearchError(f"Series not in synchronized metrics: {name}")


def intersect_daily_calendars(
    series: Mapping[str, DailyNavSeries] | Sequence[DailyNavSeries],
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
    b: float = TARGET_VOL,
    allow_open_risk_gaps: bool = False,
) -> CommonCalendar:
    """Intersect valid UTC dates across panels AFTER checking open-risk gaps.

    Never silently splices away an open-risk gap: when ``gap_report.has_open_risk_gap``
    is True and ``allow_open_risk_gaps`` is False, ``valid_for_comparison`` is False and
    synchronized returns remain empty while native metrics and the gap report are preserved.
    """
    if not (isfinite(b) and b >= 0.0):
        raise ResearchError("Threshold b must be finite and nonnegative")
    items = _normalize_series_mapping(series)
    w_start, w_end, slices = _resolve_window(items, start_ms, end_ms)
    gap_report = check_open_risk_gaps(dict(items), start_ms=w_start, end_ms=w_end)

    names = tuple(name for name, _ in items)
    native_list: list[tuple[str, SeriesMetrics]] = []
    for (name, s), sl in zip(items, slices, strict=True):
        d_sub = s.calendar_dates[sl]
        v_sub = s.valid_date[sl]
        r_sub = s.daily_return[sl]
        a_sub = s.open_risk_on_day[sl]
        n_dates = np.array([d for d, ok in zip(d_sub, v_sub, strict=True) if ok], dtype=np.int64)
        n_rets = np.array(
            [float(r) for r, ok in zip(r_sub, v_sub, strict=True) if ok], dtype=np.float64
        )
        n_active = [a for a, ok in zip(a_sub, v_sub, strict=True) if ok]
        native_list.append((name, _summarize_series(n_dates, n_rets, n_active, b=b)))

    if gap_report.has_open_risk_gap and not allow_open_risk_gaps:
        return CommonCalendar(
            start_ms=w_start,
            end_ms=w_end,
            series_names=names,
            gap_report=gap_report,
            valid_for_comparison=False,
            common_dates=(),
            synchronized_returns=(),
            native_metrics=tuple(native_list),
            synchronized_metrics=(),
            b_threshold=b,
        )

    window_dates = np.arange(w_start, w_end, DAY, dtype=np.int64)
    common_mask = np.logical_and.reduce(
        [np.asarray(s.valid_date[sl], dtype=bool) for (_, s), sl in zip(items, slices, strict=True)]
    )
    if not common_mask.any():
        return CommonCalendar(
            start_ms=w_start,
            end_ms=w_end,
            series_names=names,
            gap_report=gap_report,
            valid_for_comparison=False,
            common_dates=(),
            synchronized_returns=(),
            native_metrics=tuple(native_list),
            synchronized_metrics=(),
            b_threshold=b,
        )

    c_dates = window_dates[common_mask]
    sync_returns: list[tuple[str, tuple[float, ...]]] = []
    sync_metrics: list[tuple[str, SeriesMetrics]] = []
    for (name, s), sl in zip(items, slices, strict=True):
        r_sub = s.daily_return[sl]
        a_sub = s.open_risk_on_day[sl]
        r_vec = np.array(
            [float(r) for r, keep in zip(r_sub, common_mask, strict=True) if keep],
            dtype=np.float64,
        )
        a_vec = [a for a, keep in zip(a_sub, common_mask, strict=True) if keep]
        sync_returns.append((name, tuple(map(float, r_vec))))
        sync_metrics.append((name, _summarize_series(c_dates, r_vec, a_vec, b=b)))

    return CommonCalendar(
        start_ms=w_start,
        end_ms=w_end,
        series_names=names,
        gap_report=gap_report,
        valid_for_comparison=gap_report.is_clean,
        common_dates=tuple(int(d) for d in c_dates),
        synchronized_returns=tuple(sync_returns),
        native_metrics=tuple(native_list),
        synchronized_metrics=tuple(sync_metrics),
        b_threshold=b,
    )


@dataclass(frozen=True, slots=True)
class PairedContrast:
    """Oriented paired daily difference series ``d`` where higher is better."""

    name: str
    kind: str
    dates: tuple[int, ...]
    differences: tuple[float, ...]
    null_margin: float
    mean_diff: float
    mean_excess: float
    sample_std: float


def paired_contrast(
    dates: Sequence[int] | NDArray[np.int64],
    candidate_returns: ArrayLike,
    comparator_returns: ArrayLike | None = None,
    *,
    kind: str = "return_diff",
    null_margin: float = 0.0,
    b: float = TARGET_VOL,
    name: str = "",
) -> PairedContrast:
    """Build an oriented higher-is-better paired contrast over synchronized UTC dates.

    Supported ``kind`` values:
    - ``"return_diff"`` / ``"economic_value"`` / ``"incremental_lift"`` / ``"timing"`` /
      ``"give_up"``: ``cand`` (when comparator is None) or ``cand - comp``.
    - ``"excess_loss_reduction"``: ``l(comp) - l(cand)`` (positive = less excess loss).
    - ``"utility_diff"``: ``U(cand) - U(comp)`` (or ``U(cand)`` when comparator is None).
    """
    d_arr = _validate_dates(dates)
    cand = np.asarray(candidate_returns, dtype=np.float64)
    if cand.ndim != 1 or len(cand) != len(d_arr) or not np.isfinite(cand).all():
        raise ResearchError("Candidate returns must be finite 1D aligned to dates")
    if not isfinite(null_margin):
        raise ResearchError("Null margin must be finite")

    comp: NDArray[np.float64] | None = None
    if comparator_returns is not None:
        comp = np.asarray(comparator_returns, dtype=np.float64)
        if comp.ndim != 1 or len(comp) != len(d_arr) or not np.isfinite(comp).all():
            raise ResearchError("Comparator returns must be finite 1D aligned to dates")

    if kind in ("return_diff", "economic_value", "incremental_lift", "timing", "give_up"):
        diff = cand.copy() if comp is None else (cand - comp)
    elif kind == "excess_loss_reduction":
        if comp is None:
            raise ResearchError("excess_loss_reduction requires comparator_returns")
        diff = excess_loss(comp, b=b) - excess_loss(cand, b=b)
    elif kind == "utility_diff":
        u_cand = utility(cand, b=b)
        diff = u_cand if comp is None else (u_cand - utility(comp, b=b))
    else:
        raise ResearchError(f"Unknown paired contrast kind: {kind}")

    n = len(diff)
    mean_d = float(fsum(float(x) for x in diff) / n)
    s_std = float(np.std(diff, ddof=1)) if n >= 2 else 0.0
    return PairedContrast(
        name=name or kind,
        kind=kind,
        dates=tuple(int(t) for t in d_arr),
        differences=tuple(float(x) for x in diff),
        null_margin=float(null_margin),
        mean_diff=mean_d,
        mean_excess=mean_d - float(null_margin),
        sample_std=s_std,
    )


def b_risk_claim_contrasts(
    calendar: CommonCalendar,
    candidate_name: str,
    scaled_parent_name: str,
    unscaled_parent_name: str,
    *,
    loss_reduction_hurdle: float = 0.0,
    give_up_tolerance: float = 0.0,
    b: float = TARGET_VOL,
) -> tuple[PairedContrast, PairedContrast]:
    """Return Blueprint §5 paired Track B risk-utility contrasts (higher is better).

    1. ``l(scaled_parent) - l(candidate)`` with null margin ``loss_reduction_hurdle``.
    2. ``r(candidate) - r(unscaled_parent)`` with null margin ``-give_up_tolerance``.
    """
    if not calendar.valid_for_comparison:
        raise ResearchError("Open-risk gap invalidates paired Track B comparison")
    if not (isfinite(give_up_tolerance) and give_up_tolerance >= 0.0):
        raise ResearchError("Give-up tolerance must be finite and nonnegative")
    cand = calendar.returns_for(candidate_name)
    scaled = calendar.returns_for(scaled_parent_name)
    unscaled = calendar.returns_for(unscaled_parent_name)
    loss_red = paired_contrast(
        calendar.common_dates,
        cand,
        scaled,
        kind="excess_loss_reduction",
        null_margin=loss_reduction_hurdle,
        b=b,
        name=f"{candidate_name}_loss_reduction_vs_{scaled_parent_name}",
    )
    give_up = paired_contrast(
        calendar.common_dates,
        cand,
        unscaled,
        kind="give_up",
        null_margin=-give_up_tolerance,
        b=b,
        name=f"{candidate_name}_return_give_up_vs_{unscaled_parent_name}",
    )
    return loss_red, give_up


@dataclass(frozen=True, slots=True)
class LongRunVariance:
    """Gap-respecting Newey-West/Bartlett long-run variance and effective day count."""

    n_days: int
    sample_var: float
    omega: float
    bandwidth: int
    effective_days: float
    supported: bool
    reason: str = ""


def long_run_variance_omega(
    dates: Sequence[int] | NDArray[np.int64],
    values: ArrayLike,
    *,
    bandwidth: int | None = None,
) -> LongRunVariance:
    """Estimate Newey-West/Bartlett long-run variance Ω without bridging calendar gaps.

    Reports ``effective_days = min(n, n * Var(d) / Ω)`` and fails closed on zero variance
    or degenerate series.
    """
    d_arr = _validate_dates(dates)
    x = np.asarray(values, dtype=np.float64)
    if x.ndim != 1 or len(x) != len(d_arr) or not np.isfinite(x).all():
        raise ResearchError("Values must be finite 1D aligned to dates")
    n = len(x)
    bounds = _boundaries(d_arr)
    max_seg = max(int(right - left) for left, right in itertools.pairwise(bounds))

    if bandwidth is None:
        bw = (
            0
            if n <= 1 or max_seg <= 1
            else min(max_seg - 1, floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))
        )
    else:
        if type(bandwidth) is not int or bandwidth < 0:
            raise ResearchError("Bandwidth must be a nonnegative integer")
        bw = min(bandwidth, max(0, max_seg - 1))

    if n < 2:
        return LongRunVariance(n, 0.0, 0.0, bw, 0.0, False, "INSUFFICIENT_OBSERVATIONS")

    mu = float(fsum(float(v) for v in x) / n)
    u = x - mu
    gamma0 = float(np.dot(u, u) / n)
    if not isfinite(gamma0) or gamma0 <= 0.0:
        return LongRunVariance(n, 0.0, 0.0, bw, 0.0, False, "ZERO_VARIANCE")

    # Accumulate Bartlett quadratic form strictly within each uninterrupted segment.
    omega = gamma0
    for lag in range(1, bw + 1):
        weight = 1.0 - lag / (bw + 1.0)
        cov_sum = 0.0
        for left, right in itertools.pairwise(bounds):
            if right - left > lag:
                cov_sum += float(np.dot(u[left + lag : right], u[left : right - lag]))
        omega += 2.0 * weight * (cov_sum / n)

    if not isfinite(omega) or omega <= 0.0:
        return LongRunVariance(
            n,
            gamma0,
            max(0.0, omega) if isfinite(omega) else 0.0,
            bw,
            0.0,
            False,
            "NONPOSITIVE_OMEGA",
        )

    eff_days = min(float(n), float(n) * gamma0 / omega)
    return LongRunVariance(n, gamma0, float(omega), bw, float(eff_days), True, "")


@dataclass(frozen=True, slots=True)
class DurationEstimate:
    """Blueprint §5 required calendar days from long-run variance Ω and plausible excess."""

    omega: float
    plausible_mean_d: float
    null_margin: float
    excess: float
    alpha_star: float
    power: float
    z_alpha: float
    z_power: float
    calendar_days: float | None
    calendar_days_ceil: int | None
    supported: bool
    reason: str = ""


def required_calendar_days(
    omega: float,
    plausible_mean_d: float,
    *,
    null_margin: float = 0.0,
    alpha_star: float = 0.025,
    power: float = 0.80,
) -> DurationEstimate:
    """Compute Blueprint §5 formula ``Ω * (z_{1-α*} + z_{power})^2 / (plausible_mean_d - h)^2``."""
    if not (
        isfinite(alpha_star)
        and 0.0 < alpha_star < 1.0
        and isfinite(power)
        and 0.0 < power < 1.0
        and isfinite(plausible_mean_d)
        and isfinite(null_margin)
    ):
        raise ResearchError("Invalid alpha_star, power, plausible_mean_d or null_margin")
    z_alpha = _STANDARD_NORMAL.inv_cdf(1.0 - alpha_star)
    z_power = _STANDARD_NORMAL.inv_cdf(power)
    excess = plausible_mean_d - null_margin

    if not isfinite(omega) or omega <= 0.0:
        return DurationEstimate(
            omega=omega,
            plausible_mean_d=plausible_mean_d,
            null_margin=null_margin,
            excess=excess,
            alpha_star=alpha_star,
            power=power,
            z_alpha=z_alpha,
            z_power=z_power,
            calendar_days=None,
            calendar_days_ceil=None,
            supported=False,
            reason="NONPOSITIVE_OMEGA",
        )
    if excess <= 0.0:
        return DurationEstimate(
            omega=omega,
            plausible_mean_d=plausible_mean_d,
            null_margin=null_margin,
            excess=excess,
            alpha_star=alpha_star,
            power=power,
            z_alpha=z_alpha,
            z_power=z_power,
            calendar_days=None,
            calendar_days_ceil=None,
            supported=False,
            reason="NO_POSITIVE_EXCESS",
        )

    days = omega * ((z_alpha + z_power) ** 2) / (excess**2)
    return DurationEstimate(
        omega=omega,
        plausible_mean_d=plausible_mean_d,
        null_margin=null_margin,
        excess=excess,
        alpha_star=alpha_star,
        power=power,
        z_alpha=z_alpha,
        z_power=z_power,
        calendar_days=float(days),
        calendar_days_ceil=ceil(days),
        supported=True,
        reason="",
    )


def _gap_block_indices(
    dates: NDArray[np.int64],
    block_days: int,
    replicates: int,
    *,
    seed: int | None = None,
    batch: int = 64,
):
    """Gap-respecting circular block indices matching ``v2/metrics.py:block_indices``."""
    if block_days <= 0 or replicates <= 0 or batch <= 0 or not len(dates):
        raise ResearchError("Invalid bootstrap dimensions")
    rng = np.random.default_rng((20261212 + block_days) if seed is None else seed)
    boundaries = _boundaries(dates)
    for base in range(0, replicates, batch):
        size = min(batch, replicates - base)
        indices = np.empty((size, len(dates)), dtype=np.int64)
        for left, right in itertools.pairwise(boundaries):
            n = int(right - left)
            starts = rng.integers(n, size=(size, (n + block_days - 1) // block_days, 1))
            blocks = (starts + np.arange(block_days)) % n
            indices[:, left:right] = left + blocks.reshape(size, -1)[:, :n]
        yield indices


def _replicate_block_se(
    x_batch: NDArray[np.float64],
    boundaries: NDArray[np.int64],
    block_days: int,
    means: NDArray[np.float64],
) -> tuple[NDArray[np.float64], int]:
    """Unbiased within-replicate block standard error for studentized block bootstrap."""
    batch, n = x_batch.shape
    sum_sq = np.zeros(batch, dtype=np.float64)
    total_blocks = 0
    for left, right in itertools.pairwise(boundaries):
        seg = x_batch[:, left:right]
        seg_len = int(right - left)
        k_full, rem = divmod(seg_len, block_days)
        if k_full > 0:
            full = seg[:, : k_full * block_days].reshape(batch, k_full, block_days)
            centered = full.sum(axis=2) - block_days * means[:, None]
            sum_sq += np.sum(centered * centered, axis=1)
            total_blocks += k_full
        if rem > 0:
            centered_rem = seg[:, k_full * block_days :].sum(axis=1) - rem * means
            sum_sq += centered_rem * centered_rem
            total_blocks += 1
    if total_blocks < 2:
        return np.zeros(batch, dtype=np.float64), total_blocks
    var_star = (total_blocks / (total_blocks - 1.0)) * sum_sq / (n * n)
    return np.sqrt(np.maximum(0.0, var_star)), total_blocks


@dataclass(frozen=True, slots=True)
class BlockBootstrapBounds:
    """Gap-respecting circular block bootstrap bounds and recentered checks."""

    n_days: int
    block_days: int
    alpha: float
    replicates: int
    point_mean: float
    null_margin: float
    se_hat: float
    lb_percentile: float
    lb_studentized: float | None
    ci_percentile_upper: float
    recentered_null_pvalue_percentile: float
    recentered_null_pvalue_studentized: float | None
    undefined_studentized_frac: float
    studentized_supported: bool
    recentered_mean: float | None = None
    recentered_rejection_rate_percentile: float | None = None
    recentered_rejection_rate_studentized: float | None = None
    doubled: BlockBootstrapBounds | None = None
    studentized_reason: str = ""


def block_bootstrap_bounds(
    dates: Sequence[int] | NDArray[np.int64],
    values: ArrayLike,
    *,
    block_days: int = 14,
    alpha: float = 0.025,
    null_margin: float = 0.0,
    replicates: int = 2_000,
    seed: int | None = None,
    include_doubled: bool = True,
    recenter_mean: float | None = None,
    max_undefined_frac: float | None = None,
) -> BlockBootstrapBounds:
    """Compute gap-respecting circular block bootstrap percentile & studentized lower bounds.

    Optionally recenter the sample to ``recenter_mean`` (e.g., null margin ``h`` or a
    plausible alternative) to evaluate rejection rates, and include doubled block-length
    sensitivity ``2 * block_days``.
    """
    d_arr = _validate_dates(dates)
    x = np.asarray(values, dtype=np.float64)
    if x.ndim != 1 or len(x) != len(d_arr) or not np.isfinite(x).all():
        raise ResearchError("Values must be finite 1D aligned to dates")
    if not (isfinite(alpha) and 0.0 < alpha < 0.5 and isfinite(null_margin)):
        raise ResearchError("Expected 0 < alpha < 0.5 and finite null_margin")
    if recenter_mean is not None and not isfinite(recenter_mean):
        raise ResearchError("recenter_mean must be finite")
    if max_undefined_frac is not None and not (
        isfinite(max_undefined_frac) and 0.0 <= max_undefined_frac < 1.0
    ):
        raise ResearchError("max_undefined_frac must be in [0, 1) when specified")
    if (
        type(block_days) is not int
        or block_days <= 0
        or type(replicates) is not int
        or replicates <= 0
    ):
        raise ResearchError("block_days and replicates must be positive integers")

    n = len(x)
    boundaries = _boundaries(d_arr)
    mu_hat = float(fsum(float(v) for v in x) / n)
    lrv = long_run_variance_omega(d_arr, x, bandwidth=max(0, block_days - 1))
    se_hat = sqrt(lrv.omega / n) if lrv.supported else 0.0

    boot_means_chunks: list[NDArray[np.float64]] = []
    boot_se_chunks: list[NDArray[np.float64]] = []
    boot_t_chunks: list[NDArray[np.float64]] = []
    total_blocks = 0
    for idx in _gap_block_indices(d_arr, block_days, replicates, seed=seed):
        batch_x = x[idx]
        b_means = batch_x.mean(axis=1)
        b_se, total_blocks = _replicate_block_se(batch_x, boundaries, block_days, b_means)
        with np.errstate(divide="ignore", invalid="ignore"):
            b_t = np.where(b_se > 0.0, (b_means - mu_hat) / b_se, np.nan)
        boot_means_chunks.append(b_means)
        boot_se_chunks.append(b_se)
        boot_t_chunks.append(b_t)

    boot_means = np.concatenate(boot_means_chunks)
    boot_se = np.concatenate(boot_se_chunks)
    boot_t = np.concatenate(boot_t_chunks)

    lb_pct = float(np.quantile(boot_means, alpha, method="linear"))
    hi_pct = float(np.quantile(boot_means, 1.0 - alpha, method="linear"))
    pval_pct = float(np.mean((boot_means - mu_hat) >= (mu_hat - null_margin)))

    finite_t = boot_t[np.isfinite(boot_t)]
    undef_frac = float(1.0 - len(finite_t) / len(boot_t))
    undef_exceeded = max_undefined_frac is not None and undef_frac > max_undefined_frac
    stud_ok = bool(se_hat > 0.0 and total_blocks >= 2 and len(finite_t) > 0 and not undef_exceeded)
    if stud_ok:
        stud_reason = ""
    elif not lrv.supported or se_hat <= 0.0:
        stud_reason = lrv.reason or "ZERO_VARIANCE"
    elif total_blocks < 2:
        stud_reason = "INSUFFICIENT_BLOCKS"
    elif not len(finite_t):
        stud_reason = "UNDEFINED_BOOTSTRAP_SE"
    else:
        stud_reason = "EXCESSIVE_UNDEFINED_BOOTSTRAP_SE"

    lb_stud: float | None = None
    pval_stud: float | None = None
    q_stud: float | None = None
    if stud_ok:
        q_stud = float(np.quantile(finite_t, 1.0 - alpha, method="linear"))
        lb_stud = float(mu_hat - q_stud * se_hat)
        obs_t = (mu_hat - null_margin) / se_hat
        pval_stud = float(np.mean(finite_t >= obs_t))

    rec_rej_pct: float | None = None
    rec_rej_stud: float | None = None
    if recenter_mean is not None:
        # Shifted empirical distribution has true mean = recenter_mean.
        shifted_means = boot_means - mu_hat + recenter_mean
        crit_pct = float(np.quantile(boot_means - mu_hat, 1.0 - alpha, method="linear"))
        rec_rej_pct = float(np.mean((shifted_means - null_margin) > crit_pct))
        if stud_ok and q_stud is not None:
            valid_se = boot_se > 0.0
            shifted_t = (shifted_means[valid_se] - null_margin) / boot_se[valid_se]
            rec_rej_stud = float(np.mean(shifted_t > q_stud))

    doubled_res = (
        block_bootstrap_bounds(
            d_arr,
            x,
            block_days=2 * block_days,
            alpha=alpha,
            null_margin=null_margin,
            replicates=replicates,
            seed=None if seed is None else seed + 1_000_003,
            include_doubled=False,
            recenter_mean=recenter_mean,
            max_undefined_frac=max_undefined_frac,
        )
        if include_doubled
        else None
    )

    return BlockBootstrapBounds(
        n_days=n,
        block_days=block_days,
        alpha=alpha,
        replicates=replicates,
        point_mean=mu_hat,
        null_margin=null_margin,
        se_hat=se_hat,
        lb_percentile=lb_pct,
        lb_studentized=lb_stud,
        ci_percentile_upper=hi_pct,
        recentered_null_pvalue_percentile=pval_pct,
        recentered_null_pvalue_studentized=pval_stud,
        undefined_studentized_frac=undef_frac,
        studentized_supported=stud_ok,
        recentered_mean=recenter_mean,
        recentered_rejection_rate_percentile=rec_rej_pct,
        recentered_rejection_rate_studentized=rec_rej_stud,
        doubled=doubled_res,
        studentized_reason=stud_reason,
    )


@dataclass(frozen=True, slots=True)
class SimultaneousContrastBound:
    """Simultaneous and marginal one-sided lower bounds for one contrast."""

    name: str
    point_mean: float
    null_margin: float
    se_hat: float
    estimable: bool
    marginal_lb_studentized: float | None
    simultaneous_lb_studentized: float | None
    marginal_lb_raw: float
    simultaneous_lb_raw: float
    reason: str = ""
    undefined_studentized_frac: float = 0.0


@dataclass(frozen=True, slots=True)
class SimultaneousBlockMaximaResult:
    """Paired block-maxima simultaneous intervals across multiple selectable contrasts."""

    n_days: int
    block_days: int
    alpha: float
    replicates: int
    n_contrasts: int
    n_estimable: int
    critical_value_studentized: float | None
    critical_value_raw: float
    bounds: tuple[SimultaneousContrastBound, ...]
    doubled: SimultaneousBlockMaximaResult | None = None
    joint_undefined_studentized_frac: float = 0.0


def simultaneous_block_maxima(
    contrasts: Sequence[PairedContrast],
    *,
    block_days: int = 14,
    alpha: float = 0.025,
    replicates: int = 2_000,
    seed: int | None = None,
    include_doubled: bool = True,
    max_undefined_frac: float | None = None,
) -> SimultaneousBlockMaximaResult:
    """Compute simultaneous one-sided lower bounds via paired circular block maxima.

    All contrasts share the exact same gap-respecting block draws in each replicate to
    preserve cross-policy dependence. Degenerate zero-variance contrasts are flagged
    ``estimable=False`` rather than poisoning the family critical value.
    """
    seq = tuple(contrasts)
    if not seq:
        raise ResearchError("At least one PairedContrast is required")
    if not (isfinite(alpha) and 0.0 < alpha < 0.5):
        raise ResearchError("Expected 0 < alpha < 0.5")
    if max_undefined_frac is not None and not (
        isfinite(max_undefined_frac) and 0.0 <= max_undefined_frac < 1.0
    ):
        raise ResearchError("max_undefined_frac must be in [0, 1) when specified")
    if (
        type(block_days) is not int
        or block_days <= 0
        or type(replicates) is not int
        or replicates <= 0
    ):
        raise ResearchError("block_days and replicates must be positive integers")

    ref_dates = seq[0].dates
    if any(c.dates != ref_dates for c in seq[1:]):
        raise ResearchError("All contrasts must share the exact same synchronized calendar")
    d_arr = _validate_dates(ref_dates)
    boundaries = _boundaries(d_arr)
    n = len(d_arr)
    k_total = len(seq)

    mat = np.array([c.differences for c in seq], dtype=np.float64)
    mu_hats = np.array([float(fsum(c.differences) / n) for c in seq], dtype=np.float64)
    se_hats = np.zeros(k_total, dtype=np.float64)
    estimable_mask = np.zeros(k_total, dtype=bool)
    reasons = [""] * k_total

    for i in range(k_total):
        lrv = long_run_variance_omega(d_arr, mat[i], bandwidth=max(0, block_days - 1))
        if lrv.supported:
            se_hats[i] = sqrt(lrv.omega / n)
            estimable_mask[i] = True
        else:
            reasons[i] = lrv.reason or "UNSUPPORTED"

    raw_pivots: list[list[NDArray[np.float64]]] = [[] for _ in range(k_total)]
    stud_pivots: list[list[NDArray[np.float64]]] = [[] for _ in range(k_total)]
    total_blocks = 0

    for idx in _gap_block_indices(d_arr, block_days, replicates, seed=seed):
        for i in range(k_total):
            batch_x = mat[i, idx]
            b_means = batch_x.mean(axis=1)
            centered = b_means - mu_hats[i]
            raw_pivots[i].append(centered)
            if estimable_mask[i]:
                b_se, total_blocks = _replicate_block_se(batch_x, boundaries, block_days, b_means)
                with np.errstate(divide="ignore", invalid="ignore"):
                    t_vals = np.where(b_se > 0.0, centered / b_se, np.nan)
                stud_pivots[i].append(t_vals)

    raw_all = np.array([np.concatenate(chunks) for chunks in raw_pivots], dtype=np.float64)
    raw_max = np.max(raw_all, axis=0)
    crit_raw = float(np.quantile(raw_max, 1.0 - alpha, method="linear"))

    undef_fracs = [1.0] * k_total
    stud_estimable_indices = [i for i in range(k_total) if estimable_mask[i] and total_blocks >= 2]
    stud_arrays: dict[int, NDArray[np.float64]] = {}
    for i in stud_estimable_indices:
        arr = np.concatenate(stud_pivots[i])
        finite_count = int(np.count_nonzero(np.isfinite(arr)))
        undef_i = float(1.0 - finite_count / len(arr))
        undef_fracs[i] = undef_i
        if finite_count == 0:
            estimable_mask[i] = False
            reasons[i] = "UNDEFINED_BOOTSTRAP_SE"
        elif max_undefined_frac is not None and undef_i > max_undefined_frac:
            estimable_mask[i] = False
            reasons[i] = "EXCESSIVE_UNDEFINED_BOOTSTRAP_SE"
        else:
            stud_arrays[i] = arr

    active_stud = sorted(stud_arrays.keys())
    crit_stud: float | None = None
    valid_reps: NDArray[np.bool_] | None = None
    joint_undef_frac = 1.0
    if active_stud:
        stacked = np.vstack([stud_arrays[i] for i in active_stud])
        valid_reps = np.isfinite(stacked).all(axis=0)
        joint_undef_frac = float(1.0 - int(np.count_nonzero(valid_reps)) / stacked.shape[1])
        if not valid_reps.any():
            for i in active_stud:
                estimable_mask[i] = False
                reasons[i] = "UNDEFINED_JOINT_BOOTSTRAP_SE"
            active_stud = []
        elif max_undefined_frac is not None and joint_undef_frac > max_undefined_frac:
            for i in active_stud:
                estimable_mask[i] = False
                reasons[i] = "EXCESSIVE_UNDEFINED_BOOTSTRAP_SE"
            active_stud = []
        else:
            max_stud = np.max(stacked[:, valid_reps], axis=0)
            crit_stud = float(np.quantile(max_stud, 1.0 - alpha, method="linear"))
    elif stud_estimable_indices:
        all_stacked = np.vstack([np.concatenate(stud_pivots[i]) for i in stud_estimable_indices])
        all_valid = np.isfinite(all_stacked).all(axis=0)
        joint_undef_frac = float(1.0 - int(np.count_nonzero(all_valid)) / all_stacked.shape[1])

    bound_rows: list[SimultaneousContrastBound] = []
    for i, c in enumerate(seq):
        marg_raw_q = float(np.quantile(raw_all[i], 1.0 - alpha, method="linear"))
        marg_lb_raw = float(mu_hats[i] - marg_raw_q)
        sim_lb_raw = float(mu_hats[i] - crit_raw)
        if i in active_stud and crit_stud is not None and valid_reps is not None:
            finite_i = stud_arrays[i][valid_reps]
            marg_stud_q = float(np.quantile(finite_i, 1.0 - alpha, method="linear"))
            marg_lb_stud: float | None = float(mu_hats[i] - marg_stud_q * se_hats[i])
            sim_lb_stud: float | None = float(mu_hats[i] - crit_stud * se_hats[i])
            ok = True
            reason = ""
        else:
            marg_lb_stud = None
            sim_lb_stud = None
            ok = False
            reason = reasons[i] or ("INSUFFICIENT_BLOCKS" if total_blocks < 2 else "UNSUPPORTED")
        bound_rows.append(
            SimultaneousContrastBound(
                name=c.name,
                point_mean=float(mu_hats[i]),
                null_margin=c.null_margin,
                se_hat=float(se_hats[i]),
                estimable=ok,
                marginal_lb_studentized=marg_lb_stud,
                simultaneous_lb_studentized=sim_lb_stud,
                marginal_lb_raw=marg_lb_raw,
                simultaneous_lb_raw=sim_lb_raw,
                reason=reason,
                undefined_studentized_frac=undef_fracs[i],
            )
        )

    doubled_res = (
        simultaneous_block_maxima(
            seq,
            block_days=2 * block_days,
            alpha=alpha,
            replicates=replicates,
            seed=None if seed is None else seed + 1_000_003,
            include_doubled=False,
            max_undefined_frac=max_undefined_frac,
        )
        if include_doubled
        else None
    )

    return SimultaneousBlockMaximaResult(
        n_days=n,
        block_days=block_days,
        alpha=alpha,
        replicates=replicates,
        n_contrasts=k_total,
        n_estimable=len(active_stud),
        critical_value_studentized=crit_stud,
        critical_value_raw=crit_raw,
        bounds=tuple(bound_rows),
        doubled=doubled_res,
        joint_undefined_studentized_frac=joint_undef_frac,
    )


@dataclass(frozen=True, slots=True)
class QuarterInfluenceRow:
    """In-quarter and leave-one-quarter-out statistics for one UTC quarter."""

    quarter: str
    n_days_in_quarter: int
    in_quarter_mean: float
    in_quarter_sum: float
    n_days_remaining: int
    leave_out_mean: float | None
    influence: float | None
    leave_out_above_margin: bool | None


@dataclass(frozen=True, slots=True)
class LeaveOneQuarterOutResult:
    """Full leave-one-quarter-out influence table on synchronized daily vectors."""

    full_mean: float
    null_margin: float
    total_days: int
    total_quarters: int
    positive_quarters: int
    rows: tuple[QuarterInfluenceRow, ...]
    worst_leave_out_mean: float | None
    most_influential_quarter: str | None
    all_leave_out_above_margin: bool


def _quarter_label(day_ms: int) -> str:
    dt = datetime.fromtimestamp(day_ms // 1000, tz=UTC)
    q = (dt.month - 1) // 3 + 1
    return f"{dt.year}-Q{q}"


def leave_one_quarter_out(
    dates: Sequence[int] | NDArray[np.int64],
    values: ArrayLike,
    *,
    null_margin: float = 0.0,
) -> LeaveOneQuarterOutResult:
    """Compute leave-one-quarter-out influence diagnostics over synchronized UTC days."""
    d_arr = _validate_dates(dates)
    x = np.asarray(values, dtype=np.float64)
    if x.ndim != 1 or len(x) != len(d_arr) or not np.isfinite(x).all():
        raise ResearchError("Values must be finite 1D aligned to dates")
    if not isfinite(null_margin):
        raise ResearchError("null_margin must be finite")

    n = len(x)
    full_sum = fsum(float(v) for v in x)
    full_mean = full_sum / n

    grouped: dict[str, list[float]] = {}
    for day, val in zip(d_arr, x, strict=True):
        label = _quarter_label(int(day))
        grouped.setdefault(label, []).append(float(val))

    rows: list[QuarterInfluenceRow] = []
    for quarter in sorted(grouped.keys()):
        q_vals = grouped[quarter]
        q_n = len(q_vals)
        q_sum = fsum(q_vals)
        q_mean = q_sum / q_n
        rem_n = n - q_n
        if rem_n > 0:
            rem_mean = (full_sum - q_sum) / rem_n
            infl = full_mean - rem_mean
            above = rem_mean > null_margin
        else:
            rem_mean = None
            infl = None
            above = None
        rows.append(
            QuarterInfluenceRow(
                quarter=quarter,
                n_days_in_quarter=q_n,
                in_quarter_mean=q_mean,
                in_quarter_sum=q_sum,
                n_days_remaining=rem_n,
                leave_out_mean=rem_mean,
                influence=infl,
                leave_out_above_margin=above,
            )
        )

    valid_lo = [r for r in rows if r.leave_out_mean is not None and r.influence is not None]
    worst_lo = min((r.leave_out_mean for r in valid_lo), default=None)
    most_infl = (
        max(valid_lo, key=lambda r: (abs(r.influence), r.quarter)).quarter if valid_lo else None
    )
    all_above = bool(valid_lo) and all(bool(r.leave_out_above_margin) for r in valid_lo)
    pos_q = sum(1 for r in rows if r.in_quarter_mean > null_margin)

    return LeaveOneQuarterOutResult(
        full_mean=full_mean,
        null_margin=null_margin,
        total_days=n,
        total_quarters=len(rows),
        positive_quarters=pos_q,
        rows=tuple(rows),
        worst_leave_out_mean=worst_lo,
        most_influential_quarter=most_infl,
        all_leave_out_above_margin=all_above,
    )


@dataclass(frozen=True, slots=True)
class BreakEvenCostResult:
    """Friction cost multiplier at which mean daily net return equals the hurdle."""

    n_days: int
    mean_pre_cost_return: float | None
    mean_cost_drag: float | None
    mean_net_return: float | None
    hurdle: float
    multiplier: float | None
    supported: bool
    reason: str = ""


def break_even_cost_multiplier(
    series: DailyNavSeries,
    *,
    dates: Sequence[int] | None = None,
    hurdle: float = 0.0,
    comparator: DailyNavSeries | None = None,
    scale_comparator_costs: bool = False,
) -> BreakEvenCostResult:
    """Compute the break-even friction multiplier ``m*`` on valid daily NAV observations.

    At multiplier ``m``, candidate daily net return is ``pre_cost - m * cost_drag``.
    When ``comparator`` is provided, solves for ``m*`` where candidate matches comparator
    (plus ``hurdle``), scaling comparator costs as well if ``scale_comparator_costs=True``.
    """
    _validate_daily_nav_series("candidate", series)
    if comparator is not None:
        _validate_daily_nav_series("comparator", comparator)
    if not isfinite(hurdle):
        raise ResearchError("hurdle must be finite")

    date_filter = None if dates is None else {timestamp(int(d)) for d in dates}
    comp_map: dict[int, int] = (
        {d: i for i, d in enumerate(comparator.calendar_dates)} if comparator is not None else {}
    )

    pre_costs: list[float] = []
    drags: list[float] = []
    nets: list[float] = []

    for i, day in enumerate(series.calendar_dates):
        if date_filter is not None and day not in date_filter:
            continue
        if not series.valid_date[i]:
            continue
        nav0 = series.nav_start[i]
        gross = series.gross_price_pnl[i]
        fund = series.funding_pnl[i]
        fee = series.fee_cost[i]
        slip = series.slip_cost[i]
        r_net = series.daily_return[i]
        if (
            nav0 is None
            or nav0 <= 0
            or gross is None
            or fund is None
            or fee is None
            or slip is None
            or r_net is None
        ):
            continue
        c_pre = float((gross + fund) / nav0)
        c_drag = float((fee + slip) / nav0)
        c_net = float(r_net)

        if comparator is not None:
            j = comp_map.get(day)
            if j is None or not comparator.valid_date[j]:
                continue
            p_nav0 = comparator.nav_start[j]
            p_gross = comparator.gross_price_pnl[j]
            p_fund = comparator.funding_pnl[j]
            p_fee = comparator.fee_cost[j]
            p_slip = comparator.slip_cost[j]
            p_net = comparator.daily_return[j]
            if (
                p_nav0 is None
                or p_nav0 <= 0
                or p_gross is None
                or p_fund is None
                or p_fee is None
                or p_slip is None
                or p_net is None
            ):
                continue
            if scale_comparator_costs:
                p_pre = float((p_gross + p_fund) / p_nav0)
                p_drag = float((p_fee + p_slip) / p_nav0)
                pre_costs.append(c_pre - p_pre)
                drags.append(c_drag - p_drag)
                nets.append(c_net - float(p_net))
            else:
                pre_costs.append(c_pre - float(p_net))
                drags.append(c_drag)
                nets.append(c_net - float(p_net))
        else:
            pre_costs.append(c_pre)
            drags.append(c_drag)
            nets.append(c_net)

    n = len(pre_costs)
    if n == 0:
        return BreakEvenCostResult(0, None, None, None, hurdle, None, False, "NO_VALID_DAYS")

    mean_pre = fsum(pre_costs) / n
    mean_drag = fsum(drags) / n
    mean_net = fsum(nets) / n
    if abs(mean_drag) <= 1e-18:
        return BreakEvenCostResult(
            n, mean_pre, mean_drag, mean_net, hurdle, None, False, "ZERO_COST_DRAG"
        )
    mult = (mean_pre - hurdle) / mean_drag
    return BreakEvenCostResult(n, mean_pre, mean_drag, mean_net, hurdle, mult, True, "")


@dataclass(frozen=True, slots=True)
class ScoringReconciliation:
    """Scoring-period Track A reconciliation helper addressing WP3A-NB-01."""

    score_start_ms: int
    shared: tuple[EventId, ...]
    skipped: tuple[EventId, ...]
    blocked: tuple[EventId, ...]
    replacements: tuple[EventId, ...]
    common_complete: tuple[EventId, ...]
    occupied: tuple[tuple[EventId, ...], tuple[EventId, ...]]
    trades: tuple[tuple[Trade, ...], tuple[Trade, ...]]
    daily: tuple[DailyNavSeries, DailyNavSeries]
    excluded_pre_score_decisions: tuple[int, int]


def reconcile_scoring_decisions(
    reference: TrackARunResult,
    alternative: TrackARunResult,
    *,
    score_start_ms: int = SCORE_START_MS,
) -> ScoringReconciliation:
    """Reconcile Track A paths strictly over ``decision_ms >= score_start_ms``.

    Excludes pre-scoring 2022 training-only ``AL`` decisions from ``blocked``,
    ``occupied`` and ``common_complete`` without modifying ``r21_track_a.py``.
    """
    cutoff = timestamp(score_start_ms)
    if cutoff > HOLDOUT_CUTOFF_MS:
        raise ResearchError("score_start_ms exceeds holdout cutoff")
    if (
        reference.rule_hash != alternative.rule_hash
        or reference.symbol != alternative.symbol
        or reference.daily.calendar_dates != alternative.daily.calendar_dates
    ):
        raise ResearchError("Unpaired Track A tapes or calendars")

    ref_dec = tuple(d for d in reference.decisions if d.event_id[2] >= cutoff)
    alt_dec = tuple(d for d in alternative.decisions if d.event_id[2] >= cutoff)
    excluded = (
        len(reference.decisions) - len(ref_dec),
        len(alternative.decisions) - len(alt_dec),
    )

    ref_trades = tuple(t for t in reference.trades if t.event_id[2] >= cutoff)
    alt_trades = tuple(t for t in alternative.trades if t.event_id[2] >= cutoff)
    left = {t.event_id for t in ref_trades}
    right = {t.event_id for t in alt_trades}

    occupied = (
        tuple(d.event_id for d in ref_dec if d.reason in ("OCCUPIED", "PENDING")),
        tuple(d.event_id for d in alt_dec if d.reason in ("OCCUPIED", "PENDING")),
    )
    blocked = tuple(d.event_id for d in alt_dec if not d.eligible)

    common_times = {
        m.decision_ms for m in reference.masks if m.decision_ms >= cutoff and m.common_complete
    }
    common_times.intersection_update(
        m.decision_ms for m in alternative.masks if m.decision_ms >= cutoff and m.common_complete
    )
    ref_ids_in_common = {d.event_id for d in ref_dec if d.event_id[2] in common_times}
    alt_ids_in_common = {d.event_id for d in alt_dec if d.event_id[2] in common_times}
    common = tuple(sorted(ref_ids_in_common | alt_ids_in_common))

    return ScoringReconciliation(
        score_start_ms=cutoff,
        shared=tuple(sorted(left & right)),
        skipped=tuple(sorted(left - right)),
        blocked=blocked,
        replacements=tuple(sorted(right - left)),
        common_complete=common,
        occupied=occupied,
        trades=(ref_trades, alt_trades),
        daily=(reference.daily, alternative.daily),
        excluded_pre_score_decisions=excluded,
    )


def build_r21_ledger_row(
    *,
    seq: int,
    recorded_at_utc: str,
    record_type: str,
    data_pool: Pool | str,
    strategy_id: str,
    variant_id: str,
    spec_hash: str,
    code_commit: str,
    m_delta: int,
    m_after: int,
    result_status: str,
    evidence_path: str,
    note: str = "",
) -> dict[str, Any]:
    """Construct and validate a 13-field ledger row compatible with ``v2/ledger.py``."""
    pool_val = Pool(data_pool).value if isinstance(data_pool, (Pool, str)) else ""
    if record_type not in _VALID_RECORD_TYPES:
        raise ResearchError(f"Invalid ledger record_type: {record_type}")
    if any(type(v) is not int for v in (seq, m_delta, m_after)):
        raise ResearchError("seq, m_delta and m_after must be integers")
    if seq < 1 or m_delta not in (0, 1) or m_after < m_delta:
        raise ResearchError("Invalid ledger seq, m_delta or m_after")
    if record_type != "FROZEN_VERIFY" and m_delta != 0:
        raise ResearchError("Exploration and PARAM_COMPARE rows must never increment M")
    try:
        dt = datetime.fromisoformat(recorded_at_utc)
    except ValueError as exc:
        raise ResearchError("Invalid ISO-8601 UTC timestamp") from exc
    if dt.utcoffset() != timedelta(0):
        raise ResearchError("recorded_at_utc must be UTC")
    digest_text(spec_hash)

    row: dict[str, Any] = {
        "seq": seq,
        "recorded_at_utc": recorded_at_utc,
        "record_type": record_type,
        "data_pool": pool_val,
        "strategy_id": strategy_id,
        "variant_id": variant_id,
        "spec_hash": spec_hash,
        "code_commit": code_commit,
        "m_delta": m_delta,
        "m_after": m_after,
        "result_status": result_status,
        "evidence_path": evidence_path,
        "note": note,
    }
    if tuple(row.keys()) != ledger.FIELDS:
        raise ResearchError("Ledger row does not match exact 13 v2/ledger.py FIELDS")
    if any(
        not isinstance(row[f], str) or (f != "note" and not row[f].strip())
        for f in ledger.FIELDS
        if f not in ("seq", "m_delta", "m_after")
    ):
        raise ResearchError("Non-empty string required for flat ledger fields")
    return row


@dataclass(frozen=True, slots=True)
class LedgerShardValidation:
    """Cross-shard ledger continuity, unique identity and archived M/K verification."""

    shard_count: int
    shard_row_counts: tuple[int, ...]
    shard_digests: tuple[str, ...]
    total_rows: int
    last_seq: int
    m_global_archived: int
    m_2_0_plus: int
    k_ledger_explored: int
    archived_discrete_explored: int
    archived_continuous_explored: int
    counted_identities: tuple[tuple[str, str, str, str], ...]
    chain_digest: str


def _load_shard_rows(
    shard: Path | str | Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    if isinstance(shard, (Path, str)):
        p = Path(shard)
        raw_bytes = p.read_bytes()
        shard_sha = sha256(raw_bytes).hexdigest()
        lines = raw_bytes.decode("utf-8").splitlines()
        if not lines:
            raise ResearchError(f"Empty ledger shard: {p}")
        header = json.loads(lines[0])
        if header != ledger.HEADER:
            raise ResearchError(f"Invalid ledger header in shard: {p}")
        rows = [json.loads(line) for line in lines[1:]]
        return rows, shard_sha
    rows = [dict(r) for r in shard]
    shard_sha = domain_digest("R21_LEDGER_SHARD_ROWS_V1", (ledger.HEADER, rows))
    return rows, shard_sha


def validate_r21_ledger_shards(
    shards: Sequence[Path | str | Sequence[dict[str, Any]]],
    *,
    require_m_2_0_min: int = ARCHIVED_M_2_0_MIN,
    expected_m_global: int = ARCHIVED_M_GLOBAL,
    archived_discrete_explored: int = ARCHIVED_DISCRETE_EXPLORED,
    archived_continuous_explored: int = ARCHIVED_CONTINUOUS_EXPLORED,
) -> LedgerShardValidation:
    """Validate parent/child ledger shards for monotone ``seq``, ``m_after``, unique identities.

    Strictly reuses ``v2/ledger.py`` ``HEADER``, ``FIELDS`` and ``validate`` across the
    concatenated shard chain while verifying preservation of archived ``M_global=34``,
    ``M_2.0 >= 1`` and archived explored search counts (36 discrete + 12 continuous).
    """
    if not shards:
        raise ResearchError("At least one ledger shard is required")
    ref = ledger.HEADER.get("legacy_research_1_0_ref", {})
    if ref.get("m_global") != expected_m_global or ref.get("status") != "ARCHIVED_READ_ONLY":
        raise ResearchError("Archived Research 1.0 M_global reference mismatch")
    if (
        archived_discrete_explored != ARCHIVED_DISCRETE_EXPLORED
        or archived_continuous_explored != ARCHIVED_CONTINUOUS_EXPLORED
    ):
        raise ResearchError(
            "Archived R2.0 explored search counts must remain 36 discrete + 12 continuous"
        )

    all_rows: list[dict[str, Any]] = []
    shard_counts: list[int] = []
    shard_digests: list[str] = []
    prev_seq = 0
    prev_m = 0

    for shard_idx, shard in enumerate(shards):
        rows, shard_sha = _load_shard_rows(shard)
        shard_counts.append(len(rows))
        shard_digests.append(shard_sha)
        if rows:
            first = rows[0]
            if not isinstance(first, dict) or first.keys() != set(ledger.FIELDS):
                raise ResearchError(f"Shard {shard_idx} row does not match 13 ledger fields")
            if first["seq"] != prev_seq + 1:
                raise ResearchError(
                    f"Shard {shard_idx} seq continuity broken: expected {prev_seq + 1}, got {first['seq']}"
                )
            if first["m_after"] != prev_m + first["m_delta"]:
                raise ResearchError(
                    f"Shard {shard_idx} m_after continuity broken: expected {prev_m + first['m_delta']}, got {first['m_after']}"
                )
            prev_seq = rows[-1]["seq"]
            prev_m = rows[-1]["m_after"]
        all_rows.extend(rows)

    # Full chain validation strictly delegates to v2/ledger.py.
    m_total, k_total = ledger.validate(all_rows)
    if m_total < require_m_2_0_min:
        raise ResearchError(
            f"Consumed M_2.0+ count {m_total} is below required minimum {require_m_2_0_min}"
        )

    counted = tuple(
        (r["data_pool"], r["strategy_id"], r["variant_id"], r["spec_hash"])
        for r in all_rows
        if r["m_delta"] == 1
    )
    chain_digest = domain_digest(
        "R21_LEDGER_CHAIN_V1",
        (
            tuple(shard_digests),
            len(all_rows),
            expected_m_global,
            m_total,
            k_total,
            archived_discrete_explored,
            archived_continuous_explored,
        ),
    )

    return LedgerShardValidation(
        shard_count=len(shards),
        shard_row_counts=tuple(shard_counts),
        shard_digests=tuple(shard_digests),
        total_rows=len(all_rows),
        last_seq=prev_seq,
        m_global_archived=expected_m_global,
        m_2_0_plus=m_total,
        k_ledger_explored=k_total,
        archived_discrete_explored=archived_discrete_explored,
        archived_continuous_explored=archived_continuous_explored,
        counted_identities=counted,
        chain_digest=chain_digest,
    )


def append_r21_ledger_shard_row(
    path: Path | str,
    row: dict[str, Any],
    *,
    parent_shards: Sequence[Path | str | Sequence[dict[str, Any]]] = (),
    require_m_2_0_min: int = 0,
) -> tuple[int, int]:
    """Append one 13-field row to a standalone or continuation ledger shard.

    When ``parent_shards`` is empty, delegates directly to ``v2/ledger.py:append``.
    When ``parent_shards`` is non-empty, validates full cross-shard continuity before
    writing using exact ``v2/ledger.py`` header and newline conventions.
    """
    target = Path(path)
    if not parent_shards:
        ref = ledger.HEADER.get("legacy_research_1_0_ref", {})
        if ref.get("m_global") != ARCHIVED_M_GLOBAL or ref.get("status") != "ARCHIVED_READ_ONLY":
            raise ResearchError("Archived Research 1.0 M_global reference mismatch")
        existing_rows = ledger.read(target) if target.exists() else []
        m_total, _ = ledger.validate([*existing_rows, row])
        if m_total < require_m_2_0_min:
            raise ResearchError(
                f"Consumed M_2.0+ count {m_total} is below required minimum {require_m_2_0_min}"
            )
        return ledger.append(target, row)

    exists = target.exists()
    child_rows = _load_shard_rows(target)[0] if exists else []
    validation = validate_r21_ledger_shards(
        [*parent_shards, [*child_rows, row]], require_m_2_0_min=require_m_2_0_min
    )
    if exists:
        with target.open("rb") as stream:
            stream.seek(-1, 2)
            if stream.read(1) != b"\n":
                raise ResearchError("Incomplete ledger line")
    with target.open("a" if exists else "x", encoding="utf-8", newline="\n") as stream:
        if not exists:
            stream.write(json.dumps(ledger.HEADER) + "\n")
        stream.write(json.dumps(row) + "\n")
    return validation.m_2_0_plus, validation.k_ledger_explored


@dataclass(frozen=True, slots=True)
class R21EvidenceManifest:
    """Deterministic domain-separated manifest binding all R2.1 evidence artifacts."""

    schema: str
    study: str
    code_commit: str
    evidence_path: str
    parent_shard_digests: tuple[tuple[str, str], ...]
    input_pins: tuple[tuple[str, str], ...]
    policy_hashes: tuple[tuple[str, str], ...]
    opportunity_set_digest: str | None
    fold_fit_digests: tuple[tuple[str, tuple[str, ...]], ...]
    scenarios: tuple[str, ...]
    attempt_hashes: tuple[tuple[str, str], ...]
    m_global_archived: int
    m_2_0_min: int
    archived_discrete_explored: int
    archived_continuous_explored: int
    manifest_digest: str


def _sorted_digest_pairs(mapping: Mapping[str, str], label: str) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for k, v in mapping.items():
        if not isinstance(k, str) or not k.strip():
            raise ResearchError(f"Empty key in {label}")
        digest_text(v)
        pairs.append((k, v))
    return tuple(sorted(pairs))


def _fold_summary_digest(
    policy_key: str,
    folds: Sequence[Any],
    bl_models: Sequence[Any] = (),
) -> tuple[str, ...]:
    out: list[str] = []
    for i, f in enumerate(folds):
        bl_hash = bl_models[i].bl_model_hash if i < len(bl_models) else None
        out.append(
            domain_digest(
                "R21_FOLD_BINDING_V1",
                (
                    policy_key,
                    f.fit_ms,
                    f.end_ms,
                    f.training_cutoff_ms,
                    f.n_raw,
                    f.n_mature,
                    f.disjoint_episodes,
                    f.kept_features,
                    f.dropped_constants,
                    f.status.value,
                    f.model_hash,
                    bl_hash,
                ),
            )
        )
    return tuple(out)


def build_r21_manifest(
    *,
    study: str,
    code_commit: str,
    evidence_path: str,
    parent_shard_digests: Mapping[str, str] | None = None,
    input_pins: Mapping[str, str] | None = None,
    policy_hashes: Mapping[str, str] | None = None,
    opportunity_set_digest: str | None = None,
    fold_fit_digests: Mapping[str, Sequence[str]] | None = None,
    scenarios: Sequence[str] = (),
    attempt_hashes: Mapping[str, str] | None = None,
    track_a_runs: Sequence[TrackARunResult] = (),
    track_b_runs: Sequence[TrackBRunResult] = (),
    m_global_archived: int = ARCHIVED_M_GLOBAL,
    m_2_0_min: int = ARCHIVED_M_2_0_MIN,
    archived_discrete_explored: int = ARCHIVED_DISCRETE_EXPLORED,
    archived_continuous_explored: int = ARCHIVED_CONTINUOUS_EXPLORED,
) -> R21EvidenceManifest:
    """Build a deterministic ``domain_digest`` manifest for R2.1 Track A / Track B runs."""
    if not study.strip() or not code_commit.strip() or not evidence_path.strip():
        raise ResearchError("study, code_commit and evidence_path must be non-empty")
    if (
        m_global_archived != ARCHIVED_M_GLOBAL
        or m_2_0_min < ARCHIVED_M_2_0_MIN
        or archived_discrete_explored != ARCHIVED_DISCRETE_EXPLORED
        or archived_continuous_explored != ARCHIVED_CONTINUOUS_EXPLORED
    ):
        raise ResearchError("Manifest violates archived M/K preservation bounds")

    parent_pairs = _sorted_digest_pairs(parent_shard_digests or {}, "parent_shard_digests")
    pin_pairs = _sorted_digest_pairs(input_pins or {}, "input_pins")
    pol_map: dict[str, str] = dict(policy_hashes or {})
    fold_map: dict[str, tuple[str, ...]] = {
        k: tuple(digest_text(d) for d in v) for k, v in (fold_fit_digests or {}).items()
    }
    scen_set: set[str] = {str(s) for s in scenarios}
    att_map: dict[str, str] = dict(attempt_hashes or {})
    opp_tokens: list[tuple] = []

    for run in track_a_runs:
        diag_tag = ":diag" if run.diagnostic_only else ""
        key = f"A:{run.symbol}:{run.arm.value}:{run.scenario.value}{diag_tag}"
        if key in att_map or f"{key}:rule" in pol_map or f"{key}:config" in pol_map:
            raise ResearchError(f"Duplicate Track A run key in manifest: {key}")
        pol_map[f"{key}:rule"] = run.rule_hash
        pol_map[f"{key}:config"] = run.config_hash
        scen_set.add(run.scenario.value)
        if run.folds:
            fold_map[key] = _fold_summary_digest(key, run.folds)
        att_map[key] = domain_digest(
            "R21_ATTEMPT_V1",
            (key, run.rule_hash, run.config_hash, run.status, run.daily.calendar_dates),
        )
        opp_tokens.append((key, tuple(d.event_id for d in run.decisions)))

    for run in track_b_runs:
        band_tag = "band" if run.band_enabled else "noband"
        if run.policy == PolicyB.SCALED_PARENT:
            cand_pol = run.candidate_policy.value if run.candidate_policy is not None else "UNKNOWN"
            par_pol = run.parent_policy.value if run.parent_policy is not None else "UNKNOWN"
            cand_cfg = run.candidate_config_hash or run.config_hash
            par_cfg = run.parent_config_hash or run.config_hash
            comp_tag = f"[{cand_pol}->{par_pol}:{cand_cfg[:12]}:{par_cfg[:12]}]"
            key = f"B:{run.symbol}:{run.policy.value}{comp_tag}:{run.scenario.value}:{band_tag}"
        else:
            key = f"B:{run.symbol}:{run.policy.value}:{run.scenario.value}:{band_tag}"
        if key in att_map or f"{key}:rule" in pol_map or f"{key}:config" in pol_map:
            raise ResearchError(f"Duplicate Track B run key in manifest: {key}")
        pol_map[f"{key}:rule"] = run.rule_hash
        pol_map[f"{key}:config"] = run.config_hash
        scen_set.add(run.scenario.value)
        if run.folds:
            fold_map[key] = _fold_summary_digest(key, run.folds, run.bl_models)
        att_map[key] = domain_digest(
            "R21_ATTEMPT_V1",
            (
                key,
                run.rule_hash,
                run.config_hash,
                run.status,
                run.daily.calendar_dates,
                run.candidate_config_hash,
                run.parent_config_hash,
                run.base_config_hash,
            ),
        )
        opp_tokens.append((key, run.daily.calendar_dates))

    pol_pairs = _sorted_digest_pairs(pol_map, "policy_hashes")
    att_pairs = _sorted_digest_pairs(att_map, "attempt_hashes")
    fold_pairs = tuple(sorted(fold_map.items()))
    scen_tuple = tuple(sorted(scen_set))

    if opportunity_set_digest is not None:
        opp_digest: str | None = digest_text(opportunity_set_digest)
    elif opp_tokens:
        opp_digest = domain_digest("R21_OPPORTUNITY_SET_V1", tuple(sorted(opp_tokens)))
    else:
        opp_digest = None

    schema = "R21_EVIDENCE_MANIFEST_V1"
    manifest_digest = domain_digest(
        schema,
        (
            study,
            code_commit,
            evidence_path,
            parent_pairs,
            pin_pairs,
            pol_pairs,
            opp_digest,
            fold_pairs,
            scen_tuple,
            att_pairs,
            m_global_archived,
            m_2_0_min,
            archived_discrete_explored,
            archived_continuous_explored,
        ),
    )

    return R21EvidenceManifest(
        schema=schema,
        study=study,
        code_commit=code_commit,
        evidence_path=evidence_path,
        parent_shard_digests=parent_pairs,
        input_pins=pin_pairs,
        policy_hashes=pol_pairs,
        opportunity_set_digest=opp_digest,
        fold_fit_digests=fold_pairs,
        scenarios=scen_tuple,
        attempt_hashes=att_pairs,
        m_global_archived=m_global_archived,
        m_2_0_min=m_2_0_min,
        archived_discrete_explored=archived_discrete_explored,
        archived_continuous_explored=archived_continuous_explored,
        manifest_digest=manifest_digest,
    )
