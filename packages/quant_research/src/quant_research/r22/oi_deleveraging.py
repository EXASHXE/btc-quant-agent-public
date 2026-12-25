"""R22 S2-D event-driven OI contraction & price dislocation policy.

Mechanism identity: ``R22_OI_CONTRACTION_DISLOCATION_V1`` (deterministic, sparse,
event-triggered, non-learned).

Core economic hypothesis:
    After a causal, unusual contraction in raw base-unit perpetual open interest
    (``sum_open_interest``) paired with directional perpetual price displacement,
    does contemporaneous spot price confirmation distinguish broad repricing that
    can continue from a localized leverage-unwind overshoot that is more likely
    to exhaust and revert, net of executable costs and financing?

Distinction from S2-B (``R22_SPOT_DWELL_OI_V1``) and closed families:
    - No 1m spot VWAP turnover anchor, no dwell count, no OI-growth interaction,
      no ridge/WLS learned model, and no S2-B outputs.
    - No taker-flow / signed-volume / aggressor imbalance inputs (excludes H33/H34).
    - No pooled 4h DATA-04 ML target (excludes Trial #34), no Bollinger/range
      envelope, no trend-pullback/breakout trigger, and no funding-direction rule.
    - Uses raw DATA-03 5m ``sum_open_interest`` in base units only; rejects
      USDT-value and ratio fields (which have 2022 outages).
    - Reconstructs OI availability from ``create_time_ms`` under explicit
      ``+5m / +10m / +15m`` release-lag scenarios without shifting labels or
      forward-filling across gaps.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from statistics import median
from types import MappingProxyType
from typing import Literal

from .._common import HOUR, MINUTE, ResearchError, timestamp
from .market import DEV_CUTOFF_MS, DEV_START_MS, ProjectedStream

MECHANISM_ID: str = "R22_OI_CONTRACTION_DISLOCATION_V1"
STUDY_PROPOSAL_ID: str = "R22-S2D-OI-DELEV-DEV-01"

BAR_MS: int = 5 * MINUTE
DECISION_MS: int = 15 * MINUTE
SHOCK_WINDOW_MS: int = 15 * MINUTE
HOLD_HORIZON_MS: int = 2 * HOUR
COOLDOWN_MS: int = 2 * HOUR

OI_LAG_SCENARIOS_MS: tuple[int, ...] = (5 * MINUTE, 10 * MINUTE, 15 * MINUTE)

DATA03_INVENTORY_SHA256: str = "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe"
DATA04_STORE_SHA256: str = "bc2a3cc48ed30a8350dce35889cf995f87978bc1ad509b5bc3d90577692dad44"
DATA04_REGISTRY_SHA256: str = "bebe0e6f5cf4d0c656f8ddef15d94068db5b3967c57170d236f639dda7a144de"
S1B_MATRIX_SHA256: str = "501b56597c71c79285cdb18146eb5089bc1331470857269f08ebff32731b46cf"

FORBIDDEN_OI_COLUMNS: frozenset[str] = frozenset(
    {
        "sum_open_interest_value",
        "count_toptrader_long_short_ratio",
        "sum_toptrader_long_short_ratio",
        "count_long_short_ratio",
        "sum_taker_long_short_vol_ratio",
    }
)

StateStatus = Literal[
    "READY",
    "WARMUP",
    "MISSING_MARK",
    "MISSING_PERP",
    "MISSING_SPOT",
    "MISSING_OI",
    "STALE_OI",
    "POST_GAP_WARMUP",
]

SpotRegime = Literal["SPOT_CONFIRMED", "SPOT_UNCONFIRMED", "NEUTRAL", "NONE"]

PolicyKind = Literal[
    "CANDIDATE_DUAL",
    "CANDIDATE_CONFIRMED_ONLY",
    "CANDIDATE_UNCONFIRMED_ONLY",
    "CONTROL_PRICE_DISPLACEMENT_ONLY",
    "CONTROL_OI_SHOCK_REVERT",
    "CONTROL_OI_SHOCK_CONTINUE",
    "CONTROL_CASH",
]

SignalDisposition = Literal[
    "EMIT",
    "FLAT_NO_TRIGGER",
    "FLAT_NEUTRAL_CONFIRMATION",
    "FLAT_SIDE_FILTERED",
    "FLAT_INELIGIBLE",
    "SUPPRESSED_COOLDOWN",
]


@dataclass(frozen=True, slots=True)
class DevCalendar:
    """Authorized UTC half-open calendar bounds for the proposed DEV study."""

    warmup_start_ms: int = DEV_START_MS  # 2021-12-01T00:00:00Z
    active_start_ms: int = 1_640_995_200_000  # 2022-01-01T00:00:00Z
    end_ms: int = DEV_CUTOFF_MS  # 2026-05-01T00:00:00Z
    hold_horizon_ms: int = HOLD_HORIZON_MS
    terminal_bar_ms: int = DEV_CUTOFF_MS - BAR_MS  # 2026-04-30T23:55:00Z
    last_origin_ms_override: int | None = None

    def __post_init__(self) -> None:
        ws = timestamp(self.warmup_start_ms)
        act = timestamp(self.active_start_ms)
        end = timestamp(self.end_ms)
        term = timestamp(self.terminal_bar_ms)
        if not (ws <= act < term < end <= DEV_CUTOFF_MS):
            raise ResearchError("Invalid DEV calendar chronology or Holdout cutoff breach")
        if self.hold_horizon_ms <= 0 or self.hold_horizon_ms % DECISION_MS != 0:
            raise ResearchError("hold_horizon_ms must be a positive multiple of 15m")
        if self.last_origin_ms_override is not None:
            lo = timestamp(self.last_origin_ms_override)
            if not (act <= lo < term):
                raise ResearchError(
                    "last_origin_ms_override must lie inside [active_start_ms, terminal_bar_ms)"
                )

    @property
    def last_origin_ms(self) -> int:
        """Latest 15m origin whose full holding horizon finishes before terminal_bar_ms."""
        if self.last_origin_ms_override is not None:
            return self.last_origin_ms_override
        latest = self.terminal_bar_ms - self.hold_horizon_ms
        return (latest // DECISION_MS) * DECISION_MS


DEV_CALENDAR = DevCalendar()


@dataclass(frozen=True, slots=True)
class AssetSpec:
    """Independent per-asset instrument terms and scenario support flags."""

    symbol: str
    raw_tick: Decimal
    order_tick: Decimal
    lot: Decimal
    min_qty: Decimal
    min_notional: Decimal
    initial_margin: Decimal = Decimal("0.20")
    maintenance_margin: Decimal = Decimal("0.05")
    supported_5m_proxy: bool = True
    supported_1m: bool = True
    supported_verified_venue_terms: bool = False
    has_funding_cadence_transitions: bool = False
    qualification_note: str = ""

    def __post_init__(self) -> None:
        if self.raw_tick <= 0 or self.order_tick <= 0 or self.lot <= 0 or self.min_qty <= 0:
            raise ResearchError(f"AssetSpec sizes must be positive for {self.symbol}")
        if self.order_tick % self.raw_tick != 0:
            raise ResearchError(
                f"order_tick ({self.order_tick}) must be a multiple of raw_tick ({self.raw_tick})"
            )
        if not (Decimal("0") < self.maintenance_margin <= self.initial_margin <= Decimal("1")):
            raise ResearchError(f"Invalid margin fractions for {self.symbol}")


CORE3_SPECS: Mapping[str, AssetSpec] = MappingProxyType(
    {
        "BTCUSDT": AssetSpec(
            symbol="BTCUSDT",
            raw_tick=Decimal("0.01"),
            order_tick=Decimal("0.10"),
            lot=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("50"),
            supported_5m_proxy=True,
            supported_1m=True,
            supported_verified_venue_terms=False,
            has_funding_cadence_transitions=False,
            qualification_note=(
                "Raw 0.01 grid preserves 2021-12..2022-04 off-0.10 bars without rounding; "
                "order stops use 0.10 tick under S1 PROXY_ASSUMPTION."
            ),
        ),
        "ETHUSDT": AssetSpec(
            symbol="ETHUSDT",
            raw_tick=Decimal("0.01"),
            order_tick=Decimal("0.01"),
            lot=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("20"),
            supported_5m_proxy=True,
            supported_1m=True,
            supported_verified_venue_terms=False,
            has_funding_cadence_transitions=False,
            qualification_note=(
                "0.01 tick has 0 off-tick bars in DEV; mask 2022-07-12 1-bar mark gap and "
                "2023-03-24 16-bar spot halt under S1 PROXY_ASSUMPTION."
            ),
        ),
        "SOLUSDT": AssetSpec(
            symbol="SOLUSDT",
            raw_tick=Decimal("0.001"),
            order_tick=Decimal("0.01"),
            lot=Decimal("0.01"),
            min_qty=Decimal("0.01"),
            min_notional=Decimal("5"),
            supported_5m_proxy=True,
            supported_1m=False,
            supported_verified_venue_terms=False,
            has_funding_cadence_transitions=True,
            qualification_note=(
                "SUPPORTED under 5m PROXY_ASSUMPTION only (raw 0.001 grid preserves historical "
                "prices; order stops rounded to 0.01; actual DATA-03 funding schedule preserves "
                "2022-11 8h->4h->2h->8h transitions; mask 2023-11-10 mark gap and 2023-12-08/12 + "
                "2024-02-16 OI gaps). UNSUPPORTED under 1m resolution (absent in DATA-03) and "
                "UNSUPPORTED under verified-historical-venue-terms scenario pending E1 notice audit."
            ),
        ),
    }
)


@dataclass(frozen=True, slots=True)
class Bar5m:
    """Normalized 5m bar snapshot with explicit open, close, and availability clocks."""

    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        op = timestamp(self.open_ms)
        cl = timestamp(self.close_ms)
        av = timestamp(self.available_ms)
        if cl - op != BAR_MS:
            raise ResearchError(f"Expected 5m bar width ({BAR_MS} ms), got {cl - op}")
        if av < cl:
            raise ResearchError(f"Bar available_ms ({av}) precedes close_ms ({cl})")
        if not all(
            x.is_finite() for x in (self.open, self.high, self.low, self.close, self.volume)
        ):
            raise ResearchError("Nonfinite bar")
        if min(self.open, self.high, self.low, self.close) <= 0:
            raise ResearchError("Bar OHLC prices must be strictly positive")
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ResearchError("Inconsistent bar high/low vs open/close")
        if self.volume < 0:
            raise ResearchError("Bar volume cannot be negative")


@dataclass(frozen=True, slots=True)
class OiSample5m:
    """Raw base-unit 5m OI sample separating exchange creation from modeled availability."""

    create_time_ms: int
    available_ms: int
    sum_open_interest: float
    stored_available_ms: int
    lag_ms: int

    def __post_init__(self) -> None:
        ct = timestamp(self.create_time_ms)
        av = timestamp(self.available_ms)
        sav = timestamp(self.stored_available_ms)
        if self.lag_ms < 0:
            raise ResearchError(f"Negative OI lag_ms is invalid: {self.lag_ms}")
        if av < ct:
            raise ResearchError(f"OI available_ms ({av}) precedes create_time_ms ({ct})")
        if sav < ct:
            raise ResearchError(f"OI stored_available_ms ({sav}) precedes create_time_ms ({ct})")
        if not math.isfinite(self.sum_open_interest) or self.sum_open_interest <= 0.0:
            raise ResearchError(
                f"Base-unit sum_open_interest must be finite positive, got {self.sum_open_interest}"
            )


@dataclass(frozen=True, slots=True)
class PolicyConfig:
    """Compact causal parameters for R22_OI_CONTRACTION_DISLOCATION_V1.

    All thresholds are dimensionless (log-return or robust z-score units) so the
    same specification applies across price scales without dollar-level constants.
    """

    baseline_window_bars: int = 96  # 24h of trailing non-overlapping 15m intervals
    min_baseline_obs: int = 64  # >= 16h valid trailing intervals required
    post_gap_warmup_bars: int = 4  # 1h contiguous clean 15m bars after OI/spot outage
    max_stale_oi_5m: int = 6  # >= 30m identical consecutive 5m OI prints => stale feed
    oi_z_threshold: float = 2.5  # contraction requires oi_z <= -2.5
    min_oi_drop_log: float = 0.004  # contraction requires delta_oi_log <= -0.004 (~-0.4%)
    price_z_threshold: float = 2.0  # displacement requires |perp_disp_z| >= 2.0
    min_perp_move_log: float = 0.003  # displacement requires |r_perp| >= 0.003 (~30 bps)
    confirm_high: float = 0.80  # spot_confirm_ratio >= 0.80 => SPOT_CONFIRMED (continue)
    confirm_low: float = 0.45  # spot_confirm_ratio <= 0.45 => SPOT_UNCONFIRMED (revert)
    oi_scale_floor: float = 0.0005  # 5 bps OI floor prevents zero-division in flat baseline
    price_vol_floor: float = 0.0005  # 5 bps price-vol floor prevents zero-division
    cooldown_ms: int = COOLDOWN_MS
    hold_horizon_ms: int = HOLD_HORIZON_MS
    stop_vol_mult: Decimal = Decimal("3.0")
    min_stop_frac: Decimal = Decimal("0.006")  # 60 bps minimum stop distance
    max_stop_frac: Decimal = Decimal("0.05")  # 5% maximum stop distance
    risk_budget_frac: Decimal = Decimal("0.005")  # 0.5% NAV ex-ante planned risk
    max_gross_notional_frac: Decimal = Decimal("0.50")  # 50% NAV gross exposure cap
    allowed_sides: tuple[int, ...] = (1, -1)

    def __post_init__(self) -> None:
        if self.baseline_window_bars < 8 or not (
            4 <= self.min_baseline_obs <= self.baseline_window_bars
        ):
            raise ResearchError("Invalid baseline_window_bars / min_baseline_obs")
        if self.post_gap_warmup_bars < 0 or self.max_stale_oi_5m < 2:
            raise ResearchError("Invalid post_gap_warmup_bars or max_stale_oi_5m")
        if self.oi_z_threshold <= 0 or self.min_oi_drop_log <= 0:
            raise ResearchError("OI shock thresholds must be strictly positive")
        if self.price_z_threshold <= 0 or self.min_perp_move_log <= 0:
            raise ResearchError("Price displacement thresholds must be strictly positive")
        if not (-1.0 < self.confirm_low < self.confirm_high <= 2.0):
            raise ResearchError("Require -1 < confirm_low < confirm_high <= 2")
        if self.cooldown_ms < 0 or self.hold_horizon_ms <= 0:
            raise ResearchError("Invalid cooldown_ms or hold_horizon_ms")
        if not (Decimal("0") < self.min_stop_frac <= self.max_stop_frac < Decimal("1")):
            raise ResearchError("Invalid stop distance bounds")
        if not (Decimal("0") < self.risk_budget_frac <= Decimal("1")):
            raise ResearchError("Invalid risk_budget_frac")
        if self.max_gross_notional_frac <= Decimal("0"):
            raise ResearchError("max_gross_notional_frac must be strictly positive")
        if not self.allowed_sides or any(s not in (1, -1) for s in self.allowed_sides):
            raise ResearchError("allowed_sides must be a non-empty subset of (1, -1)")


DEFAULT_POLICY_CONFIG = PolicyConfig()


@dataclass(frozen=True, slots=True)
class CausalDecisionState:
    """Strictly causal market state at one 15m decision clock ``decision_ms``."""

    symbol: str
    decision_ms: int
    oi_lag_ms: int
    shock_end_ms: int  # u = decision_ms - oi_lag_ms
    shock_start_ms: int  # u - 15m
    status: StateStatus
    mark_price: Decimal | None = None
    oi_start: float | None = None
    oi_end: float | None = None
    oi_available_ms: int | None = None
    delta_oi_log: float | None = None
    oi_baseline_obs: int = 0
    oi_baseline_median: float | None = None
    oi_baseline_scale: float | None = None
    oi_z: float | None = None
    r_perp: float | None = None
    perp_vol: float | None = None
    perp_disp_z: float | None = None
    perp_dir: int = 0
    r_spot: float | None = None
    spot_confirm_ratio: float | None = None
    dislocation_bps: float | None = None
    lag_drift_perp: float | None = None
    lag_drift_spot: float | None = None
    stale_oi_streak: int = 0
    spot_regime: SpotRegime = "NONE"

    @property
    def is_ready(self) -> bool:
        return self.status == "READY"


@dataclass(frozen=True, slots=True)
class PolicySignal:
    """Actionable or suppressed signal emitted at one 15m decision clock."""

    decision_ms: int
    policy_kind: PolicyKind
    disposition: SignalDisposition
    side: int  # +1 long, -1 short, 0 flat
    episode_id: str | None
    parent_episode_id: str | None
    state: CausalDecisionState
    reason: str


def rebuild_oi_samples(
    raw_samples: Sequence[tuple[int, float, int]],
    *,
    lag_ms: int,
    cutoff_ms: int = DEV_CUTOFF_MS,
    enforce_stored_floor: bool = True,
) -> tuple[OiSample5m, ...]:
    """Reconstruct OI availability from raw ``(create_time_ms, sum_open_interest, stored_available_ms)``.

    Never shifts labels, never forward-fills missing slots, and never backdates
    availability earlier than ``stored_available_ms`` when ``enforce_stored_floor=True``.
    """
    if type(lag_ms) is not int or lag_ms < 0:
        raise ResearchError(f"lag_ms must be a non-negative integer, got {lag_ms!r}")
    cut = timestamp(cutoff_ms)
    seen: set[int] = set()
    prev_ct = -1
    out: list[OiSample5m] = []
    for create_ms, oi_val, stored_av in raw_samples:
        ct = timestamp(create_ms)
        sav = timestamp(stored_av)
        if ct <= prev_ct or ct in seen:
            raise ResearchError(
                f"OI samples must have strictly increasing unique create_time_ms ({ct})"
            )
        seen.add(ct)
        prev_ct = ct
        if ct >= cut:
            raise ResearchError(f"OI create_time_ms ({ct}) reaches cutoff ({cut})")
        rebuilt_av = max(sav, ct + lag_ms) if enforce_stored_floor else ct + lag_ms
        if rebuilt_av >= cut:
            continue
        out.append(
            OiSample5m(
                create_time_ms=ct,
                available_ms=rebuilt_av,
                sum_open_interest=float(oi_val),
                stored_available_ms=sav,
                lag_ms=rebuilt_av - ct,
            )
        )
    return tuple(out)


def oi_samples_from_stream(
    stream: ProjectedStream,
    *,
    lag_ms: int,
    cutoff_ms: int = DEV_CUTOFF_MS,
    enforce_stored_floor: bool = True,
) -> tuple[OiSample5m, ...]:
    """Extract base-unit ``sum_open_interest`` from an S1-B ``ProjectedStream`` and rebuild lag."""
    if stream.dataset != "oi_metrics" or stream.frame != "5m":
        raise ResearchError(
            f"Expected dataset='oi_metrics' frame='5m', got {stream.dataset!r}/{stream.frame!r}"
        )
    forbidden = FORBIDDEN_OI_COLUMNS.intersection(stream.payload_columns)
    if forbidden:
        raise ResearchError(
            f"Forbidden OI value/ratio columns present in stream: {sorted(forbidden)}"
        )
    if "sum_open_interest" not in stream.data.columns:
        raise ResearchError("OI stream is missing raw base-unit 'sum_open_interest'")
    df = stream.data
    if df.empty:
        return ()
    if df["sum_open_interest"].isna().any():
        raise ResearchError("Unexpected null in base-unit sum_open_interest")
    raw: list[tuple[int, float, int]] = []
    # Stored conservative lag in DATA-03 is +5m; preserve original stored available_ms floor.
    stored_floor_offset = BAR_MS
    for row in df.loc[:, ["create_time_ms", "sum_open_interest", "available_ms"]].itertuples(
        index=False
    ):
        ct = int(row.create_time_ms)
        stored_av = (
            max(int(row.available_ms), ct + stored_floor_offset)
            if enforce_stored_floor
            else int(row.available_ms)
        )
        raw.append((ct, float(row.sum_open_interest), stored_av))
    return rebuild_oi_samples(
        raw,
        lag_ms=lag_ms,
        cutoff_ms=cutoff_ms,
        enforce_stored_floor=enforce_stored_floor,
    )


def _robust_mad(values: Sequence[float]) -> float:
    med = median(values)
    return median(abs(v - med) for v in values)


def _sample_std(values: Sequence[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    return math.sqrt(max(var, 0.0))


def _rms(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return math.sqrt(sum(v * v for v in values) / len(values))


def _contiguous_bar_closes(
    bars_by_close: Mapping[int, Bar5m],
    start_close_ms: int,
    end_close_ms: int,
    decision_ms: int,
) -> tuple[Bar5m, ...] | None:
    """Return all contiguous 5m bars from ``start_close_ms`` through ``end_close_ms`` visible at ``decision_ms``."""
    out: list[Bar5m] = []
    ts = start_close_ms
    while ts <= end_close_ms:
        bar = bars_by_close.get(ts)
        if bar is None or bar.available_ms > decision_ms:
            return None
        out.append(bar)
        ts += BAR_MS
    return tuple(out)


def _contiguous_oi_window(
    oi_by_create: Mapping[int, OiSample5m],
    start_create_ms: int,
    end_create_ms: int,
    decision_ms: int,
) -> tuple[OiSample5m, ...] | None:
    """Return all contiguous 5m OI samples from ``start_create_ms`` through ``end_create_ms`` visible at ``decision_ms``."""
    out: list[OiSample5m] = []
    ts = start_create_ms
    while ts <= end_create_ms:
        sample = oi_by_create.get(ts)
        if sample is None or sample.available_ms > decision_ms:
            return None
        out.append(sample)
        ts += BAR_MS
    return tuple(out)


def _stale_oi_streak_ending_at(
    oi_by_create: Mapping[int, OiSample5m],
    end_create_ms: int,
    decision_ms: int,
    max_lookback: int,
) -> int:
    """Count consecutive identical 5m OI prints ending at ``end_create_ms`` (strictly causal)."""
    cur = oi_by_create.get(end_create_ms)
    if cur is None or cur.available_ms > decision_ms:
        return 0
    streak = 1
    ts = end_create_ms - BAR_MS
    while streak < max_lookback:
        prev = oi_by_create.get(ts)
        if prev is None or prev.available_ms > decision_ms:
            break
        if prev.sum_open_interest != cur.sum_open_interest:
            break
        streak += 1
        ts -= BAR_MS
    return streak


def _max_stale_oi_streak_in_window(
    oi_by_create: Mapping[int, OiSample5m],
    start_create_ms: int,
    end_create_ms: int,
    decision_ms: int,
    max_lookback: int,
) -> int:
    """Return the maximum causal stale OI streak ending at any 5m slot in ``[start_create_ms, end_create_ms]``."""
    worst = 0
    ts = start_create_ms
    while ts <= end_create_ms:
        streak = _stale_oi_streak_ending_at(oi_by_create, ts, decision_ms, max_lookback)
        if streak > worst:
            worst = streak
            if worst >= max_lookback:
                return worst
        ts += BAR_MS
    return worst


def _classify_spot_regime(spot_confirm_ratio: float, config: PolicyConfig) -> SpotRegime:
    if spot_confirm_ratio >= config.confirm_high:
        return "SPOT_CONFIRMED"
    if spot_confirm_ratio <= config.confirm_low:
        return "SPOT_UNCONFIRMED"
    return "NEUTRAL"


def build_causal_states(
    *,
    symbol: str,
    perp_bars: Sequence[Bar5m],
    spot_bars: Sequence[Bar5m],
    mark_bars: Sequence[Bar5m],
    oi_samples: Sequence[OiSample5m],
    oi_lag_ms: int,
    decision_times_ms: Sequence[int],
    config: PolicyConfig = DEFAULT_POLICY_CONFIG,
) -> tuple[CausalDecisionState, ...]:
    """Build strictly causal 15m decision states without forward-fill or lookahead.

    Guaranteed prefix-invariant: for every ``t`` in ``decision_times_ms``, the
    returned state depends ONLY on inputs with ``available_ms <= t``.
    """
    if type(oi_lag_ms) is not int or oi_lag_ms < 0 or oi_lag_ms % BAR_MS != 0:
        raise ResearchError(f"oi_lag_ms must be a non-negative multiple of 5m, got {oi_lag_ms}")

    perp_map: dict[int, Bar5m] = {}
    for b in perp_bars:
        if b.close_ms in perp_map:
            raise ResearchError(f"Duplicate perp bar close_ms {b.close_ms}")
        perp_map[b.close_ms] = b

    spot_map: dict[int, Bar5m] = {}
    for b in spot_bars:
        if b.close_ms in spot_map:
            raise ResearchError(f"Duplicate spot bar close_ms {b.close_ms}")
        spot_map[b.close_ms] = b

    mark_map: dict[int, Bar5m] = {}
    for b in mark_bars:
        if b.close_ms in mark_map:
            raise ResearchError(f"Duplicate mark bar close_ms {b.close_ms}")
        mark_map[b.close_ms] = b

    oi_map: dict[int, OiSample5m] = {}
    for s in oi_samples:
        if s.create_time_ms in oi_map:
            raise ResearchError(f"Duplicate OI create_time_ms {s.create_time_ms}")
        oi_map[s.create_time_ms] = s

    states: list[CausalDecisionState] = []
    prev_decision = -1
    saw_gap = False
    clean_run_after_gap = 0

    for raw_t in decision_times_ms:
        t = timestamp(raw_t)
        if t <= prev_decision:
            raise ResearchError("decision_times_ms must be strictly increasing")
        if t % DECISION_MS != 0:
            raise ResearchError(f"Decision timestamp {t} is off the 15m UTC grid")
        if prev_decision != -1 and t - prev_decision != DECISION_MS:
            saw_gap = True
            clean_run_after_gap = 0
        prev_decision = t

        u = t - oi_lag_ms
        u_start = u - SHOCK_WINDOW_MS

        mark_win = _contiguous_bar_closes(mark_map, u_start, t, t)
        if mark_win is None:
            saw_gap = True
            clean_run_after_gap = 0
            states.append(
                CausalDecisionState(
                    symbol=symbol,
                    decision_ms=t,
                    oi_lag_ms=oi_lag_ms,
                    shock_end_ms=u,
                    shock_start_ms=u_start,
                    status="MISSING_MARK",
                )
            )
            continue
        mark_bar = mark_win[-1]

        perp_win = _contiguous_bar_closes(perp_map, u_start, t, t)
        if perp_win is None:
            saw_gap = True
            clean_run_after_gap = 0
            states.append(
                CausalDecisionState(
                    symbol=symbol,
                    decision_ms=t,
                    oi_lag_ms=oi_lag_ms,
                    shock_end_ms=u,
                    shock_start_ms=u_start,
                    status="MISSING_PERP",
                    mark_price=mark_bar.close,
                )
            )
            continue

        spot_win = _contiguous_bar_closes(spot_map, u_start, t, t)
        if spot_win is None:
            saw_gap = True
            clean_run_after_gap = 0
            states.append(
                CausalDecisionState(
                    symbol=symbol,
                    decision_ms=t,
                    oi_lag_ms=oi_lag_ms,
                    shock_end_ms=u,
                    shock_start_ms=u_start,
                    status="MISSING_SPOT",
                    mark_price=mark_bar.close,
                )
            )
            continue

        oi_win = _contiguous_oi_window(oi_map, u_start, u, t)
        if oi_win is None:
            saw_gap = True
            clean_run_after_gap = 0
            states.append(
                CausalDecisionState(
                    symbol=symbol,
                    decision_ms=t,
                    oi_lag_ms=oi_lag_ms,
                    shock_end_ms=u,
                    shock_start_ms=u_start,
                    status="MISSING_OI",
                    mark_price=mark_bar.close,
                )
            )
            continue

        stale_streak = _max_stale_oi_streak_in_window(oi_map, u_start, u, t, config.max_stale_oi_5m)
        if stale_streak >= config.max_stale_oi_5m:
            saw_gap = True
            clean_run_after_gap = 0
            states.append(
                CausalDecisionState(
                    symbol=symbol,
                    decision_ms=t,
                    oi_lag_ms=oi_lag_ms,
                    shock_end_ms=u,
                    shock_start_ms=u_start,
                    status="STALE_OI",
                    mark_price=mark_bar.close,
                    oi_start=oi_win[0].sum_open_interest,
                    oi_end=oi_win[-1].sum_open_interest,
                    oi_available_ms=oi_win[-1].available_ms,
                    stale_oi_streak=stale_streak,
                )
            )
            continue

        # Enforce post-gap cooldown before emitting READY after any outage or stale feed.
        if saw_gap:
            clean_run_after_gap += 1
            if clean_run_after_gap <= config.post_gap_warmup_bars:
                states.append(
                    CausalDecisionState(
                        symbol=symbol,
                        decision_ms=t,
                        oi_lag_ms=oi_lag_ms,
                        shock_end_ms=u,
                        shock_start_ms=u_start,
                        status="POST_GAP_WARMUP",
                        mark_price=mark_bar.close,
                        oi_start=oi_win[0].sum_open_interest,
                        oi_end=oi_win[-1].sum_open_interest,
                        oi_available_ms=oi_win[-1].available_ms,
                        stale_oi_streak=stale_streak,
                    )
                )
                continue
            saw_gap = False

        # Strictly trailing non-overlapping 15m baseline ending at u_start (zero overlap with [u_start, u]).
        oi_hist: list[float] = []
        perp_hist: list[float] = []
        for k in range(config.baseline_window_bars):
            slot_end = u_start - k * SHOCK_WINDOW_MS
            slot_start = slot_end - SHOCK_WINDOW_MS
            slot_oi = _contiguous_oi_window(oi_map, slot_start, slot_end, t)
            if slot_oi is not None:
                s_streak = _max_stale_oi_streak_in_window(
                    oi_map, slot_start, slot_end, t, config.max_stale_oi_5m
                )
                if s_streak < config.max_stale_oi_5m:
                    oi_hist.append(
                        math.log(slot_oi[-1].sum_open_interest / slot_oi[0].sum_open_interest)
                    )
            slot_p = _contiguous_bar_closes(perp_map, slot_start, slot_end, t)
            if slot_p is not None:
                perp_hist.append(math.log(float(slot_p[-1].close) / float(slot_p[0].close)))

        if len(oi_hist) < config.min_baseline_obs or len(perp_hist) < config.min_baseline_obs:
            states.append(
                CausalDecisionState(
                    symbol=symbol,
                    decision_ms=t,
                    oi_lag_ms=oi_lag_ms,
                    shock_end_ms=u,
                    shock_start_ms=u_start,
                    status="WARMUP",
                    mark_price=mark_bar.close,
                    oi_start=oi_win[0].sum_open_interest,
                    oi_end=oi_win[-1].sum_open_interest,
                    oi_available_ms=oi_win[-1].available_ms,
                    oi_baseline_obs=len(oi_hist),
                    stale_oi_streak=stale_streak,
                )
            )
            continue

        delta_oi = math.log(oi_win[-1].sum_open_interest / oi_win[0].sum_open_interest)
        oi_med = float(median(oi_hist))
        oi_scale = max(
            1.4826 * _robust_mad(oi_hist),
            0.5 * _sample_std(oi_hist),
            config.oi_scale_floor,
        )
        oi_z = (delta_oi - oi_med) / oi_scale

        # Shock-window perp and spot returns are synchronized strictly to [u_start, u].
        perp_u_start = perp_map[u_start]
        perp_u_end = perp_map[u]
        perp_t = perp_map[t]
        spot_u_start = spot_map[u_start]
        spot_u_end = spot_map[u]
        spot_t = spot_map[t]

        r_perp = math.log(float(perp_u_end.close) / float(perp_u_start.close))
        r_spot = math.log(float(spot_u_end.close) / float(spot_u_start.close))
        vol_perp = max(
            1.4826 * _robust_mad(perp_hist),
            _rms(perp_hist),
            config.price_vol_floor,
        )
        perp_disp_z = r_perp / vol_perp
        perp_dir = 1 if r_perp > 0.0 else (-1 if r_perp < 0.0 else 0)
        if abs(r_perp) > 0.0:
            spot_ratio = (perp_dir * r_spot) / abs(r_perp)
            disloc_bps = 10_000.0 * perp_dir * (r_perp - r_spot)
            regime = _classify_spot_regime(spot_ratio, config)
        else:
            spot_ratio = 0.0
            disloc_bps = 0.0
            regime = "NEUTRAL"

        lag_drift_p = math.log(float(perp_t.close) / float(perp_u_end.close))
        lag_drift_s = math.log(float(spot_t.close) / float(spot_u_end.close))

        states.append(
            CausalDecisionState(
                symbol=symbol,
                decision_ms=t,
                oi_lag_ms=oi_lag_ms,
                shock_end_ms=u,
                shock_start_ms=u_start,
                status="READY",
                mark_price=mark_bar.close,
                oi_start=oi_win[0].sum_open_interest,
                oi_end=oi_win[-1].sum_open_interest,
                oi_available_ms=oi_win[-1].available_ms,
                delta_oi_log=delta_oi,
                oi_baseline_obs=len(oi_hist),
                oi_baseline_median=oi_med,
                oi_baseline_scale=oi_scale,
                oi_z=oi_z,
                r_perp=r_perp,
                perp_vol=vol_perp,
                perp_disp_z=perp_disp_z,
                perp_dir=perp_dir,
                r_spot=r_spot,
                spot_confirm_ratio=spot_ratio,
                dislocation_bps=disloc_bps,
                lag_drift_perp=lag_drift_p,
                lag_drift_spot=lag_drift_s,
                stale_oi_streak=stale_streak,
                spot_regime=regime,
            )
        )

    return tuple(states)


def is_oi_contraction_shock(state: CausalDecisionState, config: PolicyConfig) -> bool:
    """True when base-unit OI contracts unusually relative to strictly trailing baseline."""
    if not state.is_ready or state.delta_oi_log is None or state.oi_z is None:
        return False
    return state.delta_oi_log <= -config.min_oi_drop_log and state.oi_z <= -config.oi_z_threshold


def is_perp_displacement(state: CausalDecisionState, config: PolicyConfig) -> bool:
    """True when perp price moves directionally beyond trailing volatility and cost floor."""
    if not state.is_ready or state.r_perp is None or state.perp_disp_z is None:
        return False
    return (
        state.perp_dir != 0
        and abs(state.r_perp) >= config.min_perp_move_log
        and abs(state.perp_disp_z) >= config.price_z_threshold
    )


def _raw_policy_action(
    state: CausalDecisionState,
    policy_kind: PolicyKind,
    config: PolicyConfig,
) -> tuple[int, str]:
    """Return ``(desired_side, reason)`` before episode de-duplication/cooldown."""
    if policy_kind == "CONTROL_CASH":
        return 0, "CASH_CONTROL"
    if not state.is_ready:
        return 0, f"INELIGIBLE:{state.status}"

    price_ok = is_perp_displacement(state, config)
    if not price_ok:
        return 0, "NO_PERP_DISPLACEMENT"

    if policy_kind == "CONTROL_PRICE_DISPLACEMENT_ONLY":
        if state.spot_regime == "SPOT_CONFIRMED":
            side = state.perp_dir
            reason = "PRICE_ONLY_SPOT_CONFIRMED_CONTINUE"
        elif state.spot_regime == "SPOT_UNCONFIRMED":
            side = -state.perp_dir
            reason = "PRICE_ONLY_SPOT_UNCONFIRMED_REVERT"
        else:
            return 0, "NEUTRAL_SPOT_CONFIRMATION"
    else:
        oi_ok = is_oi_contraction_shock(state, config)
        if not oi_ok:
            return 0, "NO_OI_CONTRACTION"
        if policy_kind == "CONTROL_OI_SHOCK_REVERT":
            side = -state.perp_dir
            reason = "OI_SHOCK_UNCONDITIONAL_REVERT"
        elif policy_kind == "CONTROL_OI_SHOCK_CONTINUE":
            side = state.perp_dir
            reason = "OI_SHOCK_UNCONDITIONAL_CONTINUE"
        elif policy_kind == "CANDIDATE_DUAL":
            if state.spot_regime == "SPOT_CONFIRMED":
                side = state.perp_dir
                reason = "OI_SHOCK_SPOT_CONFIRMED_CONTINUE"
            elif state.spot_regime == "SPOT_UNCONFIRMED":
                side = -state.perp_dir
                reason = "OI_SHOCK_SPOT_UNCONFIRMED_REVERT"
            else:
                return 0, "NEUTRAL_SPOT_CONFIRMATION"
        elif policy_kind == "CANDIDATE_CONFIRMED_ONLY":
            if state.spot_regime == "SPOT_CONFIRMED":
                side = state.perp_dir
                reason = "OI_SHOCK_SPOT_CONFIRMED_CONTINUE"
            else:
                return 0, f"FILTERED_REGIME:{state.spot_regime}"
        elif policy_kind == "CANDIDATE_UNCONFIRMED_ONLY":
            if state.spot_regime == "SPOT_UNCONFIRMED":
                side = -state.perp_dir
                reason = "OI_SHOCK_SPOT_UNCONFIRMED_REVERT"
            else:
                return 0, f"FILTERED_REGIME:{state.spot_regime}"
        else:
            raise ResearchError(f"Unknown policy_kind: {policy_kind!r}")

    if side not in config.allowed_sides:
        return 0, f"SIDE_FILTERED:{side}"
    return side, reason


def detect_policy_signals(
    states: Sequence[CausalDecisionState],
    *,
    policy_kind: PolicyKind = "CANDIDATE_DUAL",
    config: PolicyConfig = DEFAULT_POLICY_CONFIG,
    previous_emission: PolicySignal | None = None,
) -> tuple[PolicySignal, ...]:
    """Emit causally de-duplicated signals with explicit refractory cooldown grouping.

    Once an episode triggers at ``t0``, any raw trigger occurring strictly inside
    ``(t0, t0 + config.cooldown_ms)`` is suppressed as ``SUPPRESSED_COOLDOWN``
    and linked to ``parent_episode_id`` to prevent repeated scoring of one shock
    and overlapping episodes.
    """
    signals: list[PolicySignal] = []
    episode_seq = 0
    active_episode_id: str | None = None
    cooldown_until_ms = -1
    if previous_emission is not None:
        active_episode_id = previous_emission.episode_id
        episode_seq = int(active_episode_id.rsplit(":E", 1)[1])
        cooldown_until_ms = previous_emission.decision_ms + config.cooldown_ms

    for st in states:
        if not st.is_ready:
            signals.append(
                PolicySignal(
                    decision_ms=st.decision_ms,
                    policy_kind=policy_kind,
                    disposition="FLAT_INELIGIBLE",
                    side=0,
                    episode_id=None,
                    parent_episode_id=None,
                    state=st,
                    reason=f"INELIGIBLE:{st.status}",
                )
            )
            continue

        side, reason = _raw_policy_action(st, policy_kind, config)
        if side == 0:
            if reason == "NEUTRAL_SPOT_CONFIRMATION":
                disp: SignalDisposition = "FLAT_NEUTRAL_CONFIRMATION"
            elif reason.startswith(("SIDE_FILTERED", "FILTERED_REGIME")):
                disp = "FLAT_SIDE_FILTERED"
            else:
                disp = "FLAT_NO_TRIGGER"
            signals.append(
                PolicySignal(
                    decision_ms=st.decision_ms,
                    policy_kind=policy_kind,
                    disposition=disp,
                    side=0,
                    episode_id=None,
                    parent_episode_id=None,
                    state=st,
                    reason=reason,
                )
            )
            continue

        if st.decision_ms < cooldown_until_ms and active_episode_id is not None:
            signals.append(
                PolicySignal(
                    decision_ms=st.decision_ms,
                    policy_kind=policy_kind,
                    disposition="SUPPRESSED_COOLDOWN",
                    side=0,
                    episode_id=None,
                    parent_episode_id=active_episode_id,
                    state=st,
                    reason=f"COOLDOWN:{reason}",
                )
            )
            continue

        episode_seq += 1
        ep_id = f"{st.symbol}:{policy_kind}:L{st.oi_lag_ms // MINUTE}m:E{episode_seq:05d}"
        active_episode_id = ep_id
        cooldown_until_ms = st.decision_ms + config.cooldown_ms
        signals.append(
            PolicySignal(
                decision_ms=st.decision_ms,
                policy_kind=policy_kind,
                disposition="EMIT",
                side=side,
                episode_id=ep_id,
                parent_episode_id=None,
                state=st,
                reason=reason,
            )
        )

    return tuple(signals)
