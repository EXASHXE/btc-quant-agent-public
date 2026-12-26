"""Data models, schedules, constants, and internal state containers for L3 & V2 replays."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any, Literal

import pandas as pd

from ....dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError
from ....universe import (
    MAX_ACCOUNT_SLOT_PARTICIPATION,
    FeatureReadinessSnapshot,
    VenueStatusSnapshot,
    assert_dev_24_symbol,
)
from ..eval_harness import DEFAULT_COST_BP_PER_SIDE, HOUR_MS
from .filters import _to_dec

V2_ENGINE_VERSION: str = "step42_v2.0"
V2_LEDGER_TOLERANCE_USDT: float = 1e-8

DEFAULT_ACCOUNT_EQUITY_USDT: float = 500.0
DEFAULT_MAX_CONCURRENT_LEGS: int = 4
DEFAULT_COST_STRESS_BPS: tuple[float, ...] = (10.0, 15.0, 20.0)
EULER_GAMMA: float = 0.5772156649015329
HOURS_PER_YEAR: float = 8760.0
DAYS_PER_YEAR: float = 365.0

TieBreakMode = Literal[
    "priority_desc",
    "priority_asc",
    "symbol_asc",
    "symbol_desc",
    "sleeve_asc",
    "sleeve_desc",
]
IntrabarOrder = Literal["adverse_first", "favorable_first"]
SizingMode = Literal["fixed_notional", "vol_target", "fixed_risk_pct"]
AccountMode = Literal["ECONOMIC", "EXECUTION"]
IntentRole = Literal["alpha", "hedge", "safety", "terminal"]
RulePrecisionStatus = Literal["EXACT_HISTORICAL", "APPROXIMATE_SCENARIO"]
MarginProvenanceStatus = Literal[
    "EVIDENCED_HISTORICAL", "DOCUMENTED_DOMINATING_BOUND", "UNVERIFIED"
]


@dataclass(frozen=True, slots=True)
class SymbolFilter:
    """Binance USD-M Perp order filter and maintenance margin approximation."""

    step_size: float
    min_notional: float
    maint_margin_rate: float = 0.01


DEFAULT_ALT_FILTER = SymbolFilter(step_size=0.01, min_notional=5.0, maint_margin_rate=0.02)
BINANCE_USDM_FILTERS: dict[str, SymbolFilter] = {
    "BTCUSDT": SymbolFilter(step_size=0.001, min_notional=100.0, maint_margin_rate=0.004),
    "ETHUSDT": SymbolFilter(step_size=0.001, min_notional=20.0, maint_margin_rate=0.005),
    "SOLUSDT": SymbolFilter(step_size=0.01, min_notional=5.0, maint_margin_rate=0.010),
}


@dataclass(frozen=True, slots=True)
class L3SimulationResult:
    """Container for hourly MTM L3 simulation outputs."""

    trades: pd.DataFrame
    hourly_mtm: pd.DataFrame
    sleeve_mtm: pd.DataFrame
    skipped_orders: pd.DataFrame
    metrics: dict[str, Any]
    feasibility: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ModelRef:
    """Optional causal model timing envelope validated by the engine before Alpha decisions."""

    model_id: str
    model_version: str
    fit_cutoff_ms: int
    fit_completed_ms: int
    valid_from_ms: int
    max_label_end_ms: int
    max_label_available_ms: int
    max_training_input_available_ms: int
    model_digest: str
    expires_at_ms: int | None = None

    def validate_envelope(self) -> tuple[bool, tuple[str, ...]]:
        reasons: list[str] = []
        ts_fields = (
            ("fit_cutoff_ms", self.fit_cutoff_ms),
            ("fit_completed_ms", self.fit_completed_ms),
            ("valid_from_ms", self.valid_from_ms),
            ("max_label_end_ms", self.max_label_end_ms),
            ("max_label_available_ms", self.max_label_available_ms),
            ("max_training_input_available_ms", self.max_training_input_available_ms),
        )
        for name, val in ts_fields:
            if int(val) >= DEV_CUTOFF_MS:
                reasons.append(f"model_envelope_wall_violation:{name}")
        max_train = max(
            int(self.max_label_end_ms),
            int(self.max_label_available_ms),
            int(self.max_training_input_available_ms),
        )
        if max_train > int(self.fit_cutoff_ms):
            reasons.append("model_training_leak_past_fit_cutoff")
        if int(self.fit_cutoff_ms) > int(self.fit_completed_ms):
            reasons.append("model_completed_before_fit_cutoff")
        if int(self.fit_completed_ms) > int(self.valid_from_ms):
            reasons.append("model_valid_before_fit_completed")
        if self.expires_at_ms is not None and int(self.expires_at_ms) < int(self.valid_from_ms):
            reasons.append("model_expires_before_valid_from")
        return len(reasons) == 0, tuple(reasons)

    def validate_at_decision(self, decision_ms: int) -> tuple[bool, tuple[str, ...]]:
        ok_env, env_reasons = self.validate_envelope()
        reasons = list(env_reasons)
        dec = int(decision_ms)
        if dec >= DEV_CUTOFF_MS:
            reasons.append("decision_at_or_after_wall")
        if dec < int(self.fit_completed_ms) or dec < int(self.valid_from_ms):
            reasons.append("late_model_use")
        if self.expires_at_ms is not None and dec > int(self.expires_at_ms):
            reasons.append("expired_model_use")
        return (ok_env and len(reasons) == 0), tuple(dict.fromkeys(reasons))


@dataclass(frozen=True, slots=True)
class MarketFilterRule:
    """Explicit time-bounded market execution filter rule with full provenance (no generic guess)."""

    symbol: str
    step_size: Decimal
    tick_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal
    effective_start_ms: int
    effective_end_ms: int
    published_ms: int
    rule_source: str
    rule_hash: str
    precision_status: RulePrecisionStatus = "EXACT_HISTORICAL"
    contract_multiplier: Decimal = Decimal("1")
    price_ref_convention: Literal["asof_known_close", "tick_rounded_known_close"] = (
        "asof_known_close"
    )
    dust_policy: Literal["close_residual_to_zero", "reject_dust_residual"] = (
        "close_residual_to_zero"
    )
    reduce_only_bypasses_min_notional: bool = True

    def __post_init__(self) -> None:
        assert_dev_24_symbol(self.symbol)
        for attr in ("step_size", "tick_size", "min_qty", "max_qty", "min_notional", "contract_multiplier"):
            val = _to_dec(getattr(self, attr))
            object.__setattr__(self, attr, val)
        if self.step_size <= 0 or self.tick_size <= 0 or self.max_qty <= 0 or self.contract_multiplier <= 0:
            raise ValueError(f"Non-positive market filter parameter on {self.symbol}")
        if self.min_qty < 0 or self.min_notional < 0:
            raise ValueError(f"Negative min_qty or min_notional on {self.symbol}")
        if int(self.effective_start_ms) >= int(self.effective_end_ms):
            raise ValueError(f"Empty effective window on MarketFilterRule for {self.symbol}")
        if int(self.published_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"MarketFilterRule published_ms={self.published_ms} >= W={DEV_CUTOFF_MS}"
            )
        if not self.rule_source or not self.rule_hash:
            raise ValueError(f"MarketFilterRule for {self.symbol} requires rule_source and rule_hash")


class MarketRuleSchedule:
    """Time-varying market filter schedule with causal publication and gap disclosure."""

    def __init__(self, rules: Sequence[MarketFilterRule] = ()) -> None:
        grouped: dict[str, list[MarketFilterRule]] = {}
        for r in rules:
            grouped.setdefault(r.symbol, []).append(r)
        self._by_symbol: dict[str, tuple[MarketFilterRule, ...]] = {}
        for sym, lst in grouped.items():
            lst.sort(key=lambda r: (r.effective_start_ms, r.published_ms, r.rule_hash))
            self._by_symbol[sym] = tuple(lst)

    def rule_at(
        self, symbol: str, effective_ms: int, *, asof_ms: int | None = None
    ) -> MarketFilterRule | None:
        """Return effective published rule at effective_ms known <= asof_ms, or None (no fallback)."""
        eff = int(effective_ms)
        asof = eff if asof_ms is None else int(asof_ms)
        candidates = [
            r
            for r in self._by_symbol.get(str(symbol), ())
            if r.published_ms <= asof and r.effective_start_ms <= eff < r.effective_end_ms
        ]
        if not candidates:
            return None
        return candidates[-1]

    def multiplier_for(self, symbol: str, at_ms: int) -> float:
        r = self.rule_at(symbol, at_ms, asof_ms=at_ms)
        return float(r.contract_multiplier) if r is not None else 1.0

    def coverage_gaps(self, symbol: str, start_ms: int, end_ms: int) -> list[tuple[int, int]]:
        """Report exact [start, end) intervals lacking an effective market filter rule."""
        rules = [
            r
            for r in self._by_symbol.get(str(symbol), ())
            if r.effective_end_ms > int(start_ms) and r.effective_start_ms < int(end_ms)
        ]
        if not rules:
            return [(int(start_ms), int(end_ms))]
        cursor = int(start_ms)
        gaps: list[tuple[int, int]] = []
        for r in rules:
            if r.effective_start_ms > cursor:
                gaps.append((cursor, min(r.effective_start_ms, int(end_ms))))
            cursor = max(cursor, min(r.effective_end_ms, int(end_ms)))
        if cursor < int(end_ms):
            gaps.append((cursor, int(end_ms)))
        return gaps

    def schedule_digest(self) -> str:
        payload = {
            sym: [
                {
                    **{k: str(v) if isinstance(v, Decimal) else v for k, v in asdict(r).items()}
                }
                for r in rules
            ]
            for sym, rules in sorted(self._by_symbol.items())
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class MarginTierSpec:
    """Single notional bracket tier for initial and maintenance margin."""

    max_notional_usdt: float
    init_margin_rate: float
    maint_margin_rate: float
    maint_amount_usdt: float = 0.0

    def __post_init__(self) -> None:
        if self.max_notional_usdt <= 0.0:
            raise ValueError("max_notional_usdt must be > 0")
        if not (0.0 < self.maint_margin_rate <= self.init_margin_rate <= 1.0):
            raise ValueError(
                f"Require 0 < maint_margin_rate ({self.maint_margin_rate}) <= "
                f"init_margin_rate ({self.init_margin_rate}) <= 1"
            )
        if self.maint_amount_usdt < 0.0:
            raise ValueError("maint_amount_usdt must be >= 0")


@dataclass(frozen=True, slots=True)
class SymbolMarginSchedule:
    """Tiered margin schedule with explicit provenance (no unverified margin may certify)."""

    symbol: str
    tiers: tuple[MarginTierSpec, ...]
    provenance_status: MarginProvenanceStatus
    source_id: str
    source_hash: str
    effective_start_ms: int = 0
    effective_end_ms: int = DEV_CUTOFF_MS

    def __post_init__(self) -> None:
        assert_dev_24_symbol(self.symbol)
        if not self.tiers:
            raise ValueError(f"SymbolMarginSchedule for {self.symbol} requires >= 1 tier")
        if int(self.effective_start_ms) >= int(self.effective_end_ms):
            raise ValueError(
                f"SymbolMarginSchedule for {self.symbol} requires "
                f"effective_start_ms ({self.effective_start_ms}) < effective_end_ms ({self.effective_end_ms})"
            )
        ordered = tuple(sorted(self.tiers, key=lambda t: t.max_notional_usdt))
        object.__setattr__(self, "tiers", ordered)

    def is_effective_at(self, at_ms: int) -> bool:
        """Return True iff at_ms lies within [effective_start_ms, effective_end_ms)."""
        t = int(at_ms)
        return int(self.effective_start_ms) <= t < int(self.effective_end_ms)

    def worst_tier_margin(
        self,
        eval_notional_usdt: float,
        *,
        interval_min_notional_usdt: float | None = None,
        interval_max_notional_usdt: float | None = None,
    ) -> tuple[float, float, int]:
        """Compute conservative (init_margin, maint_margin, tier_idx) across worst applicable tier."""
        n_eval = float(eval_notional_usdt)
        if not (n_eval > 0.0):
            return 0.0, 0.0, 0
        if interval_min_notional_usdt is None:
            n_lo = n_eval
        else:
            n_lo = float(interval_min_notional_usdt)
            if not (n_lo > 0.0):
                n_lo = 0.0
        if interval_max_notional_usdt is None:
            n_hi = n_eval
        else:
            n_hi = float(interval_max_notional_usdt)
            if not (n_hi >= n_eval):
                n_hi = n_eval

        tiers = self.tiers
        t0 = tiers[0]
        if n_hi <= t0.max_notional_usdt and n_lo <= t0.max_notional_usdt:
            im0 = n_hi * t0.init_margin_rate
            mm0 = n_hi * t0.maint_margin_rate - t0.maint_amount_usdt
            return im0, (max(0.0, mm0)), 0

        worst_idx = -1
        worst_im = -1.0
        worst_mm = 0.0
        prev_cap = 0.0
        for idx, tier in enumerate(tiers):
            if n_hi > prev_cap and n_lo <= tier.max_notional_usdt:
                worst_idx = max(worst_idx, idx)
                im = n_hi * tier.init_margin_rate
                worst_im = max(worst_im, im)
                mm = n_hi * tier.maint_margin_rate - tier.maint_amount_usdt
                worst_mm = max(worst_mm, mm)
            prev_cap = tier.max_notional_usdt

        top_idx = len(tiers) - 1
        top = tiers[top_idx]
        if worst_idx < 0 or n_hi > top.max_notional_usdt:
            worst_idx = max(worst_idx, top_idx)
            im = n_hi * top.init_margin_rate
            worst_im = max(worst_im, im)
            mm = n_hi * top.maint_margin_rate - top.maint_amount_usdt
            worst_mm = max(worst_mm, mm)

        return float(worst_im), float(worst_mm), int(worst_idx)


@dataclass(frozen=True, slots=True)
class TargetOrderIntent:
    """Minimal V2 policy decision output: precommitted signed target units + metadata."""

    intent_id: str
    group_id: str
    symbol: str
    target_units: float
    decision_ms: int
    release_ms: int
    reason: str
    expiry_ms: int | None = None
    role: IntentRole = "alpha"
    sleeve: str = "default"
    cohort_id: str | None = None
    reduction_fraction: float | None = None
    reference_price: float | None = None
    initial_risk_usdt: float | None = None
    priority: float = 0.0
    supersedes_intent_id: str | None = None

    def __post_init__(self) -> None:
        assert_dev_24_symbol(self.symbol)
        if not math.isfinite(float(self.target_units)):
            raise ValueError(f"Non-finite target_units={self.target_units}")
        if int(self.decision_ms) >= DEV_CUTOFF_MS or int(self.release_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"TargetOrderIntent violates strict < W: decision={self.decision_ms}, release={self.release_ms}"
            )
        if int(self.release_ms) < int(self.decision_ms):
            raise ValueError(
                f"release_ms ({self.release_ms}) < decision_ms ({self.decision_ms})"
            )
        if self.reduction_fraction is not None and not (0.0 < float(self.reduction_fraction) <= 1.0):
            raise ValueError(
                f"reduction_fraction must be in (0, 1], got {self.reduction_fraction}"
            )


@dataclass(frozen=True, slots=True)
class PositionSnapshot:
    """Read-only snapshot of one symbol's confirmed filled position exposed to decide()."""

    symbol: str
    instrument_id: str
    signed_units: float
    avg_entry_price: float
    multiplier: float
    asof_mark_price: float
    unrealized_pnl_usdt: float
    continuous_exposure_start_ms: int | None
    exposure_age_ms: int
    role: str
    cohort_id: str | None


@dataclass(frozen=True, slots=True)
class MarginSnapshot:
    """Read-only as-of margin snapshot exposed to decide()."""

    asof_ms: int
    equity_usdt: float
    confirmed_cash_usdt: float
    usable_cash_usdt: float
    gross_notional_usdt: float
    init_margin_usdt: float
    maint_margin_usdt: float
    close_reserve_usdt: float
    maint_headroom_usdt: float
    leverage: float


@dataclass(frozen=True, slots=True)
class FilledAccountState:
    """Read-only account state exposed to decide() (strictly this account's own fills)."""

    run_id: str
    account_id: str
    account_mode: AccountMode
    asof_ms: int
    initial_capital_usdt: float
    confirmed_cash_usdt: float
    usable_cash_usdt: float
    pending_funding_debits_usdt: float
    unreleased_funding_credits_usdt: float
    positions: Mapping[str, PositionSnapshot]
    pending_targets: tuple[TargetOrderIntent, ...]
    margin_snapshot: MarginSnapshot


@dataclass(frozen=True, slots=True)
class AsofMarketView:
    """Strictly causal market snapshot exposed to decide() at decision_ms (< W)."""

    decision_ms: int
    authorized_end_ms: int
    bars_5m: Mapping[str, pd.DataFrame]
    bars_by_frame: Mapping[str, Mapping[str, pd.DataFrame]]
    reference_prices: Mapping[str, float]
    venue_status: Mapping[str, VenueStatusSnapshot]
    feature_readiness: Mapping[str, FeatureReadinessSnapshot]
    funding_features: Mapping[str, pd.DataFrame]


DecisionFn = Callable[
    [AsofMarketView, FilledAccountState, ModelRef | None],
    Sequence[TargetOrderIntent],
]
SafetyDecisionFn = Callable[
    [AsofMarketView, FilledAccountState],
    Sequence[TargetOrderIntent],
]


@dataclass(frozen=True, slots=True)
class V2ReplayConfig:
    """Configuration for one V2 shared event-driven replay."""

    run_id: str
    account_id: str
    account_mode: AccountMode
    initial_capital_usdt: float
    authorized_start_ms: int
    authorized_end_ms: int
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE
    close_reserve_bp: float | None = None
    adverse_funding_mult: float = 1.0
    funding_boundary_shift_ms: int = 0
    decision_clock_ms: int = HOUR_MS
    default_latency_ms: int = 0
    max_account_slot_participation: float = MAX_ACCOUNT_SLOT_PARTICIPATION
    require_terminal_flat: bool = True
    allow_approximate_filters: bool = True
    expose_frames: tuple[Literal["5m", "15m", "1h", "4h", "1d"], ...] = ("5m", "1h")
    data_digest: str = ""

    def __post_init__(self) -> None:
        if float(self.initial_capital_usdt) <= 0.0:
            raise ValueError("initial_capital_usdt must be > 0")
        if int(self.authorized_start_ms) >= int(self.authorized_end_ms):
            raise ValueError("authorized_start_ms must be < authorized_end_ms")
        if int(self.authorized_end_ms) > DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"authorized_end_ms={self.authorized_end_ms} > W={DEV_CUTOFF_MS}"
            )
        if float(self.cost_bp_per_side) < 0.0:
            raise ValueError("cost_bp_per_side must be >= 0")

    def effective_close_reserve_bp(self) -> float:
        if self.close_reserve_bp is not None:
            return float(self.close_reserve_bp)
        return max(float(self.cost_bp_per_side), DEFAULT_COST_BP_PER_SIDE)

    def config_digest(self) -> str:
        raw = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class TapeActionRecord:
    """Frozen intent tape entry emitted by E and replayed cleanly by G and O bridge arms."""

    tape_seq: int
    intent_id: str
    group_id: str
    symbol: str
    decision_ms: int
    release_ms: int
    expiry_ms: int | None
    role: IntentRole
    sleeve: str
    reason: str
    tape_kind: Literal["open_cohort", "add_cohort", "trim_cohort", "close_cohort", "flip_cohort"]
    cohort_id: str
    close_cohort_id: str | None
    target_units: float
    delta_units: float
    reduction_fraction: float | None
    reference_price: float | None
    initial_risk_usdt: float | None
    priority: float


@dataclass(frozen=True, slots=True)
class V2ReplayResult:
    """Complete chronological audit bundle emitted by one V2 replay."""

    engine_version: str
    run_id: str
    account_id: str
    account_mode: AccountMode
    verdict: Literal[
        "PASS", "INVALID", "UNPRICEABLE_INVALID", "SAFETY_UNVERIFIED", "UNVERIFIED_EXECUTION"
    ]
    replay_valid: bool
    certification_valid: bool
    execution_verification_status: str
    safety_verification_status: str
    terminal_status: str
    config_digest: str
    data_digest: str
    rules_digest: str
    venue_registry_digest: str
    intents: pd.DataFrame
    attempts: pd.DataFrame
    rejections: pd.DataFrame
    fills: pd.DataFrame
    funding_events: pd.DataFrame
    settlements: pd.DataFrame
    episodes: pd.DataFrame
    positions_end: pd.DataFrame
    risk_5m: pd.DataFrame
    hourly_mtm: pd.DataFrame
    violations: pd.DataFrame
    frozen_intent_tape: tuple[TapeActionRecord, ...]
    omitted_cohorts: frozenset[str]
    summary: dict[str, Any]
    reconciliation: dict[str, Any]


@dataclass(frozen=True, slots=True)
class DualAccountReplayResult:
    """Matched-capital Economic (continuous) and Execution (grid) twin replay bundle."""

    initial_capital_usdt: float
    economic: V2ReplayResult
    execution: V2ReplayResult
    first_divergent_state: dict[str, Any] | None
    comparison: dict[str, Any]


@dataclass(frozen=True, slots=True)
class AttributionBridgeResult:
    """Four-arm E / G / O / X attribution decomposition (O-E, G-O, X-G, X-E)."""

    initial_capital_usdt: float
    attribution_status: Literal["RESOLVED", "UNRESOLVED_COMBINED_RESIDUAL"]
    arm_E: V2ReplayResult
    arm_G: V2ReplayResult
    arm_O: V2ReplayResult
    arm_X: V2ReplayResult
    omission_usdt: float
    rounding_usdt: float
    state_feedback_usdt: float
    total_usdt: float
    omission_pts: float
    rounding_pts: float
    state_feedback_pts: float
    total_pts: float
    avoided_losses_usdt: float
    missed_winners_usdt: float
    reconcile_error_usdt: float
    omitted_cohorts: tuple[str, ...]


class _MutablePosition:
    """Internal mutable chronological position state for one symbol inside one account."""

    __slots__ = (
        "avg_entry_price",
        "cohort_id",
        "ep_entry_ms",
        "ep_fees",
        "ep_funding",
        "ep_initial_risk",
        "ep_max_abs_qty",
        "ep_realized_px_pnl",
        "ep_settlement_pnl",
        "ep_side",
        "ep_turnover",
        "episode_id",
        "funding_spell_violations",
        "instrument_id",
        "last_accounting_mark",
        "last_fill_price",
        "last_funding_ms",
        "multiplier",
        "qty",
        "quarantine_ms",
        "quarantined_unpriceable",
        "role",
        "role_history",
        "sleeve",
        "spell_start_ms",
        "symbol",
    )

    def __init__(self, symbol: str, instrument_id: str, multiplier: float) -> None:
        self.symbol = symbol
        self.instrument_id = instrument_id
        self.qty: float = 0.0
        self.avg_entry_price: float = 0.0
        self.multiplier: float = multiplier
        self.last_funding_ms: int = 0
        self.last_accounting_mark: float = 0.0
        self.last_fill_price: float = 0.0
        self.spell_start_ms: int | None = None
        self.quarantined_unpriceable: bool = False
        self.quarantine_ms: int | None = None
        self.funding_spell_violations: set[str] = set()
        self.role: str = "flat"
        self.role_history: list[tuple[int, str]] = []
        self.cohort_id: str | None = None
        self.sleeve: str = "default"
        self.episode_id: str | None = None
        self.ep_realized_px_pnl: float = 0.0
        self.ep_settlement_pnl: float = 0.0
        self.ep_funding: float = 0.0
        self.ep_fees: float = 0.0
        self.ep_turnover: float = 0.0
        self.ep_initial_risk: float | None = None
        self.ep_entry_ms: int | None = None
        self.ep_side: int = 0
        self.ep_max_abs_qty: float = 0.0


class _LazyCausalFrameMapping(Mapping):
    __slots__ = ("_read", "_symbols")

    def __init__(self, symbols: Sequence[str], read: Callable[[str], Any]) -> None:
        self._symbols = symbols if isinstance(symbols, tuple) else tuple(symbols)
        self._read = read

    def __len__(self) -> int:
        return len(self._symbols)

    def __iter__(self) -> Any:
        return iter(self._symbols)

    def __getitem__(self, symbol: str) -> Any:
        if symbol not in self._symbols:
            raise KeyError(symbol)
        return self._read(symbol)


class _LazyCausalFundingMapping(_LazyCausalFrameMapping):
    pass


__all__ = [
    "BINANCE_USDM_FILTERS",
    "DAYS_PER_YEAR",
    "DEFAULT_ACCOUNT_EQUITY_USDT",
    "DEFAULT_ALT_FILTER",
    "DEFAULT_COST_STRESS_BPS",
    "DEFAULT_MAX_CONCURRENT_LEGS",
    "EULER_GAMMA",
    "HOURS_PER_YEAR",
    "V2_ENGINE_VERSION",
    "V2_LEDGER_TOLERANCE_USDT",
    "AccountMode",
    "AsofMarketView",
    "AttributionBridgeResult",
    "DecisionFn",
    "DualAccountReplayResult",
    "FilledAccountState",
    "IntentRole",
    "IntrabarOrder",
    "L3SimulationResult",
    "MarginProvenanceStatus",
    "MarginSnapshot",
    "MarginTierSpec",
    "MarketFilterRule",
    "MarketRuleSchedule",
    "ModelRef",
    "PositionSnapshot",
    "RulePrecisionStatus",
    "SafetyDecisionFn",
    "SizingMode",
    "SymbolFilter",
    "SymbolMarginSchedule",
    "TapeActionRecord",
    "TargetOrderIntent",
    "TieBreakMode",
    "V2ReplayConfig",
    "V2ReplayResult",
    "_LazyCausalFrameMapping",
    "_LazyCausalFundingMapping",
    "_MutablePosition",
]
