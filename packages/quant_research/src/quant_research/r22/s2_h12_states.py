"""H12-v1. Completed ETH bars only. Resolution fields are never policy inputs."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
from math import isfinite
from statistics import median
from types import MappingProxyType

from .._common import CONTEXT, FUNDING_WIDTH, ZERO, D, ResearchError, exact, timestamp
from .market import DEV_CUTOFF_MS
from .replay_adapter import BarObservationContext
from .s2_bar_studies import ETH_RECOVERY_STUDY_SPEC, EthRecoveryConfig, _BlockBar, _EthPendingSetup

SCHEMA = "H12-v1"
BAR = 300_000
PERP = (
    "direction",
    "perp_recovery",
    "stop_distance",
    "trend",
    "pullback",
    "volatility",
    "liquidity",
    "funding_hours",
)
SPOT = ("spot_acceptance", "spot_participation")


@dataclass(frozen=True, slots=True)
class State:
    asset: str
    mechanism_id: str
    episode_id: str
    episode_group: str
    origin_ms: int
    decision_ms: int
    feature_available_ms: int
    features: Mapping[str, float | None]
    missing_flags: Mapping[str, bool]

    def __post_init__(self):
        if self.asset != "ETHUSDT" or not all(
            isinstance(v, str) and v.strip()
            for v in (self.mechanism_id, self.episode_id, self.episode_group)
        ):
            raise ResearchError("Invalid H12 identity")
        if not (
            timestamp(self.origin_ms) <= timestamp(self.decision_ms) < DEV_CUTOFF_MS
            and timestamp(self.feature_available_ms) <= self.decision_ms
        ):
            raise ResearchError("Invalid H12 availability")
        if self.features.keys() != self.missing_flags.keys():
            raise ResearchError("Missing flag mismatch")
        for name, value in self.features.items():
            if (
                not isinstance(name, str)
                or not name.strip()
                or (value is not None and (type(value) is not float or not isfinite(value)))
                or self.missing_flags[name] is not (value is None)
            ):
                raise ResearchError("Invalid H12 feature")
        for name in ("features", "missing_flags"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))

    def extend(self, features, missing_flags, available_ms):
        """Merge a separately audited namespace without permitting anchor replacement."""
        if (
            features.keys() != missing_flags.keys()
            or features.keys() & self.features.keys()
            or any(
                not isinstance(k, str) or not all(k.split(".")) or "." not in k for k in features
            )
        ):
            raise ResearchError("Expected new namespaced features")
        return replace(
            self,
            features={**self.features, **features},
            missing_flags={**self.missing_flags, **missing_flags},
            feature_available_ms=max(self.feature_available_ms, timestamp(available_ms)),
        )


@dataclass(frozen=True, slots=True)
class Episode:
    episode_id: str
    episode_group: str
    origin_ms: int
    side: int
    perp_anchor: Decimal
    spot_anchor: Decimal | None
    raw_stop: Decimal
    expiry_ms: int
    state: State | None
    resolution: str
    resolved_ms: int | None
    spot_missing: bool


@dataclass
class _Pending(_EthPendingSetup):
    group: str = ""
    atr: Decimal = ZERO
    trend: Decimal = ZERO
    pullback: Decimal = ZERO
    state: State | None = None

    def finish(self, status, time):
        return Episode(
            self.episode_id,
            self.group,
            self.origin_time_ms,
            self.direction,
            self.perp_anchor,
            self.spot_anchor,
            self.raw_stop_price,
            self.expires_at_bar * BAR + self.origin_time_ms,
            self.state,
            status,
            time,
            self.spot_halt_seen,
        )


def _block(bars):
    spot = all(b.spot_available and b.spot_close is not None for b in bars)
    return _BlockBar(
        bars[0].perp_open,
        max(b.perp_high for b in bars),
        min(b.perp_low for b in bars),
        bars[-1].perp_close,
        bars[-1].close_ms,
        spot,
        bars[0].spot_open if spot else None,
        max(b.spot_high for b in bars) if spot else None,
        min(b.spot_low for b in bars) if spot else None,
        bars[-1].spot_close if spot else None,
    )


@exact
def _advance(p, b, cfg, med):
    side = p.direction
    if b.perp_low <= p.raw_stop_price if side > 0 else b.perp_high >= p.raw_stop_price:
        return "INVALIDATED"
    distance = (b.perp_close - p.perp_anchor) * side
    p.perp_accept_streak = p.perp_accept_streak + 1 if distance > 0 else 0
    available = b.spot_available and b.spot_close is not None
    p.spot_halt_seen |= not available
    spot = (
        (b.spot_close - p.spot_anchor) * side if available and p.spot_anchor is not None else None
    )
    p.spot_accept_streak = p.spot_accept_streak + 1 if spot is not None and spot > 0 else 0
    volume = b.spot_quote_volume if available else None
    participation = volume / med if volume is not None and med else None
    if p.perp_accept_streak >= cfg.accept_bars:
        if p.state is None:
            # Scheduled UTC slots only. Neither settlement timestamps nor rates are inputs.
            values = {
                "direction": D(side),
                "perp_recovery": distance / p.atr,
                "stop_distance": abs(b.perp_close - p.raw_stop_price) / p.atr,
                "trend": p.trend,
                "pullback": p.pullback,
                "volatility": p.atr / b.perp_close,
                "liquidity": b.perp_quote_volume,
                "funding_hours": D(FUNDING_WIDTH - b.available_ms % FUNDING_WIDTH) / 3600000,
                "spot_acceptance": spot / p.atr if spot is not None else None,
                "spot_participation": participation,
            }
            p.state = State(
                b.instrument,
                ETH_RECOVERY_STUDY_SPEC.study_id,
                p.episode_id,
                p.group,
                p.origin_time_ms,
                b.available_ms,
                b.available_ms,
                {k: float(v) if v is not None else None for k, v in values.items()},
                {k: v is None for k, v in values.items()},
            )
        if p.spot_accept_streak >= cfg.accept_bars and (
            participation is None or participation >= cfg.spot_vol_ratio_min
        ):
            return "CONFIRMED"
    if b.close_ms >= p.origin_time_ms + cfg.setup_expiry_bars * BAR:
        return "EXPIRED"


@exact
def _setup(macro, blocks, cfg, groups):
    if len(macro) < cfg.macro_lookback or len(blocks) < cfg.atr_blocks:
        return
    trend = macro[-1].close - macro[0].open
    side = 1 if trend > 0 else -1
    if side not in cfg.allowed_sides or abs(trend) / macro[0].open < cfg.trend_min_return:
        return
    # A's first true range has no predecessor within the ATR window.
    prev = None
    total = ZERO
    for b in blocks:
        total += b.high - b.low if prev is None else max(b.high, prev) - min(b.low, prev)
        prev = b.close
    atr = total / len(blocks)
    move = (b.open - b.close) * side
    if not atr or not cfg.pullback_min_atr * atr <= move <= cfg.pullback_max_atr * atr:
        return
    key = f"eth_rec:{b.close_ms}:{'L' if side > 0 else 'S'}"
    # Causal connected components of overlapping same-direction setup windows.
    until, group = groups.get(side, (-1, key))
    if b.close_ms > until:
        group = key
    groups[side] = b.close_ms + cfg.setup_expiry_bars * BAR, group
    return _Pending(
        key,
        side,
        b.close_ms,
        b.high if side > 0 else b.low,
        b.spot_high if side > 0 else b.spot_low,
        (b.low if side > 0 else b.high) - side * cfg.stop_buffer_atr * atr,
        cfg.setup_expiry_bars,
        spot_halt_seen=not b.complete_spot,
        group=group,
        atr=atr,
        trend=abs(trend) / atr,
        pullback=move / atr,
    )


def population(bars: Iterable[BarObservationContext], cfg=None):
    """Consume complete decision contexts in order, across chunks. Emit in resolution order."""
    cfg = cfg or EthRecoveryConfig()
    if min(cfg.macro_lookback, cfg.atr_blocks, cfg.setup_expiry_bars) < 1:
        raise ResearchError("Invalid setup windows")
    macro, blocks = deque(maxlen=cfg.macro_lookback), deque(maxlen=cfg.atr_blocks)
    volumes = deque(maxlen=max(cfg.spot_vol_lookback, 4))
    pending, mb, pb, groups = [], [], [], {}
    last = last_available = -1
    for b in bars:
        if (
            b.instrument != "ETHUSDT"
            or b.frame_ms != BAR
            or b.frame != "5m"
            or b.close_ms - b.open_ms not in (BAR - 1, BAR)
            or not last < b.close_ms <= b.available_ms < DEV_CUTOFF_MS
            or b.available_ms <= last_available
        ):
            raise ResearchError("Invalid completed ETH clock")
        if b.gap_before or (last >= 0 and b.close_ms != last + BAR):
            for p in pending:
                yield p.finish("GAP", b.available_ms)
            pending.clear()
            mb.clear()
            pb.clear()
            groups.clear()
        last, last_available = b.close_ms, b.available_ms
        if b.spot_available and b.spot_quote_volume and b.spot_quote_volume > 0:
            volumes.append(b.spot_quote_volume)
        mb.append(b)
        pb.append(b)
        if len(mb) == cfg.macro_bars:
            macro.append(_block(mb))
            mb.clear()
        formed = len(pb) == cfg.pullback_bars
        if formed:
            blocks.append(_block(pb))
            pb.clear()
        if b.is_warmup or not b.in_eval_window:
            continue
        with localcontext(CONTEXT):
            med = median(volumes) if len(volumes) >= 3 else None
        for p in pending.copy():
            status = _advance(p, b, cfg, med)
            if status:
                yield p.finish(status, b.available_ms)
                pending.remove(p)
        if formed and (p := _setup(macro, blocks, cfg, groups)):
            pending.append(p)
    for p in pending:
        yield p.finish("TRUNCATED", None)
