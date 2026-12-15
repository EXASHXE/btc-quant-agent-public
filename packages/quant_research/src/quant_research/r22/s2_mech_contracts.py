"""Contracts, schedules, execution config, and schemas for R22 S2 mechanism screens.

Shared regular 4H UTC clock (00/04/08/12/16/20 UTC), independent per-asset execution across
ETHUSDT, BTCUSDT, and SOLUSDT, shared horizon menu (4H / 12H / 24H / 48H), strict DEV cutoff
(< 2026-05-01 UTC), and reusable causal feature contracts aligned with H5-A and H6.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from .._common import ZERO, D, ResearchError, decimal, digest, exact, timestamp
from ..records import LookaheadError
from .lifecycle import Execution, Scenario, Terms
from .market import (
    DEV_CUTOFF_MS,
    DEV_START_MS,
    EffectiveInstrumentFilter,
    InstrumentFilterSchedule,
)
from .replay_adapter import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    DEFAULT_R22_ORDER_FILTER_SCHEDULES,
    ExecutionCostSpec,
    IntrabarProbeOrder,
)
from .s2_h5_contracts import H5_FEATURE_NAMES

MECH_CONTRACT_VERSION = "R22-S2-MECH-SCREENS-v1"
DATA03_ROOT = Path("/root/workspace/quant/data/active/hybrid_ml/v1")
DATA03_MANIFEST_PATH = DATA03_ROOT / "manifests" / "inventory_v1.json"
DATA03_INVENTORY_SHA256 = "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe"
DEFAULT_EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-R22-S2-MECH-SCREENS-20261216")

MS_5M = 300_000
MS_15M = 900_000
MS_1H = 3_600_000
MS_4H = 14_400_000
MS_DAY = 86_400_000

EVAL_START_MS = int(datetime(2022, 1, 1, tzinfo=UTC).timestamp()) * 1000  # 2022-01-01T00:00:00Z
OOS_FOLD_YEARS: tuple[int, ...] = (2023, 2024, 2025, 2026)
OOS_FOLD_STARTS_MS: tuple[int, ...] = tuple(
    int(datetime(y, 1, 1, tzinfo=UTC).timestamp()) * 1000 for y in OOS_FOLD_YEARS
)
ALL_DEV_YEARS: tuple[int, ...] = (2022, 2023, 2024, 2025, 2026)

SUPPORTED_ASSETS: tuple[str, ...] = ("ETHUSDT", "BTCUSDT", "SOLUSDT")
HORIZONS_HOURS: tuple[int, ...] = (4, 12, 24, 48)
HORIZON_BARS_5M: MappingProxyType[int, int] = MappingProxyType(
    {h: h * 12 for h in HORIZONS_HOURS}
)
MAX_HORIZON_HOURS = 48
MAX_HORIZON_BARS_5M = HORIZON_BARS_5M[MAX_HORIZON_HOURS]

DEFAULT_INITIAL_CASH = D("10000")
DEFAULT_RISK_FRACTION = D("0.01")
DEFAULT_MAX_LEVERAGE = D("3.0")
DEFAULT_STOP_ATR_MULT = D("1.5")

# SOLUSDT S1-B observed tick boundaries (matching s2_sol.tick and probe_precision_filters.json)
SOL_TICK_T1_MS = 1_643_673_600_000  # 2022-02-01T00:00:00Z (0.001 -> 0.01)
SOL_TICK_T2_MS = 1_667_260_800_000  # 2022-11-01T00:00:00Z (0.01 -> 0.001)
SOL_TICK_T3_MS = 1_764_547_200_000  # 2025-12-01T00:00:00Z (0.001 -> 0.01)

SOL_ORDER_FILTER_SCHEDULE = InstrumentFilterSchedule(
    "SOLUSDT",
    (
        EffectiveInstrumentFilter(
            instrument="SOLUSDT",
            effective_from_ms=DEV_START_MS,
            effective_to_ms=SOL_TICK_T1_MS,
            tick_size=D("0.001"),
            lot_step=D("0.01"),
            min_qty=D("0.01"),
            min_notional=D("5"),
            maker_fee_bps=D("2.0"),
            taker_fee_bps=D("5.0"),
            funding_interval_hours=8,
            term_basis="PROXY_ASSUMPTION",
            source_note=(
                "S1-B observed 0.001-grid SOLUSDT perp bars in 2021-12..2022-01; "
                "historical Binance USD-M notices unverified"
            ),
        ),
        EffectiveInstrumentFilter(
            instrument="SOLUSDT",
            effective_from_ms=SOL_TICK_T1_MS,
            effective_to_ms=SOL_TICK_T2_MS,
            tick_size=D("0.01"),
            lot_step=D("0.01"),
            min_qty=D("0.01"),
            min_notional=D("5"),
            maker_fee_bps=D("2.0"),
            taker_fee_bps=D("5.0"),
            funding_interval_hours=8,
            term_basis="PROXY_ASSUMPTION",
            source_note=(
                "S1-B observed 0.01-grid SOLUSDT perp bars in 2022-02..2022-10; "
                "historical Binance USD-M notices unverified"
            ),
        ),
        EffectiveInstrumentFilter(
            instrument="SOLUSDT",
            effective_from_ms=SOL_TICK_T2_MS,
            effective_to_ms=SOL_TICK_T3_MS,
            tick_size=D("0.001"),
            lot_step=D("0.01"),
            min_qty=D("0.01"),
            min_notional=D("5"),
            maker_fee_bps=D("2.0"),
            taker_fee_bps=D("5.0"),
            funding_interval_hours=8,
            term_basis="PROXY_ASSUMPTION",
            source_note=(
                "S1-B observed 0.001-grid SOLUSDT perp bars in 2022-11..2025-11 "
                "(actual funding timestamps handle 8h->4h->2h->8h cadence shifts)"
            ),
        ),
        EffectiveInstrumentFilter(
            instrument="SOLUSDT",
            effective_from_ms=SOL_TICK_T3_MS,
            effective_to_ms=None,
            tick_size=D("0.01"),
            lot_step=D("0.01"),
            min_qty=D("0.01"),
            min_notional=D("5"),
            maker_fee_bps=D("2.0"),
            taker_fee_bps=D("5.0"),
            funding_interval_hours=8,
            term_basis="PROXY_ASSUMPTION",
            source_note=(
                "S1-B observed 0.01-grid SOLUSDT perp bars from 2025-12 onward; "
                "historical Binance USD-M notices unverified"
            ),
        ),
    ),
)

MECH_ORDER_FILTER_SCHEDULES: MappingProxyType[str, InstrumentFilterSchedule] = MappingProxyType(
    {
        "ETHUSDT": DEFAULT_R22_ORDER_FILTER_SCHEDULES["ETHUSDT"],
        "BTCUSDT": DEFAULT_R22_ORDER_FILTER_SCHEDULES["BTCUSDT"],
        "SOLUSDT": SOL_ORDER_FILTER_SCHEDULE,
    }
)

# Lifecycle base tick/lot grids (finest observed tick across DEV per asset so order filters
# quantize cleanly to multiples of base_terms.tick without rounding raw mark/spot observations).
MECH_BASE_TERMS: MappingProxyType[str, Terms] = MappingProxyType(
    {
        "ETHUSDT": Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000),
        "BTCUSDT": Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000),
        "SOLUSDT": Terms(D("0.001"), D("0.01"), D("0.10"), D("0.05"), 1_000, 3_000),
    }
)

# ---------------------------------------------------------------------------
# Reusable Causal Feature Schema (H5-A + M1 + M2 + M3 -> H6-ready)
# ---------------------------------------------------------------------------

M1_FEATURE_NAMES: tuple[str, ...] = (
    "m1_atr_4h_abs",
    "m1_atr_4h_pct",
    "m1_prior_atr_4h_pct_rank",
    "m1_prior_rv_ratio_1h",
    "m1_prior_bb_width_rank_1h",
    "m1_prior_coil_ema_dist_1h_atr",
    "m1_prior_comp_streak_1h",
    "m1_prior_box_width_15m_atr_1h",
    "m1_prior_comp_active",
    "m1_prior_comp_score",
    "m1_breakout_dir_12",
    "m1_breakout_dist_12_atr",
    "m1_channel_pos_12",
    "m1_breakout_dir_24",
    "m1_breakout_dist_24_atr",
    "m1_range_expansion_4h",
)

M2_FEATURE_NAMES: tuple[str, ...] = (
    "m2_stretch_high_atr",
    "m2_stretch_low_atr",
    "m2_signed_excursion_atr",
    "m2_abs_excursion_atr",
    "m2_excursion_dir",
    "m2_range_zscore_4h",
    "m2_break_prior_6_atr",
    "m2_rejection_ratio",
    "m2_wick_ratio",
    "m2_rejection_atr",
    "m2_signed_rejection_score",
)

# Explicitly unsupported microstructure fields: price bars show post-extreme reversal ONLY.
# Always emitted as None (missing_flags=True); never fabricated from OHLC bars.
M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS: tuple[str, ...] = (
    "m2_order_book_depth",
    "m2_liquidation_sweep_confirmed",
    "m2_crowding_imbalance",
)

M3_FEATURE_NAMES: tuple[str, ...] = (
    "m3_basis_close_bps",
    "m3_basis_twap_4h_bps",
    "m3_basis_zscore_30d",
    "m3_basis_delta_24h_bps",
    "m3_premium_twap_4h_bps",
    "m3_premium_zscore_30d",
    "m3_funding_last_bps",
    "m3_funding_ann_rate_pct",
    "m3_funding_mean_24h_bps",
    "m3_funding_zscore_30d",
    "m3_basis_funding_composite_z",
    "m3_perp_ret_24h_zscore",
    "m3_perp_ema_stretch_zscore",
    "m3_utc_hour",
    "m3_is_settlement_clock",
    "m3_funding_interval_hours",
    "m3_ms_since_last_funding",
)

MECH_ALL_FEATURE_NAMES: tuple[str, ...] = (
    H5_FEATURE_NAMES
    + M1_FEATURE_NAMES
    + M2_FEATURE_NAMES
    + M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS
    + M3_FEATURE_NAMES
)


def enforce_dev_clock(ts_ms: int, *, name: str = "timestamp") -> int:
    """Validate integer UTC ms timestamp strictly inside [DEV_START_MS, DEV_CUTOFF_MS)."""
    val = timestamp(ts_ms)
    if val >= DEV_CUTOFF_MS:
        raise LookaheadError(f"{name} ({val}) reaches or exceeds Holdout cutoff ({DEV_CUTOFF_MS})")
    if val < DEV_START_MS:
        raise ResearchError(f"{name} ({val}) precedes DEV_START_MS ({DEV_START_MS})")
    return val


def is_4h_utc_clock(ts_ms: int) -> bool:
    return type(ts_ms) is int and ts_ms % MS_4H == 0


def utc_year(ts_ms: int) -> int:
    return datetime.fromtimestamp(ts_ms / 1000, UTC).year


@dataclass(frozen=True, slots=True)
class MechExecutionConfig:
    """Common risk, stop, and lifecycle execution parameters across all mechanism screens."""

    initial_cash: Decimal = DEFAULT_INITIAL_CASH
    risk_fraction: Decimal = DEFAULT_RISK_FRACTION
    max_leverage: Decimal = DEFAULT_MAX_LEVERAGE
    stop_atr_mult: Decimal = DEFAULT_STOP_ATR_MULT
    ttl_bars: int = 1
    residual_bars: int = 2
    lag_ms: int = 0
    mode: Literal["NEXT_OPEN_OR_CLOSE", "CLOSE_ONLY"] = "NEXT_OPEN_OR_CLOSE"
    priority: Scenario = "PROTECTIVE_FIRST"
    probes: IntrabarProbeOrder = "LOW_THEN_HIGH"
    activation_ms: int = 1_000
    cancel_ms: int = 3_000

    def __post_init__(self) -> None:
        if decimal(self.initial_cash) <= ZERO:
            raise ResearchError("initial_cash must be positive")
        if not ZERO < decimal(self.risk_fraction) <= D("0.25"):
            raise ResearchError("risk_fraction must be in (0, 0.25]")
        if decimal(self.max_leverage) <= ZERO:
            raise ResearchError("max_leverage must be positive")
        if decimal(self.stop_atr_mult) <= ZERO:
            raise ResearchError("stop_atr_mult must be positive")
        if self.ttl_bars < 1 or self.residual_bars < 1:
            raise ResearchError("ttl_bars and residual_bars must be >= 1")
        if not 0 <= self.lag_ms < MS_5M:
            raise ResearchError("lag_ms must be in [0, MS_5M)")
        if self.priority not in ("PROTECTIVE_FIRST", "FUNDING_FIRST"):
            raise ResearchError(f"Unsupported priority: {self.priority!r}")
        if self.probes not in ("LOW_THEN_HIGH", "HIGH_THEN_LOW"):
            raise ResearchError(f"Unsupported probes: {self.probes!r}")

    def digest(self) -> str:
        return digest(asdict(self))


@dataclass(frozen=True)
class MechPath:
    """Resolved execution path for one (asset, cost_profile)."""

    asset: str
    terms: Terms
    filters: InstrumentFilterSchedule
    cost: ExecutionCostSpec = BASE_PROXY_COST
    config: MechExecutionConfig = field(default_factory=MechExecutionConfig)

    def __post_init__(self) -> None:
        if self.asset not in SUPPORTED_ASSETS:
            raise ResearchError(f"Unsupported asset: {self.asset!r}")
        if self.filters.instrument != self.asset:
            raise ResearchError("Filter schedule instrument mismatch")

    @property
    def priority(self) -> Scenario:
        return self.config.priority

    @property
    def probes(self) -> IntrabarProbeOrder:
        return self.config.probes

    @property
    def scenario_id(self) -> str:
        return digest(
            {
                "asset": self.asset,
                "terms": asdict(self.terms),
                "cost": self.cost.as_dict(),
                "config": asdict(self.config),
            }
        )

    @property
    def execution(self) -> Execution:
        return self.cost.to_lifecycle_execution()

    def bound_ms(self, decision_ms: int, horizon_hours: int = MAX_HORIZON_HOURS) -> int:
        """Exact deterministic time bound for one decision at ``horizon_hours``."""
        if horizon_hours not in HORIZON_BARS_5M:
            raise ResearchError(f"Unsupported horizon_hours: {horizon_hours}")
        dur_bars = HORIZON_BARS_5M[horizon_hours]
        return (
            decision_ms
            + 2 * self.config.lag_ms
            + 2 * self.terms.activation_ms
            + self.terms.cancel_ms
            + (self.config.ttl_bars + 1 + dur_bars + self.config.residual_bars) * MS_5M
        )


def make_mech_path(
    asset: str,
    *,
    cost: ExecutionCostSpec = BASE_PROXY_COST,
    config: MechExecutionConfig | None = None,
) -> MechPath:
    if asset not in SUPPORTED_ASSETS:
        raise ResearchError(f"Unsupported asset {asset!r}; expected one of {SUPPORTED_ASSETS}")
    cfg = config or MechExecutionConfig()
    base = MECH_BASE_TERMS[asset]
    terms = Terms(
        tick=base.tick,
        lot=base.lot,
        initial=base.initial,
        maintenance=base.maintenance,
        activation_ms=cfg.activation_ms,
        cancel_ms=cfg.cancel_ms,
    )
    return MechPath(
        asset=asset,
        terms=terms,
        filters=MECH_ORDER_FILTER_SCHEDULES[asset],
        cost=cost,
        config=cfg,
    )


def default_cost_profiles() -> tuple[ExecutionCostSpec, ExecutionCostSpec]:
    return (BASE_PROXY_COST, ADVERSE_PROXY_COST)


@dataclass(frozen=True, slots=True)
class MechOutcome:
    """Exact Decimal execution outcome for one (asset, decision_ms, side, horizon_hours, cost)."""

    asset: str
    decision_ms: int
    side: int
    horizon_hours: int
    cost_name: str
    scenario_id: str
    status: str
    feasible: bool | None
    activation_ms: int | None
    maturity_ms: int | None
    exit_reason: str
    budget: Decimal
    planned_qty: Decimal | None = ZERO
    filled_qty: Decimal | None = ZERO
    planned_risk: Decimal | None = ZERO
    filled_risk: Decimal | None = ZERO
    peak_risk: Decimal | None = ZERO
    gross_usdt: Decimal | None = ZERO
    fees: Decimal | None = ZERO
    impact: Decimal | None = ZERO
    funding: Decimal | None = ZERO
    net_usdt: Decimal | None = ZERO
    net_r: Decimal | None = ZERO
    capital_time: Decimal | None = ZERO
    adverse_excursion: Decimal | None = ZERO
    holding_ms: int | None = 0
    first_fill_ms: int | None = None
    entry_ref: Decimal | None = None
    stop: Decimal | None = None
    cancel_requested_ms: int | None = None
    unsupported_reason: str | None = None

    def mark_unsupported(self, reason: str) -> MechOutcome:
        return MechOutcome(
            asset=self.asset,
            decision_ms=self.decision_ms,
            side=self.side,
            horizon_hours=self.horizon_hours,
            cost_name=self.cost_name,
            scenario_id=self.scenario_id,
            status="UNSUPPORTED",
            feasible=None,
            activation_ms=self.activation_ms,
            maturity_ms=None,
            exit_reason=self.exit_reason,
            budget=self.budget,
            planned_qty=None,
            filled_qty=None,
            planned_risk=None,
            filled_risk=None,
            peak_risk=None,
            gross_usdt=None,
            fees=None,
            impact=None,
            funding=None,
            net_usdt=None,
            net_r=None,
            capital_time=None,
            adverse_excursion=None,
            holding_ms=None,
            first_fill_ms=self.first_fill_ms,
            entry_ref=self.entry_ref,
            stop=self.stop,
            cancel_requested_ms=self.cancel_requested_ms,
            unsupported_reason=reason,
        )

    def with_horizon(self, horizon_hours: int) -> MechOutcome:
        return MechOutcome(
            asset=self.asset,
            decision_ms=self.decision_ms,
            side=self.side,
            horizon_hours=horizon_hours,
            cost_name=self.cost_name,
            scenario_id=self.scenario_id,
            status=self.status,
            feasible=self.feasible,
            activation_ms=self.activation_ms,
            maturity_ms=self.maturity_ms,
            exit_reason=self.exit_reason,
            budget=self.budget,
            planned_qty=self.planned_qty,
            filled_qty=self.filled_qty,
            planned_risk=self.planned_risk,
            filled_risk=self.filled_risk,
            peak_risk=self.peak_risk,
            gross_usdt=self.gross_usdt,
            fees=self.fees,
            impact=self.impact,
            funding=self.funding,
            net_usdt=self.net_usdt,
            net_r=self.net_r,
            capital_time=self.capital_time,
            adverse_excursion=self.adverse_excursion,
            holding_ms=self.holding_ms,
            first_fill_ms=self.first_fill_ms,
            entry_ref=self.entry_ref,
            stop=self.stop,
            cancel_requested_ms=self.cancel_requested_ms,
            unsupported_reason=self.unsupported_reason,
        )

    def to_cache_dict(self) -> dict[str, Any]:
        def _fmt(v: Any) -> Any:
            return str(v) if isinstance(v, Decimal) else v

        return {
            "asset": self.asset,
            "decision_ms": self.decision_ms,
            "side": self.side,
            "horizon_hours": self.horizon_hours,
            "cost_name": self.cost_name,
            "scenario_id": self.scenario_id,
            "status": self.status,
            "feasible": self.feasible,
            "activation_ms": self.activation_ms,
            "maturity_ms": self.maturity_ms,
            "exit_reason": self.exit_reason,
            "budget": _fmt(self.budget),
            "planned_qty": _fmt(self.planned_qty),
            "filled_qty": _fmt(self.filled_qty),
            "planned_risk": _fmt(self.planned_risk),
            "filled_risk": _fmt(self.filled_risk),
            "peak_risk": _fmt(self.peak_risk),
            "gross_usdt": _fmt(self.gross_usdt),
            "fees": _fmt(self.fees),
            "impact": _fmt(self.impact),
            "funding": _fmt(self.funding),
            "net_usdt": _fmt(self.net_usdt),
            "net_r": _fmt(self.net_r),
            "capital_time": _fmt(self.capital_time),
            "adverse_excursion": _fmt(self.adverse_excursion),
            "holding_ms": self.holding_ms,
            "first_fill_ms": self.first_fill_ms,
            "entry_ref": _fmt(self.entry_ref),
            "stop": _fmt(self.stop),
            "cancel_requested_ms": self.cancel_requested_ms,
            "unsupported_reason": self.unsupported_reason,
        }

    @classmethod
    def from_cache_dict(cls, raw: dict[str, Any]) -> MechOutcome:
        def _dec(v: Any) -> Decimal | None:
            return None if v is None else D(v)

        return cls(
            asset=raw["asset"],
            decision_ms=int(raw["decision_ms"]),
            side=int(raw["side"]),
            horizon_hours=int(raw["horizon_hours"]),
            cost_name=raw["cost_name"],
            scenario_id=raw["scenario_id"],
            status=raw["status"],
            feasible=raw["feasible"],
            activation_ms=raw["activation_ms"],
            maturity_ms=raw["maturity_ms"],
            exit_reason=raw["exit_reason"],
            budget=D(raw["budget"]),
            planned_qty=_dec(raw["planned_qty"]),
            filled_qty=_dec(raw["filled_qty"]),
            planned_risk=_dec(raw["planned_risk"]),
            filled_risk=_dec(raw["filled_risk"]),
            peak_risk=_dec(raw["peak_risk"]),
            gross_usdt=_dec(raw["gross_usdt"]),
            fees=_dec(raw["fees"]),
            impact=_dec(raw["impact"]),
            funding=_dec(raw["funding"]),
            net_usdt=_dec(raw["net_usdt"]),
            net_r=_dec(raw["net_r"]),
            capital_time=_dec(raw["capital_time"]),
            adverse_excursion=_dec(raw["adverse_excursion"]),
            holding_ms=raw["holding_ms"],
            first_fill_ms=raw["first_fill_ms"],
            entry_ref=_dec(raw["entry_ref"]),
            stop=_dec(raw["stop"]),
            cancel_requested_ms=raw["cancel_requested_ms"],
            unsupported_reason=raw["unsupported_reason"],
        )


@exact
def flat_mech_outcome(asset: str, decision_ms: int, horizon_hours: int, path: MechPath) -> MechOutcome:
    return MechOutcome(
        asset=asset,
        decision_ms=decision_ms,
        side=0,
        horizon_hours=horizon_hours,
        cost_name=path.cost.name,
        scenario_id=path.scenario_id,
        status="FLAT",
        feasible=True,
        activation_ms=None,
        maturity_ms=decision_ms,
        exit_reason="FLAT",
        budget=path.config.initial_cash * path.config.risk_fraction,
    )


@dataclass(frozen=True, slots=True)
class MechClockRow:
    """Strictly causal 4H-clock state & reusable feature payload for one (asset, decision_ms)."""

    asset: str
    decision_ms: int
    year: int
    perp_close: Decimal
    atr_4h: Decimal | None
    feature_available_ms: int | None
    features: dict[str, float | None]
    missing_flags: dict[str, bool]

    def raw_stop(self, side: int, stop_atr_mult: Decimal) -> Decimal | None:
        if side not in (-1, 1) or self.atr_4h is None or self.atr_4h <= ZERO:
            return None
        stop = self.perp_close - Decimal(side) * stop_atr_mult * self.atr_4h
        return stop if stop > ZERO else None

    def to_h6_row(self) -> dict[str, Any]:
        """Export as a plain H12/H6-compatible mapping with causal clocks and missingness."""
        return {
            "asset": self.asset,
            "mechanism_id": "R22_MECH_4H_CLOCK_V1",
            "episode_id": f"{self.asset}:{self.decision_ms}",
            "episode_group": f"{self.asset}:{self.decision_ms // (2 * MS_DAY)}",
            "origin_ms": self.decision_ms,
            "decision_ms": self.decision_ms,
            "feature_available_ms": self.feature_available_ms or self.decision_ms,
            "features": dict(self.features),
            "missing_flags": dict(self.missing_flags),
        }

    def to_cache_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "decision_ms": self.decision_ms,
            "year": self.year,
            "perp_close": str(self.perp_close),
            "atr_4h": None if self.atr_4h is None else str(self.atr_4h),
            "feature_available_ms": self.feature_available_ms,
            "features": dict(self.features),
            "missing_flags": dict(self.missing_flags),
        }

    @classmethod
    def from_cache_dict(cls, raw: dict[str, Any]) -> MechClockRow:
        return cls(
            asset=raw["asset"],
            decision_ms=int(raw["decision_ms"]),
            year=int(raw["year"]),
            perp_close=D(raw["perp_close"]),
            atr_4h=None if raw["atr_4h"] is None else D(raw["atr_4h"]),
            feature_available_ms=raw["feature_available_ms"],
            features=dict(raw["features"]),
            missing_flags=dict(raw["missing_flags"]),
        )
