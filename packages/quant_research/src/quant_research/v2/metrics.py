"""Daily statistics and synchronized resampling, independent of any entry model."""

import itertools
import statistics
from dataclasses import dataclass
from math import fsum

import numpy as np

from .._common import DAY, HOUR, SYMBOLS, ResearchError
from ..ml_research.empirical.evaluation import compute_psr_and_dsr
from ..ml_research.empirical.replay import build_daily_mtm_panel
from .contracts import DailyPanel, GateResult, RiskBasis


def build_daily_panel(trades, series, *, start_ms, end_ms, coverage=(), risk_basis=RiskBasis.UNIT):
    raw = build_daily_mtm_panel(trades, series, start_ms=start_ms, end_ms=end_ms)
    gaps = {t // DAY * DAY for report in coverage for t in report.missing_opens}
    valid = tuple(day not in gaps for day in raw.day_start_ms)
    return DailyPanel(
        raw.day_start_ms,
        valid,
        tuple(map(float, raw.daily_mtm_r)),
        raw.active_exposure,
        tuple("" if ok else "MISSING_5M" for ok in valid),
        risk_basis,
    )


def _comparison_window(panels):
    if not panels:
        raise ResearchError("No daily panels")
    first = max(p.calendar_date[0] for p in panels)
    end = min(p.calendar_date[-1] for p in panels) + DAY
    if first >= end:
        raise ResearchError("No common valid dates")
    slices = [
        slice((first - p.calendar_date[0]) // DAY, (end - p.calendar_date[0]) // DAY)
        for p in panels
    ]
    return np.arange(first, end, DAY, dtype=np.int64), slices


def has_open_position_gap(*panels):
    """Check exposure before intersecting valid dates, within the shared window only."""
    _, slices = _comparison_window(panels)
    return any(
        not valid and active
        for p, s in zip(panels, slices)
        for valid, active in zip(p.valid_date[s], p.active_exposure[s])
    )


def common_calendar(*panels):
    """Return D_G and a synchronized matrix with one row per panel."""
    dates, slices = _comparison_window(panels)
    valid = np.logical_and.reduce([p.valid_date[s] for p, s in zip(panels, slices)])
    if not valid.any():
        raise ResearchError("No common valid dates")
    return dates[valid], np.array([p.daily_net_r[s] for p, s in zip(panels, slices)], float)[
        :, valid
    ]


def _boundaries(dates):
    return np.r_[0, np.flatnonzero(np.diff(dates) != DAY) + 1, len(dates)]


def _drawdown(x, dates=None):
    """Restart both equity and its peak after each gap, including in bootstrap batches."""
    x = np.asarray(x)
    if dates is not None and len(dates) != x.shape[-1]:
        raise ResearchError("Drawdown calendar does not match returns")
    result = np.empty_like(x, dtype=float)
    boundaries = (0, x.shape[-1]) if dates is None else _boundaries(dates)
    for left, right in itertools.pairwise(boundaries):
        eq = np.cumsum(x[..., left:right], axis=-1)
        result[..., left:right] = np.maximum(0, np.maximum.accumulate(eq, axis=-1)) - eq
    return result


def _calmar(mean, mdd):
    # A profitable monotone path dominates any finite Calmar. Flat paths score zero.
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(mean == 0, 0, 365 * mean / mdd)


def daily_statistics(panel: DailyPanel, *, k_explore=0, m=1, cross_trial_sr_std=None):
    dates, (x,) = common_calendar(panel)
    if k_explore < 0 or m < 0:
        raise ResearchError("Invalid trial count")
    stats = compute_psr_and_dsr(
        x,
        m_primary=max(1, m),
        m_conservative=max(1, m + k_explore),
        cross_trial_sr_std=cross_trial_sr_std,
    )
    if m <= 1:
        stats["dsr_primary"] = stats["psr_vs_zero"]
    if m + k_explore <= 1:
        stats["dsr_conservative"] = stats["psr_vs_zero"]
    mean, mdd = x.mean(), _drawdown(x, dates).max()
    return dict(stats, mean=float(mean), mdd_r=float(mdd), calmar_r=float(_calmar(mean, mdd)))


def block_indices(dates, block_days, replicates=10_000, batch=64):
    """Circular within each uninterrupted segment. Keep its exact number of dates."""
    if block_days <= 0 or replicates <= 0 or batch <= 0 or not len(dates):
        raise ResearchError("Invalid bootstrap dimensions")
    rng = np.random.default_rng(20261212 + block_days)
    boundaries = _boundaries(dates)
    for base in range(0, replicates, batch):
        size = min(batch, replicates - base)
        indices = np.empty((size, len(dates)), dtype=np.int64)
        for left, right in itertools.pairwise(boundaries):
            n = right - left
            starts = rng.integers(n, size=(size, (n + block_days - 1) // block_days, 1))
            blocks = (starts + np.arange(block_days)) % n
            indices[:, left:right] = left + blocks.reshape(size, -1)[:, :n]
        yield indices


def _interval(samples):
    levels = np.array([0.10, 0.90, 0.025, 0.975])
    if np.isfinite(samples).all():
        bounds = np.quantile(samples, levels, method="linear")
    else:
        # Same linear ranks, avoiding inf - inf for undefined lower-tail replicates.
        ranks = levels * (len(samples) - 1)
        bounds = np.interp(ranks, np.arange(len(samples)), np.sort(samples))
    return dict(zip(("lb80", "ci80_hi", "ci95_lo", "ci95_hi"), map(float, bounds)))


def bootstrap(
    panel: DailyPanel, *, paired=None, contribution=None, block_days=14, replicates=10_000
):
    """Lower endpoints of central 80% intervals on synchronized daily samples."""
    panels = [panel]
    if paired is not None:
        panels.append(paired)
    if contribution is not None:
        panels.append(contribution)
    dates, values = common_calendar(*panels)
    samples = _bootstrap(
        dates, values, block_days, replicates, paired is not None, contribution is not None
    )
    return {key: _interval(values)["lb80"] for key, values in samples.items()}


def _bootstrap(dates, values, block, reps, paired=False, contribution=False):
    if contribution:
        drawdown_days = _drawdown(values[0], dates) > 0
    samples = []
    for idx in block_indices(dates, block, reps):
        x = values[0, idx]
        means = x.mean(axis=1)
        row = {"mean": means}
        if paired:
            y = values[1, idx]
            dd_x = _drawdown(x, dates).max(axis=1)
            dd_y = _drawdown(y, dates).max(axis=1)
            cx, cy = _calmar(means, dd_x), _calmar(y.mean(axis=1), dd_y)
            row["mdd_delta"] = dd_y - dd_x
            row["calmar_delta"] = np.subtract(cy, cx, out=np.zeros_like(cx), where=cy != cx)
        if contribution:
            mask = drawdown_days[idx]
            count = mask.sum(axis=1)
            row["contribution"] = np.divide(
                (values[-1, idx] * mask).sum(axis=1),
                count,
                out=np.full(len(idx), -np.inf),
                where=count > 0,
            )
        samples.append(row)
    return {key: np.concatenate([sample[key] for sample in samples]) for key in samples[0]}


def anchored_clusters(trades, hours=48):
    groups = []
    for trade in sorted(trades, key=lambda t: (t.entry_open_ms, t.symbol, t.event_id)):
        if not groups or trade.entry_open_ms >= groups[-1][0].entry_open_ms + hours * HOUR:
            groups.append([])
        groups[-1].append(trade)
    return tuple(map(tuple, groups))


def _mean(rows):
    # Avoid rounding the sum before division at exact expectancy thresholds.
    return statistics.mean(t.net_r for t in rows) if rows else float("-inf")


@dataclass(frozen=True, slots=True)
class TradeDiagnostics:
    mean_r: float
    clusters: int
    clusters_72h: int
    clusters_120h: int
    cl2wo: float
    l2wo: float
    loso: bool
    symbols: frozenset[str]
    cluster_anchor_days: tuple[int, ...] = ()
    cluster_net_r: tuple[float, ...] = ()
    cluster_counts: tuple[int, ...] = ()


def trade_diagnostics(trades, *, f6=False):
    groups = anchored_clusters(trades)
    ordered = sorted(groups, key=lambda g: (-fsum(t.net_r for t in g), g[0].entry_open_ms))
    remaining = [t for group in ordered[2:] for t in group]
    if f6:
        loso = all(_mean([t for t in trades if t.symbol == s]) > 0 for s in SYMBOLS[1:])
    else:
        loso = sum(_mean([t for t in trades if t.symbol != s]) > 0 for s in SYMBOLS) >= 2
    return TradeDiagnostics(
        _mean(trades),
        len(groups),
        len(anchored_clusters(trades, 72)),
        len(anchored_clusters(trades, 120)),
        _mean(remaining),
        _mean(sorted(trades, key=lambda t: t.net_r)[:-2]),
        loso,
        frozenset(t.symbol for t in trades),
        tuple(g[0].entry_open_ms // DAY * DAY for g in groups),
        tuple(fsum(t.net_r for t in g) for g in groups),
        tuple(len(g) for g in groups),
    )


def _cluster_days(dates, discrete):
    """Assign whole clusters to anchor days, rejecting missing or excluded anchors."""
    anchors = discrete.cluster_anchor_days
    columns = (anchors, discrete.cluster_net_r, discrete.cluster_counts)
    if not anchors or any(len(column) != discrete.clusters for column in columns):
        return None
    if (
        any(count <= 0 for count in discrete.cluster_counts)
        or not np.isfinite(discrete.cluster_net_r).all()
    ):
        return None
    slots = dates.searchsorted(anchors)
    if (slots >= len(dates)).any() or not np.array_equal(dates[slots], anchors):
        return None
    totals = np.zeros(len(dates))
    counts = np.zeros(len(dates), dtype=np.int64)
    np.add.at(totals, slots, discrete.cluster_net_r)
    np.add.at(counts, slots, discrete.cluster_counts)
    return totals, counts


def _cluster_bootstrap(dates, totals, counts, block, replicates):
    ratios = []
    undefined = 0
    for idx in block_indices(dates, block, replicates):
        n = counts[idx].sum(axis=1)
        undefined += np.count_nonzero(n == 0)
        ratios.append(
            np.divide(totals[idx].sum(axis=1), n, out=np.full(len(n), -np.inf), where=n > 0)
        )
    return {**_interval(np.concatenate(ratios)), "undefined_frac": undefined / replicates}


def cluster_floor(track, frequency):
    if frequency not in ("1h", "4h", "1d"):
        raise ResearchError("Unknown frequency")
    return {"A": (80, 50), "B": (60, 45), "L2": (30, 15)}[track][frequency != "1h"]


def evaluate_gates(
    s1: DailyPanel,
    *,
    track="PANEL",
    frequency="1h",
    s2=None,
    s5=None,
    discrete: TradeDiagnostics | None = None,
    primary=None,
    paired=None,
    contribution=None,
    mu_l1=None,
    unchanged=False,
    k_explore=0,
    regime_positivity=None,
    perturbation=None,
    replicates=10_000,
):
    """Panel-only diagnostics by default. Qualification requires the discrete layer."""
    if track == "PANEL":
        stats = daily_statistics(s1, k_explore=k_explore)
        dates, values = common_calendar(s1)
        for block in (14, 7, 28):
            means = _bootstrap(dates, values, block, replicates)["mean"]
            stats.update({f"{key}_{block}": v for key, v in _interval(means).items()})
        return GateResult(track, s1.risk_basis, (), tuple(stats.items()))
    standalone = {"A": (s1, s2, s5), "B": (s1, s2), "L2": (s1,)}[track]
    portfolio = (primary, paired, contribution) if track == "B" else ()
    if (
        discrete is None
        or any(p is None or p.risk_basis != RiskBasis.UNIT for p in standalone)
        or any(p is None or p.risk_basis != RiskBasis.PORTFOLIO for p in portfolio)
    ):
        raise ResearchError("Missing qualification inputs or wrong risk basis")
    if has_open_position_gap(*standalone, *portfolio):
        return GateResult(
            track,
            s1.risk_basis,
            (("open_position_gap_free", False),),
            (("inconclusive_open_position_gap", 1.0),),
            RiskBasis.PORTFOLIO if portfolio else None,
        )
    dates, values = common_calendar(*standalone, *portfolio)
    x = values[0]
    mdd = float(_drawdown(x, dates).max())
    checks = {
        "open_position_gap_free": True,
        "clusters": discrete.clusters >= cluster_floor(track, frequency),
    }
    stats = {
        "trade_mean_r": discrete.mean_r,
        "daily_mean_r": fsum(x) / len(x),
        "mdd_r": mdd,
        "clusters_48h": discrete.clusters,
        "clusters_72h": discrete.clusters_72h,
        "clusters_120h": discrete.clusters_120h,
        "cl2wo": discrete.cl2wo,
        "l2wo": discrete.l2wo,
        "regime_positivity": regime_positivity,
        "perturbation": perturbation,
    }
    if track == "L2":
        if mu_l1 is None or not np.isfinite(mu_l1):
            raise ResearchError("Missing L1 reference")
        checks.update(
            link_only=discrete.symbols == {"LINKUSDT"},
            s1=discrete.mean_r >= max(0.01, 0.30 * mu_l1),
            unchanged=unchanged is True,
        )
    elif track == "A":
        cluster_days = _cluster_days(dates, discrete)
        checks["cluster_calendar_valid"] = cluster_days is not None
        if cluster_days is not None:
            for block in (14, 7, 28):
                bounds = _cluster_bootstrap(dates, *cluster_days, block, replicates)
                stats.update({f"{key}_{block}": v for key, v in bounds.items()})
        checks.update(
            s1=discrete.mean_r >= 0.05,
            s2=values[1].mean() > 0,
            s5=values[2].mean() > 0,
            cl2wo=discrete.cl2wo > 0,
            loso=discrete.loso,
            mdd=mdd <= 20,
            bootstrap=cluster_days is not None
            and stats["undefined_frac_14"] <= 0.01
            and stats["lb80_14"] > 0,
        )
    else:
        p, pb, b = values[2:]
        corr = float(np.corrcoef(p, x)[0, 1]) if p.std() and x.std() else float("nan")
        dd = _drawdown(p, dates)
        mask = dd > 0
        starts = np.r_[True, (np.diff(dates) != DAY) | ~mask[:-1]]
        executed = float(b[mask].mean()) if mask.any() else float("-inf")
        cp = float(_calmar(p.mean(), dd.max()))
        cpb = float(_calmar(pb.mean(), _drawdown(pb, dates).max()))
        stats.update(
            drawdown_days=int(mask.sum()),
            drawdown_episodes=int((starts & mask).sum()),
            corr=corr,
            contribution=executed,
            calmar_p=cp,
            calmar_pb=cpb,
            # Incremental occupied return on the primary's underwater dates.
            delta_dd_contribution=float((pb[mask] - p[mask]).mean()) if mask.any() else None,
        )
        for block in (14, 7, 28):
            samples = _bootstrap(dates, values[2:], block, replicates, True, True)
            for key, series in samples.items():
                stats.update({f"{key}_{ci}_{block}": v for ci, v in _interval(series).items()})
        checks.update(
            s1=discrete.mean_r > 0,
            s2=values[1].mean() > 0,
            mdd=mdd <= 15,
            corr=corr < 0.30,
            contribution=executed > 0,
            bootstrap=stats["contribution_lb80_14"] > 0,
            calmar=cpb > cp,
        )
    return GateResult(
        track,
        s1.risk_basis,
        tuple((k, bool(v)) for k, v in checks.items()),
        tuple(stats.items()),
        RiskBasis.PORTFOLIO if portfolio else None,
    )
