"""Sol Amendment A4 comparator redesign for S02-V2 (RH1 Swing Short 48h V2).

Implements the versioned ``S02-V2`` (``RH1_SWING_SHORT_48H_V2``) offline
research comparator contract with a strict 3-tier estimand hierarchy:

1. **Tier 1 — Primary Exploratory Estimand**
   (``evaluate_tier1_standalone_ab_economics``):
   Standalone after-cost economics of ``S02-V2`` strictly within causally
   identified V3 States ``A`` (``ALIGNED_TREND``) and ``B``
   (``TREND_PULLBACK_CONTINUATION``), strictly separating ``DEV`` vs ``WF`` vs
   ``SYNTHETIC`` partitions (never silently pooling ``DEV`` and ``WF``) and
   excluding non-A/B trades from A/B economics while reporting their count.
2. **Tier 2 — Primary Comparative Policy Estimand**
   (``evaluate_tier2_calendar_portfolio_comparison``):
   Calendar-time portfolio comparison of ``S02-V2`` vs ``always-B2``
   (``B2_TREND_SETUP_V1``) over an identical ``EligibleWindowSpec`` (enforcing
   window, symbol, risk-budget, and cost-model parity) on a common UTC daily
   R grid, with exact millisecond time-in-market and interval-overlap metrics.
3. **Tier 3 — Secondary Diagnostic Estimand**
   (``evaluate_tier3_predetermined_episode_matching``):
   Diagnostic matching onto predetermined causal market-episode keys without
   requiring exact 5m trigger cut timestamp equality; explicitly tagged
   ``is_sole_admission_gate = False`` because exact-cut pairing as a sole gate
   is permanently abandoned under Sol Amendment A4.

Hard governance invariants enforced (fail-closed via ``ResearchError``):
- Permanent closure of H1 S01 (``S2-EXP1-S01`` / ``SIMPLE_DONCHIAN_ATR_BASELINE_V1``):
  any attempt to reference or reopen closed H1 S01 identifiers raises
  ``ResearchError``.
- Sealed Final Holdout protection: ``FINAL_HOLDOUT`` / ``SEALED_FINAL_HOLDOUT``
  partitions and timestamps overlapping the locked Package 2 holdout raise
  ``ResearchError``.
- Prior WF exposure disclosure: ``PriorExposureDisclosure`` records prior WF
  exposure and cumulative ``M_global`` baseline (20) for downstream DSR.
- Exact ``Decimal`` arithmetic under ``@exact`` (prec=40, ROUND_HALF_EVEN):
  zero binary floats, zero network or filesystem I/O, pure stdlib +
  ``quant_core`` + ``quant_research``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal

from quant_research.strategy_lab.regime_router_v3 import RegimeStateV3

from ._common import DAY, HOUR, SYMBOLS, ZERO, D, ResearchError, digest, exact, timestamp
from .costs import CostModel
from .metrics import mean, percentile, ratio, sharpe_profile
from .validation import Window, guard_research_window, package2_plan

# ---------------------------------------------------------------------------
# Versioned Identity, Governance Constants & Closed H1 S01 Protection
# ---------------------------------------------------------------------------

S02_V2_SCHEMA_VERSION = "QUANT_RESEARCH_S02_V2_COMPARATOR_V1"
S02_V2_STUDY_ID = "S02-V2"
S02_V2_STRATEGY_ID = "RH1_SWING_SHORT_48H_V2"
S02_V2_HORIZON_HOURS = 48
S02_V2_LEGACY_SUPERSEDED_IDS: tuple[str, ...] = ("S2-EXP1-S02", "RH1_SWING_SHORT_48H_V1")
ALWAYS_B2_ANCHOR_ID = "B2_TREND_SETUP_V1"

CLOSED_H1_S01_IDS: frozenset[str] = frozenset(
    {
        "S2-EXP1-S01",
        "TRIAL-V15-H1-S2-EXP1-S01",
        "SIMPLE_DONCHIAN_ATR_BASELINE_V1",
    }
)
EXACT_CUT_PAIRING_AS_SOLE_GATE_ABANDONED = True

ADMITTED_AB_REGIMES: frozenset[str] = frozenset(
    {
        RegimeStateV3.ALIGNED_TREND.value,
        RegimeStateV3.TREND_PULLBACK_CONTINUATION.value,
    }
)
_ORDERED_AB_REGIMES: tuple[str, ...] = (
    RegimeStateV3.ALIGNED_TREND.value,
    RegimeStateV3.TREND_PULLBACK_CONTINUATION.value,
)
_VALID_REGIME_V3_STATES: frozenset[str] = frozenset(state.value for state in RegimeStateV3)
_VALID_DIRECTIONS: frozenset[str] = frozenset({"LONG", "SHORT"})

TIER1_ESTIMAND_ROLE = "PRIMARY_EXPLORATORY_STANDALONE_AB"
TIER2_ESTIMAND_ROLE = "PRIMARY_COMPARATIVE_POLICY_CALENDAR_TIME"
TIER3_ESTIMAND_ROLE = "SECONDARY_DIAGNOSTIC_PREDETERMINED_EPISODE_MATCHING"

FORBIDDEN_HOLDOUT_LABELS: frozenset[str] = frozenset(
    {"FINAL_HOLDOUT", "SEALED_FINAL_HOLDOUT"}
)
ALLOWED_DEV_PARTITION_LABELS: frozenset[str] = frozenset({"DEV"})
ALLOWED_WF_PARTITION_LABELS: frozenset[str] = frozenset(
    {"WF1", "WF2", "WF3", "WF4", "WF5", "WF6"}
)
ALLOWED_REAL_PARTITION_LABELS: frozenset[str] = (
    ALLOWED_DEV_PARTITION_LABELS | ALLOWED_WF_PARTITION_LABELS
)

_CLOSED_H1_S01_IDS_UPPER: frozenset[str] = frozenset(item.upper() for item in CLOSED_H1_S01_IDS)
_CLOSED_H1_S01_SUBSTRINGS: tuple[str, ...] = (
    "S2-EXP1-S01",
    "S2_EXP1_S01",
    "SIMPLE_DONCHIAN_ATR_BASELINE",
)

_SYMBOL_RE = re.compile(r"\A[A-Z0-9]{4,20}\Z")
_ONE = D(1)
_HALF = D("0.50")
_ANNUAL_DAYS = D(365)
_NET_R_TOLERANCE = D("1e-12")
_PNL_TOLERANCE = D("1e-12")
DEFAULT_RISK_BUDGET_REL_TOLERANCE = D("0.02")
MAX_RISK_BUDGET_REL_TOLERANCE = D("0.10")
TIER2_RETURN_BASIS_REALIZED_DAILY_NET_R = "REALIZED_DAILY_NET_R"
TIER2_RETURN_BASIS_REALIZED_DAILY_NET_R_MTM_BOUNDARY = "REALIZED_DAILY_NET_R_WITH_MTM_BOUNDARY"
TIER2_OCCUPANCY_BASIS_SYMBOL_TIME = "SYMBOL_TIME_OCCUPANCY_UNWEIGHTED"

_DEFAULT_DISCLOSURE_NOTE = (
    "S02-V2 supersedes legacy S2-EXP1-S02 / RH1_SWING_SHORT_48H_V1 after abandoning "
    "exact-cut pairing as a sole admission gate under Sol Amendment A4. Prior WF1-WF6 "
    "exposure occurred under the earlier study, so DEV and WF partitions are never "
    "silently pooled and the cumulative M_global baseline (20) carries forward into "
    "downstream Deflated Sharpe Ratio (DSR) evaluation while Final Holdout remains "
    "strictly locked and untouched."
)


def assert_not_reopening_closed_h1_s01(*identifiers: str) -> None:
    """Fail closed if any identifier references permanently closed H1 S01."""
    for raw in identifiers:
        if type(raw) is not str:
            raise ResearchError(
                f"Expected string identifier for H1 S01 closure guard, got {type(raw).__name__}"
            )
        normalized = raw.strip().upper()
        if raw in CLOSED_H1_S01_IDS or normalized in _CLOSED_H1_S01_IDS_UPPER:
            raise ResearchError(
                f"Closed H1 S01 identifier forbidden (PERMANENTLY_CLOSED_L2_FAIL_NEVER_REOPEN): {raw!r}"
            )
        for forbidden in _CLOSED_H1_S01_SUBSTRINGS:
            if forbidden in normalized:
                raise ResearchError(
                    f"Closed H1 S01 reference forbidden (PERMANENTLY_CLOSED_L2_FAIL_NEVER_REOPEN): {raw!r}"
                )


# ---------------------------------------------------------------------------
# Partition Separation, Holdout Guards & Exact Value Helpers
# ---------------------------------------------------------------------------


def _is_holdout_label(label: str) -> bool:
    upper = label.strip().upper()
    if upper in FORBIDDEN_HOLDOUT_LABELS:
        return True
    alnum = re.sub(r"[^a-z0-9]", "", label.casefold())
    return "holdout" in alnum


class PartitionKind(StrEnum):
    """Allowed research partition classes (Final Holdout is strictly rejected)."""

    DEV = "DEV"
    WF = "WF"
    SYNTHETIC = "SYNTHETIC"

    @classmethod
    def _missing_(cls, value: object) -> PartitionKind:
        if isinstance(value, str) and _is_holdout_label(value):
            raise ResearchError(
                f"Sealed Final Holdout partition is strictly forbidden in S02-V2: {value!r}"
            )
        raise ResearchError(
            f"Unsupported PartitionKind {value!r}; allowed values are DEV, WF, SYNTHETIC"
        )


def _is_explicit_synthetic_label(label: str) -> bool:
    upper = label.strip().upper()
    return upper.startswith("SYNTH_") or upper.startswith("SYNTHETIC")


def _validate_partition_label(partition: object, partition_kind: PartitionKind) -> str:
    if not isinstance(partition_kind, PartitionKind):
        raise ResearchError(f"Expected PartitionKind, got {type(partition_kind).__name__}")
    if type(partition) is not str or not partition.strip():
        raise ResearchError("Partition label must be a non-empty string")
    if _is_holdout_label(partition):
        raise ResearchError(
            f"Sealed Final Holdout partition label is strictly forbidden: {partition!r}"
        )
    if partition_kind == PartitionKind.DEV:
        if partition not in ALLOWED_DEV_PARTITION_LABELS:
            raise ResearchError(
                f"Partition label {partition!r} is not in allowed DEV partition allowlist "
                f"{sorted(ALLOWED_DEV_PARTITION_LABELS)}"
            )
    elif partition_kind == PartitionKind.WF:
        if partition not in ALLOWED_WF_PARTITION_LABELS:
            raise ResearchError(
                f"Partition label {partition!r} is not in allowed WF partition allowlist "
                f"{sorted(ALLOWED_WF_PARTITION_LABELS)}"
            )
    elif partition_kind == PartitionKind.SYNTHETIC:
        if partition in ALLOWED_REAL_PARTITION_LABELS or not _is_explicit_synthetic_label(partition):
            raise ResearchError(
                f"Partition label {partition!r} is inconsistent with PartitionKind.SYNTHETIC "
                "(synthetic labels must use an explicit SYNTH_* or SYNTHETIC* prefix)"
            )
    return partition


def _infer_partition_kind_from_label(partition: str) -> PartitionKind:
    if type(partition) is not str or not partition.strip():
        raise ResearchError("Partition label must be a non-empty string")
    if _is_holdout_label(partition):
        raise ResearchError(
            f"Sealed Final Holdout partition label is strictly forbidden: {partition!r}"
        )
    if partition in ALLOWED_WF_PARTITION_LABELS or partition == PartitionKind.WF.value:
        return PartitionKind.WF
    if partition in ALLOWED_DEV_PARTITION_LABELS:
        return PartitionKind.DEV
    if _is_explicit_synthetic_label(partition):
        return PartitionKind.SYNTHETIC
    raise ResearchError(
        f"Unknown partition label {partition!r}; real partitions must be in "
        f"{sorted(ALLOWED_REAL_PARTITION_LABELS)} and synthetic labels must use SYNTH_* / SYNTHETIC*"
    )


def _require_non_empty_str(value: object, field_name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ResearchError(f"{field_name} must be a non-empty string")
    return value


def _require_exact_decimal(value: object, field_name: str) -> Decimal:
    if isinstance(value, float) or type(value) is bool or not isinstance(value, Decimal):
        raise ResearchError(f"{field_name} must be an exact Decimal (binary floats forbidden)")
    if not value.is_finite():
        raise ResearchError(f"{field_name} must be a finite Decimal")
    return value


def _require_positive_decimal(value: object, field_name: str) -> Decimal:
    val = _require_exact_decimal(value, field_name)
    if val <= ZERO:
        raise ResearchError(f"{field_name} must be strictly positive")
    return val


def _require_nonnegative_int(value: object, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise ResearchError(f"{field_name} must be a non-negative integer")
    return value


def _require_symbol(value: object, field_name: str = "symbol") -> str:
    if type(value) is not str or _SYMBOL_RE.fullmatch(value) is None:
        raise ResearchError(f"Invalid {field_name}: {value!r}")
    return value


def _format_canonical_decimal(value: Decimal) -> str:
    val = _require_exact_decimal(value, "decimal")
    if val == ZERO:
        return "0"
    text = format(val, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _canonicalize(value: object) -> Any:
    """Convert nested comparator structures to deterministic float-free JSON objects."""
    if value is None or type(value) in (bool, int, str):
        return value
    if isinstance(value, StrEnum):
        return str(value.value)
    if isinstance(value, float):
        raise ResearchError(f"Binary float forbidden in canonical research output: {value!r}")
    if isinstance(value, Decimal):
        return _format_canonical_decimal(value)
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key in sorted(value.keys()):
            if type(key) is not str:
                raise ResearchError(f"Canonical mapping keys must be str, got {type(key).__name__}")
            result[key] = _canonicalize(value[key])
        return result
    if isinstance(value, (list, tuple)):
        return [_canonicalize(item) for item in value]
    if hasattr(value, "to_canonical_dict") and callable(value.to_canonical_dict):
        return _canonicalize(value.to_canonical_dict())
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _canonicalize(getattr(value, field.name))
            for field in fields(value)
        }
    raise ResearchError(f"Unsupported canonical value type: {type(value).__name__}")


def _canonical_cost_model_dict(cost_model: CostModel) -> dict[str, Any]:
    return _canonicalize(
        {
            "maker_fee": cost_model.maker_fee,
            "taker_fee": cost_model.taker_fee,
            "entry_slippage_bps": cost_model.entry_slippage_bps,
            "exit_slippage_bps": cost_model.exit_slippage_bps,
            "entry_liquidity": cost_model.entry_liquidity,
            "target_liquidity": cost_model.target_liquidity,
            "exit_liquidity": cost_model.exit_liquidity,
        }
    )


# ---------------------------------------------------------------------------
# Prior WF Exposure Disclosure & Observation Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PriorExposureDisclosure:
    """Explicit disclosure of prior WF exposure and cumulative M_global baseline."""

    study_id: str = S02_V2_STUDY_ID
    prior_wf_exposure: bool = True
    prior_m_global_baseline: int = 20
    closed_h1_s01_status: str = "PERMANENTLY_CLOSED_L2_FAIL_NEVER_REOPEN"
    legacy_s02_redesign_reason: str = "EXACT_CUT_PAIRING_ABANDONED_AS_SOLE_GATE_UNDER_SOL_A4"
    dev_partition_label: str = "DEV (2023-11-01 to 2024-11-01)"
    wf_partition_label: str = "WF1-WF6 (2024-11-01 to 2026-05-01; PRIOR_EXPOSED_CONFIRMATORY)"
    holdout_status: str = "LOCKED_UNTOUCHED"
    disclosure_note: str = _DEFAULT_DISCLOSURE_NOTE

    def __post_init__(self) -> None:
        _require_non_empty_str(self.study_id, "study_id")
        assert_not_reopening_closed_h1_s01(self.study_id)
        if type(self.prior_wf_exposure) is not bool or not self.prior_wf_exposure:
            raise ResearchError("prior_wf_exposure must be True for S02-V2")
        if type(self.prior_m_global_baseline) is not int or self.prior_m_global_baseline < 20:
            raise ResearchError("prior_m_global_baseline must be an integer >= 20")
        if self.closed_h1_s01_status != "PERMANENTLY_CLOSED_L2_FAIL_NEVER_REOPEN":
            raise ResearchError("closed_h1_s01_status must remain PERMANENTLY_CLOSED_L2_FAIL_NEVER_REOPEN")
        _require_non_empty_str(self.legacy_s02_redesign_reason, "legacy_s02_redesign_reason")
        _require_non_empty_str(self.dev_partition_label, "dev_partition_label")
        _require_non_empty_str(self.wf_partition_label, "wf_partition_label")
        if self.holdout_status != "LOCKED_UNTOUCHED":
            raise ResearchError("holdout_status must remain LOCKED_UNTOUCHED")
        _require_non_empty_str(self.disclosure_note, "disclosure_note")

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "study_id": self.study_id,
                "prior_wf_exposure": self.prior_wf_exposure,
                "prior_m_global_baseline": self.prior_m_global_baseline,
                "closed_h1_s01_status": self.closed_h1_s01_status,
                "legacy_s02_redesign_reason": self.legacy_s02_redesign_reason,
                "dev_partition_label": self.dev_partition_label,
                "wf_partition_label": self.wf_partition_label,
                "holdout_status": self.holdout_status,
                "disclosure_note": self.disclosure_note,
            }
        )


class WindowBoundaryPolicy(StrEnum):
    """Prospective handling policy for trades relative to Tier 2 EligibleWindowSpec bounds."""

    STRICT_COMPLETE_IN_WINDOW = "STRICT_COMPLETE_IN_WINDOW"
    MARK_TO_MARKET_BOUNDARY = "MARK_TO_MARKET_BOUNDARY"


def _canonical_partition_calendar_window(
    partition: str,
    partition_kind: PartitionKind,
) -> Window | None:
    _validate_partition_label(partition, partition_kind)
    if partition_kind == PartitionKind.SYNTHETIC:
        return None
    cal_windows = package2_plan().config.calendar_windows
    if partition_kind == PartitionKind.DEV and partition in ALLOWED_DEV_PARTITION_LABELS:
        return cal_windows[0]
    if partition_kind == PartitionKind.WF and partition in ALLOWED_WF_PARTITION_LABELS:
        idx = int(partition[2:])
        if 1 <= idx <= len(cal_windows) - 2:
            return cal_windows[idx]
    raise ResearchError(
        f"Real partition label {partition!r} has no canonical calendar window in allowlist "
        f"{sorted(ALLOWED_REAL_PARTITION_LABELS)}"
    )


def _validate_partition_timestamps(
    *,
    partition: str,
    partition_kind: PartitionKind,
    start_ms: int,
    end_ms: int,
    label: str,
) -> None:
    _validate_partition_label(partition, partition_kind)
    if partition_kind == PartitionKind.SYNTHETIC:
        return
    guard_research_window(start_ms, end_ms)
    cal_win = _canonical_partition_calendar_window(partition, partition_kind)
    if cal_win is None:
        raise ResearchError(
            f"{label} real partition {partition!r} failed closed: missing canonical calendar envelope"
        )
    if not (cal_win.start_ms <= start_ms < end_ms <= cal_win.end_ms):
        raise ResearchError(
            f"{label} timestamps [{start_ms}, {end_ms}] violate canonical partition "
            f"{partition!r} envelope [{cal_win.start_ms}, {cal_win.end_ms}]"
        )


def _reconcile_trade_pnl(
    *,
    gross_pnl_usdt: Decimal,
    fees_usdt: Decimal,
    slippage_usdt: Decimal,
    funding_pnl_usdt: Decimal,
    net_pnl_usdt: Decimal,
    label: str,
) -> None:
    # funding_pnl_usdt is signed funding PnL (negative when paid, positive when received),
    # so cost_drag_usdt = fees_usdt + slippage_usdt - funding_pnl_usdt and
    # net_pnl_usdt == gross_pnl_usdt - fees_usdt - slippage_usdt + funding_pnl_usdt.
    expected_net_pnl = gross_pnl_usdt - fees_usdt - slippage_usdt + funding_pnl_usdt
    if abs(net_pnl_usdt - expected_net_pnl) > _PNL_TOLERANCE:
        raise ResearchError(
            f"{label} PnL reconciliation failed: net_pnl_usdt ({net_pnl_usdt}) != "
            f"gross_pnl_usdt - fees_usdt - slippage_usdt + funding_pnl_usdt ({expected_net_pnl})"
        )


@dataclass(frozen=True, slots=True)
class BoundaryMarkToMarket:
    """Strictly in-window mark-to-market valuation for a boundary-crossing trade."""

    trade_id: str
    mark_time_ms: int
    gross_pnl_usdt: Decimal
    fees_usdt: Decimal
    slippage_usdt: Decimal
    funding_pnl_usdt: Decimal
    net_pnl_usdt: Decimal
    initial_risk_usdt: Decimal
    net_r: Decimal
    allow_fee_rebate: bool = False

    @exact
    def __post_init__(self) -> None:
        _require_non_empty_str(self.trade_id, "trade_id")
        timestamp(self.mark_time_ms)
        if type(self.allow_fee_rebate) is not bool:
            raise ResearchError("BoundaryMarkToMarket allow_fee_rebate must be a bool")
        gross = _require_exact_decimal(self.gross_pnl_usdt, "gross_pnl_usdt")
        fees = _require_exact_decimal(self.fees_usdt, "fees_usdt")
        if fees < ZERO and not self.allow_fee_rebate:
            raise ResearchError(
                "BoundaryMarkToMarket fees_usdt must be non-negative under conservative cost mode"
            )
        slippage = _require_exact_decimal(self.slippage_usdt, "slippage_usdt")
        if slippage < ZERO:
            raise ResearchError("BoundaryMarkToMarket slippage_usdt must be non-negative")
        funding = _require_exact_decimal(self.funding_pnl_usdt, "funding_pnl_usdt")
        net_pnl = _require_exact_decimal(self.net_pnl_usdt, "net_pnl_usdt")
        initial_risk = _require_positive_decimal(self.initial_risk_usdt, "initial_risk_usdt")
        net_r = _require_exact_decimal(self.net_r, "net_r")
        _reconcile_trade_pnl(
            gross_pnl_usdt=gross,
            fees_usdt=fees,
            slippage_usdt=slippage,
            funding_pnl_usdt=funding,
            net_pnl_usdt=net_pnl,
            label=f"BoundaryMarkToMarket({self.trade_id!r})",
        )
        expected_net_r = net_pnl / initial_risk
        if abs(net_r - expected_net_r) > _NET_R_TOLERANCE:
            raise ResearchError(
                f"BoundaryMarkToMarket net_r ({net_r}) is inconsistent with "
                f"net_pnl_usdt / initial_risk_usdt ({expected_net_r})"
            )

    @property
    def cost_drag_usdt(self) -> Decimal:
        return self.fees_usdt + self.slippage_usdt - self.funding_pnl_usdt


@dataclass(frozen=True, slots=True)
class TradeObservation:
    """Exact-Decimal realized trade observation for S02-V2 comparator evaluation."""

    trade_id: str
    strategy_id: str
    symbol: str
    partition: str
    partition_kind: PartitionKind
    regime_v3_state: str
    direction: str
    decision_ms: int
    opened_ms: int
    closed_ms: int
    gross_pnl_usdt: Decimal
    fees_usdt: Decimal
    slippage_usdt: Decimal
    funding_pnl_usdt: Decimal
    net_pnl_usdt: Decimal
    initial_risk_usdt: Decimal
    net_r: Decimal
    notional_usdt: Decimal
    episode_key: str | None = None
    allow_fee_rebate: bool = False

    @exact
    def __post_init__(self) -> None:
        _require_non_empty_str(self.trade_id, "trade_id")
        _require_non_empty_str(self.strategy_id, "strategy_id")
        assert_not_reopening_closed_h1_s01(self.strategy_id)
        _require_symbol(self.symbol, "symbol")
        if type(self.allow_fee_rebate) is not bool:
            raise ResearchError("TradeObservation allow_fee_rebate must be a bool")
        _validate_partition_label(self.partition, self.partition_kind)
        if type(self.regime_v3_state) is not str or self.regime_v3_state not in _VALID_REGIME_V3_STATES:
            raise ResearchError(f"Invalid causal V3 regime state: {self.regime_v3_state!r}")
        if type(self.direction) is not str or self.direction not in _VALID_DIRECTIONS:
            raise ResearchError(f"Invalid trade direction: {self.direction!r}")
        timestamp(self.decision_ms)
        timestamp(self.opened_ms)
        timestamp(self.closed_ms)
        if self.opened_ms < self.decision_ms:
            raise ResearchError("opened_ms must be >= decision_ms")
        if self.closed_ms <= self.opened_ms:
            raise ResearchError("closed_ms must be strictly > opened_ms")
        _validate_partition_timestamps(
            partition=self.partition,
            partition_kind=self.partition_kind,
            start_ms=self.decision_ms,
            end_ms=self.closed_ms,
            label=f"TradeObservation({self.trade_id!r})",
        )
        gross_pnl = _require_exact_decimal(self.gross_pnl_usdt, "gross_pnl_usdt")
        fees = _require_exact_decimal(self.fees_usdt, "fees_usdt")
        if fees < ZERO and not self.allow_fee_rebate:
            raise ResearchError(
                "TradeObservation fees_usdt must be non-negative under conservative cost mode"
            )
        slippage = _require_exact_decimal(self.slippage_usdt, "slippage_usdt")
        if slippage < ZERO:
            raise ResearchError("slippage_usdt must be non-negative")
        funding_pnl = _require_exact_decimal(self.funding_pnl_usdt, "funding_pnl_usdt")
        net_pnl = _require_exact_decimal(self.net_pnl_usdt, "net_pnl_usdt")
        initial_risk = _require_positive_decimal(self.initial_risk_usdt, "initial_risk_usdt")
        net_r = _require_exact_decimal(self.net_r, "net_r")
        _require_positive_decimal(self.notional_usdt, "notional_usdt")
        _reconcile_trade_pnl(
            gross_pnl_usdt=gross_pnl,
            fees_usdt=fees,
            slippage_usdt=slippage,
            funding_pnl_usdt=funding_pnl,
            net_pnl_usdt=net_pnl,
            label=f"TradeObservation({self.trade_id!r})",
        )
        expected_net_r = net_pnl / initial_risk
        if abs(net_r - expected_net_r) > _NET_R_TOLERANCE:
            raise ResearchError(
                f"net_r ({net_r}) is inconsistent with net_pnl_usdt / initial_risk_usdt ({expected_net_r})"
            )
        if self.episode_key is not None:
            _require_non_empty_str(self.episode_key, "episode_key")

    @property
    def cost_drag_usdt(self) -> Decimal:
        """Total explicit cost drag in USDT (fees + slippage - signed funding PnL)."""
        return self.fees_usdt + self.slippage_usdt - self.funding_pnl_usdt

    @property
    @exact
    def hold_hours(self) -> Decimal:
        """Exact holding duration in hours."""
        return D(self.closed_ms - self.opened_ms) / HOUR

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "trade_id": self.trade_id,
                "strategy_id": self.strategy_id,
                "symbol": self.symbol,
                "partition": self.partition,
                "partition_kind": self.partition_kind.value,
                "regime_v3_state": self.regime_v3_state,
                "direction": self.direction,
                "decision_ms": self.decision_ms,
                "opened_ms": self.opened_ms,
                "closed_ms": self.closed_ms,
                "gross_pnl_usdt": self.gross_pnl_usdt,
                "fees_usdt": self.fees_usdt,
                "slippage_usdt": self.slippage_usdt,
                "funding_pnl_usdt": self.funding_pnl_usdt,
                "net_pnl_usdt": self.net_pnl_usdt,
                "initial_risk_usdt": self.initial_risk_usdt,
                "net_r": self.net_r,
                "notional_usdt": self.notional_usdt,
                "episode_key": self.episode_key,
            }
        )


@dataclass(frozen=True, slots=True)
class EligibleWindowSpec:
    """Common eligible calendar window and parity specification for Tier 2."""

    partition: str
    partition_kind: PartitionKind
    start_ms: int
    end_ms: int
    symbols: tuple[str, ...]
    initial_equity_usdt: Decimal
    risk_budget_per_trade_usdt: Decimal
    cost_model_id: str
    cost_model: CostModel

    def __post_init__(self) -> None:
        _validate_partition_label(self.partition, self.partition_kind)
        timestamp(self.start_ms)
        timestamp(self.end_ms)
        if self.end_ms <= self.start_ms:
            raise ResearchError("EligibleWindowSpec requires end_ms > start_ms")
        _validate_partition_timestamps(
            partition=self.partition,
            partition_kind=self.partition_kind,
            start_ms=self.start_ms,
            end_ms=self.end_ms,
            label="EligibleWindowSpec",
        )
        if type(self.symbols) is not tuple or not self.symbols:
            raise ResearchError("symbols must be a non-empty tuple of valid symbols")
        for sym in self.symbols:
            _require_symbol(sym, "symbols[]")
        if list(self.symbols) != sorted(set(self.symbols)):
            raise ResearchError("symbols must be sorted and unique")
        _require_positive_decimal(self.initial_equity_usdt, "initial_equity_usdt")
        _require_positive_decimal(self.risk_budget_per_trade_usdt, "risk_budget_per_trade_usdt")
        _require_non_empty_str(self.cost_model_id, "cost_model_id")
        if not isinstance(self.cost_model, CostModel):
            raise ResearchError("cost_model must be a CostModel instance")

    @property
    def window_ms(self) -> int:
        return self.end_ms - self.start_ms

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "partition": self.partition,
                "partition_kind": self.partition_kind.value,
                "start_ms": self.start_ms,
                "end_ms": self.end_ms,
                "symbols": list(self.symbols),
                "initial_equity_usdt": self.initial_equity_usdt,
                "risk_budget_per_trade_usdt": self.risk_budget_per_trade_usdt,
                "cost_model_id": self.cost_model_id,
                "cost_model": _canonical_cost_model_dict(self.cost_model),
            }
        )


# ---------------------------------------------------------------------------
# Internal Exact Metrics & Interval Geometry Helpers
# ---------------------------------------------------------------------------


def _validate_trade_sequence(
    trades: Sequence[TradeObservation],
    label: str,
    *,
    expected_strategy_id: str | None = None,
) -> tuple[TradeObservation, ...]:
    if isinstance(trades, (str, bytes)) or not isinstance(trades, Sequence):
        raise ResearchError(f"{label} must be a sequence of TradeObservation")
    seen_ids: set[str] = set()
    validated: list[TradeObservation] = []
    for item in trades:
        if not isinstance(item, TradeObservation):
            raise ResearchError(f"{label} elements must be TradeObservation instances")
        assert_not_reopening_closed_h1_s01(item.strategy_id)
        if expected_strategy_id is not None and item.strategy_id != expected_strategy_id:
            raise ResearchError(
                f"{label} trade {item.trade_id!r} has invalid strategy_id {item.strategy_id!r}; "
                f"expected exact {expected_strategy_id!r}"
            )
        if item.trade_id in seen_ids:
            raise ResearchError(f"Duplicate trade_id {item.trade_id!r} in {label}")
        seen_ids.add(item.trade_id)
        validated.append(item)
    return tuple(validated)


def _chronological_sort_key(trade: TradeObservation) -> tuple[int, int, str, str]:
    return (trade.closed_ms, trade.opened_ms, trade.symbol, trade.trade_id)


def _max_drawdown_r(trades: Sequence[TradeObservation]) -> Decimal:
    current_r = ZERO
    peak_r = ZERO
    worst_dd = ZERO
    for trade in sorted(trades, key=_chronological_sort_key):
        current_r += trade.net_r
        if current_r > peak_r:
            peak_r = current_r
        dd = peak_r - current_r
        if dd > worst_dd:
            worst_dd = dd
    return worst_dd


def _merge_intervals(intervals: Iterable[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    cleaned = sorted((start, end) for start, end in intervals if end > start)
    if not cleaned:
        return ()
    merged: list[tuple[int, int]] = []
    cur_start, cur_end = cleaned[0]
    for start, end in cleaned[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            merged.append((cur_start, cur_end))
            cur_start, cur_end = start, end
    merged.append((cur_start, cur_end))
    return tuple(merged)


def _intervals_total_ms(intervals: Sequence[tuple[int, int]]) -> int:
    return sum(end - start for start, end in intervals)


def _intersect_intervals(
    left: Sequence[tuple[int, int]],
    right: Sequence[tuple[int, int]],
) -> tuple[tuple[int, int], ...]:
    result: list[tuple[int, int]] = []
    i = 0
    j = 0
    while i < len(left) and j < len(right):
        a_start, a_end = left[i]
        b_start, b_end = right[j]
        lo = max(a_start, b_start)
        hi = min(a_end, b_end)
        if lo < hi:
            result.append((lo, hi))
        if a_end <= b_end:
            i += 1
        else:
            j += 1
    return tuple(result)


# ---------------------------------------------------------------------------
# Tier 1 — Primary Exploratory Estimand (Standalone A/B Economics)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Tier1MetricsSummary:
    """Standalone after-cost economics summary for a Tier 1 slice."""

    trade_count: int
    executable_signal_count: int | None
    fill_rate: Decimal | None
    win_rate: Decimal | None
    cumulative_net_r: Decimal
    net_expectancy_r: Decimal | None
    profit_factor_r: Decimal | None
    profit_factor_r_unbounded: bool
    gross_pnl_usdt: Decimal
    total_cost_drag_usdt: Decimal
    net_pnl_usdt: Decimal
    max_drawdown_r: Decimal
    median_hold_hours: Decimal | None

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "trade_count": self.trade_count,
                "executable_signal_count": self.executable_signal_count,
                "fill_rate": self.fill_rate,
                "win_rate": self.win_rate,
                "cumulative_net_r": self.cumulative_net_r,
                "net_expectancy_r": self.net_expectancy_r,
                "profit_factor_r": self.profit_factor_r,
                "profit_factor_r_unbounded": self.profit_factor_r_unbounded,
                "gross_pnl_usdt": self.gross_pnl_usdt,
                "total_cost_drag_usdt": self.total_cost_drag_usdt,
                "net_pnl_usdt": self.net_pnl_usdt,
                "max_drawdown_r": self.max_drawdown_r,
                "median_hold_hours": self.median_hold_hours,
            }
        )


@dataclass(frozen=True, slots=True)
class Tier1PartitionBreakdown:
    """PartitionKind-isolated Tier 1 breakdown (never mixes DEV and WF)."""

    partition_kind: PartitionKind
    partitions_observed: tuple[str, ...]
    admitted_ab_count: int
    excluded_non_ab_count: int
    excluded_non_ab_by_regime: Mapping[str, int]
    overall: Tier1MetricsSummary
    by_regime: Mapping[str, Tier1MetricsSummary]
    by_symbol: Mapping[str, Tier1MetricsSummary]
    by_partition: Mapping[str, Tier1MetricsSummary]

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "partition_kind": self.partition_kind.value,
                "partitions_observed": list(self.partitions_observed),
                "admitted_ab_count": self.admitted_ab_count,
                "excluded_non_ab_count": self.excluded_non_ab_count,
                "excluded_non_ab_by_regime": dict(self.excluded_non_ab_by_regime),
                "overall": self.overall.to_canonical_dict(),
                "by_regime": {k: v.to_canonical_dict() for k, v in self.by_regime.items()},
                "by_symbol": {k: v.to_canonical_dict() for k, v in self.by_symbol.items()},
                "by_partition": {k: v.to_canonical_dict() for k, v in self.by_partition.items()},
            }
        )


@dataclass(frozen=True, slots=True)
class Tier1StandaloneABResult:
    """Tier 1 Primary Exploratory Estimand result (strictly DEV/WF separated)."""

    partition_kinds_present: tuple[PartitionKind, ...]
    total_input_trade_count: int
    total_admitted_ab_count: int
    excluded_non_ab_count: int
    by_partition_kind: Mapping[str, Tier1PartitionBreakdown]
    estimand_role: str = TIER1_ESTIMAND_ROLE
    admitted_regimes: tuple[str, ...] = _ORDERED_AB_REGIMES
    dev_wf_silently_pooled: Literal[False] = False

    def __post_init__(self) -> None:
        if self.estimand_role != TIER1_ESTIMAND_ROLE:
            raise ResearchError(f"Invalid Tier 1 estimand_role: {self.estimand_role!r}")
        if self.dev_wf_silently_pooled is not False:
            raise ResearchError("DEV and WF partitions must never be silently pooled")

    @property
    def dev(self) -> Tier1PartitionBreakdown | None:
        return self.by_partition_kind.get(PartitionKind.DEV.value)

    @property
    def wf(self) -> Tier1PartitionBreakdown | None:
        return self.by_partition_kind.get(PartitionKind.WF.value)

    @property
    def synthetic(self) -> Tier1PartitionBreakdown | None:
        return self.by_partition_kind.get(PartitionKind.SYNTHETIC.value)

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "estimand_role": self.estimand_role,
                "admitted_regimes": list(self.admitted_regimes),
                "dev_wf_silently_pooled": self.dev_wf_silently_pooled,
                "partition_kinds_present": [kind.value for kind in self.partition_kinds_present],
                "total_input_trade_count": self.total_input_trade_count,
                "total_admitted_ab_count": self.total_admitted_ab_count,
                "excluded_non_ab_count": self.excluded_non_ab_count,
                "by_partition_kind": {
                    key: val.to_canonical_dict() for key, val in self.by_partition_kind.items()
                },
            }
        )


def _compute_tier1_summary(
    trades: Sequence[TradeObservation],
    *,
    executable_signal_count: int | None = None,
) -> Tier1MetricsSummary:
    ordered = tuple(sorted(trades, key=_chronological_sort_key))
    count = len(ordered)
    win_count = sum(1 for t in ordered if t.net_r > ZERO)
    gross_win_r = sum((t.net_r for t in ordered if t.net_r > ZERO), ZERO)
    gross_loss_r = -sum((t.net_r for t in ordered if t.net_r < ZERO), ZERO)
    cumulative_net_r = sum((t.net_r for t in ordered), ZERO)
    gross_pnl = sum((t.gross_pnl_usdt for t in ordered), ZERO)
    total_cost_drag = sum((t.cost_drag_usdt for t in ordered), ZERO)
    net_pnl = sum((t.net_pnl_usdt for t in ordered), ZERO)
    hold_hours = sorted(t.hold_hours for t in ordered)

    fill_rate = (
        ratio(D(count), executable_signal_count)
        if executable_signal_count is not None
        else None
    )
    return Tier1MetricsSummary(
        trade_count=count,
        executable_signal_count=executable_signal_count,
        fill_rate=fill_rate,
        win_rate=ratio(D(win_count), count),
        cumulative_net_r=cumulative_net_r,
        net_expectancy_r=ratio(cumulative_net_r, count),
        profit_factor_r=ratio(gross_win_r, gross_loss_r),
        profit_factor_r_unbounded=bool(gross_win_r > ZERO and gross_loss_r == ZERO),
        gross_pnl_usdt=gross_pnl,
        total_cost_drag_usdt=total_cost_drag,
        net_pnl_usdt=net_pnl,
        max_drawdown_r=_max_drawdown_r(ordered),
        median_hold_hours=percentile(hold_hours, _HALF),
    )


@exact
def evaluate_tier1_standalone_ab_economics(
    s02_trades: Sequence[TradeObservation],
    executable_signal_count_by_partition: Mapping[str, int] | None = None,
) -> Tier1StandaloneABResult:
    """Evaluate Tier 1 standalone after-cost A/B economics with strict DEV/WF separation.

    Admits ONLY causally identified V3 States ``A`` (``ALIGNED_TREND``) and
    ``B`` (``TREND_PULLBACK_CONTINUATION``). Non-A/B trades are counted in
    ``excluded_non_ab_count`` and never enter A/B economics.
    """
    validated_trades = _validate_trade_sequence(
        s02_trades, "s02_trades", expected_strategy_id=S02_V2_STRATEGY_ID
    )

    signal_counts: dict[str, int] = {}
    if executable_signal_count_by_partition is not None:
        if not isinstance(executable_signal_count_by_partition, Mapping):
            raise ResearchError("executable_signal_count_by_partition must be a Mapping")
        for part_key, count_val in executable_signal_count_by_partition.items():
            _require_non_empty_str(part_key, "executable_signal_count_by_partition key")
            if _is_holdout_label(part_key):
                raise ResearchError(
                    f"Sealed Final Holdout partition forbidden in signal counts: {part_key!r}"
                )
            _require_nonnegative_int(count_val, f"executable_signal_count_by_partition[{part_key!r}]")
            signal_counts[part_key] = count_val

    grouped_by_kind: dict[PartitionKind, list[TradeObservation]] = defaultdict(list)
    observed_kind_by_partition: dict[str, PartitionKind] = {}
    for trade in validated_trades:
        prior_kind = observed_kind_by_partition.get(trade.partition)
        if prior_kind is not None and prior_kind != trade.partition_kind:
            raise ResearchError(
                f"Partition {trade.partition!r} tagged with conflicting PartitionKinds: "
                f"{prior_kind.value} vs {trade.partition_kind.value}"
            )
        observed_kind_by_partition[trade.partition] = trade.partition_kind
        grouped_by_kind[trade.partition_kind].append(trade)

    kind_order = (PartitionKind.DEV, PartitionKind.WF, PartitionKind.SYNTHETIC)
    present_kinds = tuple(kind for kind in kind_order if kind in grouped_by_kind)

    breakdowns: dict[str, Tier1PartitionBreakdown] = {}
    total_admitted = 0
    total_excluded = 0

    for kind in present_kinds:
        kind_trades = grouped_by_kind[kind]
        admitted: list[TradeObservation] = []
        excluded_counts: dict[str, int] = defaultdict(int)
        partitions_in_kind: set[str] = set()
        for trade in kind_trades:
            partitions_in_kind.add(trade.partition)
            if trade.regime_v3_state in ADMITTED_AB_REGIMES:
                admitted.append(trade)
            else:
                excluded_counts[trade.regime_v3_state] += 1

        admitted_count = len(admitted)
        excluded_count = len(kind_trades) - admitted_count
        total_admitted += admitted_count
        total_excluded += excluded_count

        sorted_partitions = tuple(sorted(partitions_in_kind))

        # Aggregate executable signal counts strictly within this PartitionKind.
        kind_signal_total: int | None = None
        matching_signal_keys = [
            key
            for key in signal_counts
            if observed_kind_by_partition.get(key, _infer_partition_kind_from_label(key)) == kind
        ]
        if matching_signal_keys:
            if len(matching_signal_keys) > 1 and kind.value in matching_signal_keys:
                raise ResearchError(
                    f"Ambiguous executable_signal_count_by_partition keys for {kind.value}: "
                    f"cannot mix aggregate key {kind.value!r} with granular partition keys"
                )
            kind_signal_total = sum(signal_counts[key] for key in matching_signal_keys)

        overall_summary = _compute_tier1_summary(
            admitted,
            executable_signal_count=kind_signal_total,
        )

        regime_buckets: dict[str, list[TradeObservation]] = {
            regime: [] for regime in _ORDERED_AB_REGIMES
        }
        symbol_buckets: dict[str, list[TradeObservation]] = defaultdict(list)
        partition_buckets: dict[str, list[TradeObservation]] = {
            part: [] for part in sorted_partitions
        }
        for trade in admitted:
            regime_buckets[trade.regime_v3_state].append(trade)
            symbol_buckets[trade.symbol].append(trade)
            partition_buckets[trade.partition].append(trade)

        by_regime = MappingProxyType(
            {
                regime: _compute_tier1_summary(regime_buckets[regime])
                for regime in _ORDERED_AB_REGIMES
            }
        )
        by_symbol = MappingProxyType(
            {
                sym: _compute_tier1_summary(symbol_buckets[sym])
                for sym in sorted(symbol_buckets)
            }
        )
        by_partition = MappingProxyType(
            {
                part: _compute_tier1_summary(
                    partition_buckets[part],
                    executable_signal_count=signal_counts.get(part),
                )
                for part in sorted_partitions
            }
        )
        frozen_excluded = MappingProxyType(
            {regime: excluded_counts[regime] for regime in sorted(excluded_counts)}
        )

        breakdowns[kind.value] = Tier1PartitionBreakdown(
            partition_kind=kind,
            partitions_observed=sorted_partitions,
            admitted_ab_count=admitted_count,
            excluded_non_ab_count=excluded_count,
            excluded_non_ab_by_regime=frozen_excluded,
            overall=overall_summary,
            by_regime=by_regime,
            by_symbol=by_symbol,
            by_partition=by_partition,
        )

    return Tier1StandaloneABResult(
        partition_kinds_present=present_kinds,
        total_input_trade_count=len(validated_trades),
        total_admitted_ab_count=total_admitted,
        excluded_non_ab_count=total_excluded,
        by_partition_kind=MappingProxyType(breakdowns),
    )


# ---------------------------------------------------------------------------
# Tier 2 — Primary Comparative Policy Estimand (Calendar-Time Portfolio)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Tier2PolicyMetrics:
    """Realized daily net-R and symbol-time occupancy metrics over an EligibleWindowSpec.

    Metrics are explicitly labeled as realized daily net-R (NOT marked-to-market daily
    portfolio equity) and unweighted symbol-time occupancy (NOT capital-weighted cash
    fraction).
    """

    strategy_ids_observed: tuple[str, ...]
    trade_count: int
    cumulative_net_r: Decimal
    net_expectancy_r: Decimal | None
    realized_daily_mean_r: Decimal | None
    realized_daily_sharpe_profile: Mapping[str, Any]
    realized_daily_sharpe: Decimal | None
    max_drawdown_r: Decimal
    gross_pnl_usdt: Decimal
    total_cost_drag_usdt: Decimal
    net_pnl_usdt: Decimal
    active_exposure_ms: int
    portfolio_any_active_ms: int
    symbol_time_occupancy_fraction: Decimal
    symbol_time_unoccupied_fraction: Decimal
    portfolio_any_active_time_fraction: Decimal
    excluded_non_ab_count: int = 0
    boundary_censored_trade_count: int = 0
    return_basis: str = TIER2_RETURN_BASIS_REALIZED_DAILY_NET_R
    occupancy_basis: str = TIER2_OCCUPANCY_BASIS_SYMBOL_TIME

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "return_basis": self.return_basis,
                "occupancy_basis": self.occupancy_basis,
                "strategy_ids_observed": list(self.strategy_ids_observed),
                "trade_count": self.trade_count,
                "excluded_non_ab_count": self.excluded_non_ab_count,
                "boundary_censored_trade_count": self.boundary_censored_trade_count,
                "cumulative_net_r": self.cumulative_net_r,
                "net_expectancy_r": self.net_expectancy_r,
                "realized_daily_mean_r": self.realized_daily_mean_r,
                "realized_daily_sharpe_profile": dict(self.realized_daily_sharpe_profile),
                "realized_daily_sharpe": self.realized_daily_sharpe,
                "max_drawdown_r": self.max_drawdown_r,
                "gross_pnl_usdt": self.gross_pnl_usdt,
                "total_cost_drag_usdt": self.total_cost_drag_usdt,
                "net_pnl_usdt": self.net_pnl_usdt,
                "active_exposure_ms": self.active_exposure_ms,
                "portfolio_any_active_ms": self.portfolio_any_active_ms,
                "symbol_time_occupancy_fraction": self.symbol_time_occupancy_fraction,
                "symbol_time_unoccupied_fraction": self.symbol_time_unoccupied_fraction,
                "portfolio_any_active_time_fraction": self.portfolio_any_active_time_fraction,
            }
        )


@dataclass(frozen=True, slots=True)
class Tier2CalendarPortfolioResult:
    """Tier 2 Primary Comparative Policy Estimand: S02-V2 vs always-B2 on calendar time."""

    window: EligibleWindowSpec
    calendar_days: int
    day_indices: tuple[int, ...]
    s02_realized_daily_r: tuple[Decimal, ...]
    b2_realized_daily_r: tuple[Decimal, ...]
    delta_realized_daily_r: tuple[Decimal, ...]
    s02: Tier2PolicyMetrics
    b2: Tier2PolicyMetrics
    delta_cumulative_net_r: Decimal
    delta_realized_daily_mean_r: Decimal | None
    delta_realized_daily_sharpe_profile: Mapping[str, Any]
    delta_realized_daily_sharpe: Decimal | None
    delta_max_drawdown_r: Decimal
    delta_total_cost_drag_usdt: Decimal
    overlap_same_symbol_ms: int
    overlap_same_symbol_fraction: Decimal
    overlap_portfolio_ms: int
    overlap_portfolio_fraction: Decimal
    s02_excluded_non_ab_count: int = 0
    s02_excluded_non_ab_by_regime: Mapping[str, int] = MappingProxyType({})
    boundary_policy: WindowBoundaryPolicy = WindowBoundaryPolicy.STRICT_COMPLETE_IN_WINDOW
    return_basis: str = TIER2_RETURN_BASIS_REALIZED_DAILY_NET_R
    occupancy_basis: str = TIER2_OCCUPANCY_BASIS_SYMBOL_TIME
    estimand_role: str = TIER2_ESTIMAND_ROLE
    parity_verified: Literal[True] = True

    def __post_init__(self) -> None:
        if self.estimand_role != TIER2_ESTIMAND_ROLE:
            raise ResearchError(f"Invalid Tier 2 estimand_role: {self.estimand_role!r}")
        if self.parity_verified is not True:
            raise ResearchError("Tier 2 requires verified policy parity")
        if not isinstance(self.boundary_policy, WindowBoundaryPolicy):
            raise ResearchError("boundary_policy must be a WindowBoundaryPolicy")

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "estimand_role": self.estimand_role,
                "parity_verified": self.parity_verified,
                "boundary_policy": self.boundary_policy.value,
                "return_basis": self.return_basis,
                "occupancy_basis": self.occupancy_basis,
                "window": self.window.to_canonical_dict(),
                "calendar_days": self.calendar_days,
                "day_indices": list(self.day_indices),
                "s02_realized_daily_r": list(self.s02_realized_daily_r),
                "b2_realized_daily_r": list(self.b2_realized_daily_r),
                "delta_realized_daily_r": list(self.delta_realized_daily_r),
                "s02": self.s02.to_canonical_dict(),
                "b2": self.b2.to_canonical_dict(),
                "s02_excluded_non_ab_count": self.s02_excluded_non_ab_count,
                "s02_excluded_non_ab_by_regime": dict(self.s02_excluded_non_ab_by_regime),
                "delta_cumulative_net_r": self.delta_cumulative_net_r,
                "delta_realized_daily_mean_r": self.delta_realized_daily_mean_r,
                "delta_realized_daily_sharpe_profile": dict(
                    self.delta_realized_daily_sharpe_profile
                ),
                "delta_realized_daily_sharpe": self.delta_realized_daily_sharpe,
                "delta_max_drawdown_r": self.delta_max_drawdown_r,
                "delta_total_cost_drag_usdt": self.delta_total_cost_drag_usdt,
                "overlap_same_symbol_ms": self.overlap_same_symbol_ms,
                "overlap_same_symbol_fraction": self.overlap_same_symbol_fraction,
                "overlap_portfolio_ms": self.overlap_portfolio_ms,
                "overlap_portfolio_fraction": self.overlap_portfolio_fraction,
            }
        )


def _validate_window_trades(
    trades: tuple[TradeObservation, ...],
    window: EligibleWindowSpec,
    label: str,
    *,
    boundary_policy: WindowBoundaryPolicy,
    boundary_marks: Mapping[str, BoundaryMarkToMarket],
    risk_budget_rel_tolerance: Decimal,
) -> None:
    symbol_set = set(window.symbols)
    max_risk_deviation = window.risk_budget_per_trade_usdt * risk_budget_rel_tolerance
    for trade in trades:
        if trade.partition != window.partition or trade.partition_kind != window.partition_kind:
            raise ResearchError(
                f"{label} trade {trade.trade_id!r} partition ({trade.partition!r}, "
                f"{trade.partition_kind.value}) does not match eligible window "
                f"({window.partition!r}, {window.partition_kind.value})"
            )
        if trade.symbol not in symbol_set:
            raise ResearchError(
                f"{label} trade {trade.trade_id!r} symbol {trade.symbol!r} "
                f"is outside eligible window symbols {window.symbols!r}"
            )
        if abs(trade.initial_risk_usdt - window.risk_budget_per_trade_usdt) > max_risk_deviation:
            raise ResearchError(
                f"{label} trade {trade.trade_id!r} initial_risk_usdt={trade.initial_risk_usdt} "
                f"violates declared risk_budget_per_trade_usdt={window.risk_budget_per_trade_usdt} "
                f"(max relative tolerance {risk_budget_rel_tolerance})"
            )
        if not (window.start_ms <= trade.decision_ms < window.end_ms):
            raise ResearchError(
                f"{label} trade {trade.trade_id!r} decision_ms={trade.decision_ms} "
                f"is outside eligible window [{window.start_ms}, {window.end_ms})"
            )
        if not (window.start_ms <= trade.opened_ms < window.end_ms):
            raise ResearchError(
                f"{label} trade {trade.trade_id!r} opened_ms={trade.opened_ms} "
                f"is outside eligible window [{window.start_ms}, {window.end_ms})"
            )
        if trade.closed_ms > window.end_ms:
            if boundary_policy is WindowBoundaryPolicy.STRICT_COMPLETE_IN_WINDOW:
                raise ResearchError(
                    f"{label} trade {trade.trade_id!r} closes after window end "
                    f"(closed_ms={trade.closed_ms} > window.end_ms={window.end_ms}); "
                    "post-window realized PnL cannot be credited inside the evaluation window"
                )
            mark = boundary_marks.get(trade.trade_id)
            if mark is None:
                raise ResearchError(
                    f"{label} boundary-crossing trade {trade.trade_id!r} requires an explicit "
                    "in-window BoundaryMarkToMarket under MARK_TO_MARKET_BOUNDARY"
                )
            if not isinstance(mark, BoundaryMarkToMarket) or mark.trade_id != trade.trade_id:
                raise ResearchError(
                    f"{label} invalid BoundaryMarkToMarket for trade {trade.trade_id!r}"
                )
            if mark.initial_risk_usdt != trade.initial_risk_usdt:
                raise ResearchError(
                    f"{label} BoundaryMarkToMarket initial_risk_usdt mismatch for {trade.trade_id!r}"
                )
            if not (trade.opened_ms <= mark.mark_time_ms <= window.end_ms):
                raise ResearchError(
                    f"{label} BoundaryMarkToMarket mark_time_ms={mark.mark_time_ms} for "
                    f"{trade.trade_id!r} must lie within [opened_ms={trade.opened_ms}, "
                    f"window.end_ms={window.end_ms}]"
                )


def _realization_day_for_in_window_close(close_or_mark_ms: int, end_ms: int, end_day: int) -> int:
    if close_or_mark_ms > end_ms:
        raise ResearchError(
            f"Realization timestamp {close_or_mark_ms} exceeds window.end_ms={end_ms}"
        )
    if close_or_mark_ms == end_ms:
        return end_day
    return close_or_mark_ms // DAY


def _build_policy_calendar_metrics(
    trades: tuple[TradeObservation, ...],
    window: EligibleWindowSpec,
    day_indices: tuple[int, ...],
    annual_scale: Decimal,
    *,
    boundary_marks: Mapping[str, BoundaryMarkToMarket],
    return_basis: str,
    excluded_non_ab_count: int = 0,
) -> tuple[
    tuple[Decimal, ...],
    Tier2PolicyMetrics,
    dict[str, tuple[tuple[int, int], ...]],
    tuple[tuple[int, int], ...],
]:
    end_day = day_indices[-1]
    daily_bucket: dict[int, Decimal] = defaultdict(lambda: ZERO)
    symbol_raw_intervals: dict[str, list[tuple[int, int]]] = {sym: [] for sym in window.symbols}
    all_raw_intervals: list[tuple[int, int]] = []
    effective_events: list[tuple[int, int, str, str, Decimal]] = []
    boundary_censored = 0
    cumulative_net_r = ZERO
    gross_pnl = ZERO
    total_cost_drag = ZERO
    net_pnl = ZERO

    for trade in trades:
        if trade.closed_ms > window.end_ms:
            mark = boundary_marks[trade.trade_id]
            eff_close_ms = mark.mark_time_ms
            eff_net_r = mark.net_r
            eff_gross = mark.gross_pnl_usdt
            eff_cost = mark.cost_drag_usdt
            eff_net = mark.net_pnl_usdt
            boundary_censored += 1
        else:
            eff_close_ms = trade.closed_ms
            eff_net_r = trade.net_r
            eff_gross = trade.gross_pnl_usdt
            eff_cost = trade.cost_drag_usdt
            eff_net = trade.net_pnl_usdt

        day = _realization_day_for_in_window_close(eff_close_ms, window.end_ms, end_day)
        daily_bucket[day] += eff_net_r
        cumulative_net_r += eff_net_r
        gross_pnl += eff_gross
        total_cost_drag += eff_cost
        net_pnl += eff_net
        effective_events.append((eff_close_ms, trade.opened_ms, trade.symbol, trade.trade_id, eff_net_r))

        clipped = (
            max(trade.opened_ms, window.start_ms),
            min(eff_close_ms, window.end_ms),
        )
        if clipped[1] > clipped[0]:
            symbol_raw_intervals[trade.symbol].append(clipped)
            all_raw_intervals.append(clipped)

    realized_daily_r = tuple(daily_bucket[day] for day in day_indices)
    profile = MappingProxyType(sharpe_profile(realized_daily_r, day_indices=day_indices))
    raw_sharpe = profile["sharpe"]
    annual_sharpe = None if raw_sharpe is None else raw_sharpe * annual_scale

    current_r = ZERO
    peak_r = ZERO
    worst_dd = ZERO
    for _, _, _, _, eff_net_r in sorted(effective_events):
        current_r += eff_net_r
        if current_r > peak_r:
            peak_r = current_r
        dd = peak_r - current_r
        if dd > worst_dd:
            worst_dd = dd

    merged_by_symbol: dict[str, tuple[tuple[int, int], ...]] = {
        sym: _merge_intervals(symbol_raw_intervals[sym]) for sym in window.symbols
    }
    active_exposure_ms = sum(_intervals_total_ms(merged_by_symbol[sym]) for sym in window.symbols)
    portfolio_any_active_intervals = _merge_intervals(all_raw_intervals)
    portfolio_any_active_ms = _intervals_total_ms(portfolio_any_active_intervals)

    symbol_window_capacity_ms = D(window.window_ms * len(window.symbols))
    symbol_time_occupancy_fraction = D(active_exposure_ms) / symbol_window_capacity_ms
    symbol_time_unoccupied_fraction = _ONE - symbol_time_occupancy_fraction
    portfolio_any_active_time_fraction = D(portfolio_any_active_ms) / D(window.window_ms)

    metrics = Tier2PolicyMetrics(
        strategy_ids_observed=tuple(sorted({t.strategy_id for t in trades})),
        trade_count=len(trades),
        cumulative_net_r=cumulative_net_r,
        net_expectancy_r=ratio(cumulative_net_r, len(trades)),
        realized_daily_mean_r=mean(realized_daily_r),
        realized_daily_sharpe_profile=profile,
        realized_daily_sharpe=annual_sharpe,
        max_drawdown_r=worst_dd,
        gross_pnl_usdt=gross_pnl,
        total_cost_drag_usdt=total_cost_drag,
        net_pnl_usdt=net_pnl,
        active_exposure_ms=active_exposure_ms,
        portfolio_any_active_ms=portfolio_any_active_ms,
        symbol_time_occupancy_fraction=symbol_time_occupancy_fraction,
        symbol_time_unoccupied_fraction=symbol_time_unoccupied_fraction,
        portfolio_any_active_time_fraction=portfolio_any_active_time_fraction,
        excluded_non_ab_count=excluded_non_ab_count,
        boundary_censored_trade_count=boundary_censored,
        return_basis=return_basis,
        occupancy_basis=TIER2_OCCUPANCY_BASIS_SYMBOL_TIME,
    )
    return realized_daily_r, metrics, merged_by_symbol, portfolio_any_active_intervals


@exact
def evaluate_tier2_calendar_portfolio_comparison(
    window: EligibleWindowSpec,
    s02_trades: Sequence[TradeObservation],
    b2_trades: Sequence[TradeObservation],
    *,
    s02_risk_budget_usdt: Decimal | None = None,
    b2_risk_budget_usdt: Decimal | None = None,
    s02_cost_model: CostModel | None = None,
    b2_cost_model: CostModel | None = None,
    s02_window: EligibleWindowSpec | None = None,
    b2_window: EligibleWindowSpec | None = None,
    boundary_policy: WindowBoundaryPolicy = WindowBoundaryPolicy.STRICT_COMPLETE_IN_WINDOW,
    boundary_marks: Mapping[str, BoundaryMarkToMarket] | None = None,
    risk_budget_rel_tolerance: Decimal = DEFAULT_RISK_BUDGET_REL_TOLERANCE,
) -> Tier2CalendarPortfolioResult:
    """Evaluate Tier 2 calendar-time policy comparison of S02-V2 vs always-B2.

    Enforces exact candidate/control ``strategy_id`` validation, trade-level
    initial-risk normalization against ``window.risk_budget_per_trade_usdt``,
    prospective boundary handling (never crediting post-window realized PnL inside
    the evaluation window), and causal A/B regime admission on S02-V2 trades.
    """
    if not isinstance(window, EligibleWindowSpec):
        raise ResearchError("window must be an EligibleWindowSpec instance")
    if not isinstance(boundary_policy, WindowBoundaryPolicy):
        raise ResearchError("boundary_policy must be a WindowBoundaryPolicy instance")
    tol = _require_exact_decimal(risk_budget_rel_tolerance, "risk_budget_rel_tolerance")
    if not (ZERO <= tol <= MAX_RISK_BUDGET_REL_TOLERANCE):
        raise ResearchError(
            f"risk_budget_rel_tolerance must lie in [0, {MAX_RISK_BUDGET_REL_TOLERANCE}]"
        )
    marks_map: Mapping[str, BoundaryMarkToMarket] = (
        MappingProxyType({}) if boundary_marks is None else boundary_marks
    )
    if not isinstance(marks_map, Mapping):
        raise ResearchError("boundary_marks must be a Mapping[str, BoundaryMarkToMarket]")

    if s02_window is not None:
        if not isinstance(s02_window, EligibleWindowSpec) or s02_window != window:
            raise ResearchError("S02 window violates EligibleWindowSpec parity")
    if b2_window is not None:
        if not isinstance(b2_window, EligibleWindowSpec) or b2_window != window:
            raise ResearchError("always-B2 window violates EligibleWindowSpec parity")

    eff_s02_risk = (
        window.risk_budget_per_trade_usdt
        if s02_risk_budget_usdt is None
        else _require_positive_decimal(s02_risk_budget_usdt, "s02_risk_budget_usdt")
    )
    eff_b2_risk = (
        window.risk_budget_per_trade_usdt
        if b2_risk_budget_usdt is None
        else _require_positive_decimal(b2_risk_budget_usdt, "b2_risk_budget_usdt")
    )
    if eff_s02_risk != window.risk_budget_per_trade_usdt or eff_b2_risk != window.risk_budget_per_trade_usdt:
        raise ResearchError(
            "Risk budget parity violation: S02-V2, always-B2, and EligibleWindowSpec "
            "must share an identical risk_budget_per_trade_usdt"
        )

    eff_s02_cost = window.cost_model if s02_cost_model is None else s02_cost_model
    eff_b2_cost = window.cost_model if b2_cost_model is None else b2_cost_model
    if not isinstance(eff_s02_cost, CostModel) or not isinstance(eff_b2_cost, CostModel):
        raise ResearchError("s02_cost_model and b2_cost_model must be CostModel instances")
    if eff_s02_cost != window.cost_model or eff_b2_cost != window.cost_model:
        raise ResearchError(
            "Cost model parity violation: S02-V2, always-B2, and EligibleWindowSpec "
            "must share an identical CostModel"
        )

    validated_s02 = _validate_trade_sequence(
        s02_trades, "s02_trades", expected_strategy_id=S02_V2_STRATEGY_ID
    )
    validated_b2 = _validate_trade_sequence(
        b2_trades, "b2_trades", expected_strategy_id=ALWAYS_B2_ANCHOR_ID
    )
    _validate_window_trades(
        validated_s02,
        window,
        "s02_trades",
        boundary_policy=boundary_policy,
        boundary_marks=marks_map,
        risk_budget_rel_tolerance=tol,
    )
    _validate_window_trades(
        validated_b2,
        window,
        "b2_trades",
        boundary_policy=boundary_policy,
        boundary_marks=marks_map,
        risk_budget_rel_tolerance=tol,
    )

    # Enforce causal A/B regime admission on Tier 2 S02 trades.
    admitted_s02_list: list[TradeObservation] = []
    excluded_s02_by_regime: dict[str, int] = defaultdict(int)
    for trade in validated_s02:
        if trade.regime_v3_state in ADMITTED_AB_REGIMES:
            admitted_s02_list.append(trade)
        else:
            excluded_s02_by_regime[trade.regime_v3_state] += 1
    admitted_s02 = tuple(admitted_s02_list)
    s02_excluded_non_ab_count = len(validated_s02) - len(admitted_s02)
    frozen_s02_excluded = MappingProxyType(
        {regime: excluded_s02_by_regime[regime] for regime in sorted(excluded_s02_by_regime)}
    )

    day_indices = tuple(range(window.start_ms // DAY, (window.end_ms - 1) // DAY + 1))
    annual_scale = _ANNUAL_DAYS.sqrt()
    return_basis = (
        TIER2_RETURN_BASIS_REALIZED_DAILY_NET_R_MTM_BOUNDARY
        if boundary_policy is WindowBoundaryPolicy.MARK_TO_MARKET_BOUNDARY
        else TIER2_RETURN_BASIS_REALIZED_DAILY_NET_R
    )

    s02_daily_r, s02_metrics, s02_by_sym, s02_any_active = _build_policy_calendar_metrics(
        admitted_s02,
        window,
        day_indices,
        annual_scale,
        boundary_marks=marks_map,
        return_basis=return_basis,
        excluded_non_ab_count=s02_excluded_non_ab_count,
    )
    b2_daily_r, b2_metrics, b2_by_sym, b2_any_active = _build_policy_calendar_metrics(
        validated_b2,
        window,
        day_indices,
        annual_scale,
        boundary_marks=marks_map,
        return_basis=return_basis,
        excluded_non_ab_count=0,
    )

    delta_daily_r = tuple(s - b for s, b in zip(s02_daily_r, b2_daily_r, strict=True))
    delta_profile = MappingProxyType(sharpe_profile(delta_daily_r, day_indices=day_indices))
    delta_raw_sharpe = delta_profile["sharpe"]
    delta_annual_sharpe = None if delta_raw_sharpe is None else delta_raw_sharpe * annual_scale

    overlap_same_symbol_ms = sum(
        _intervals_total_ms(_intersect_intervals(s02_by_sym[sym], b2_by_sym[sym]))
        for sym in window.symbols
    )
    overlap_same_symbol_fraction = D(overlap_same_symbol_ms) / D(
        window.window_ms * len(window.symbols)
    )
    overlap_portfolio_ms = _intervals_total_ms(
        _intersect_intervals(s02_any_active, b2_any_active)
    )
    overlap_portfolio_fraction = D(overlap_portfolio_ms) / D(window.window_ms)

    return Tier2CalendarPortfolioResult(
        window=window,
        calendar_days=len(day_indices),
        day_indices=day_indices,
        s02_realized_daily_r=s02_daily_r,
        b2_realized_daily_r=b2_daily_r,
        delta_realized_daily_r=delta_daily_r,
        s02=s02_metrics,
        b2=b2_metrics,
        delta_cumulative_net_r=s02_metrics.cumulative_net_r - b2_metrics.cumulative_net_r,
        delta_realized_daily_mean_r=mean(delta_daily_r),
        delta_realized_daily_sharpe_profile=delta_profile,
        delta_realized_daily_sharpe=delta_annual_sharpe,
        delta_max_drawdown_r=s02_metrics.max_drawdown_r - b2_metrics.max_drawdown_r,
        delta_total_cost_drag_usdt=s02_metrics.total_cost_drag_usdt - b2_metrics.total_cost_drag_usdt,
        overlap_same_symbol_ms=overlap_same_symbol_ms,
        overlap_same_symbol_fraction=overlap_same_symbol_fraction,
        overlap_portfolio_ms=overlap_portfolio_ms,
        overlap_portfolio_fraction=overlap_portfolio_fraction,
        s02_excluded_non_ab_count=s02_excluded_non_ab_count,
        s02_excluded_non_ab_by_regime=frozen_s02_excluded,
        boundary_policy=boundary_policy,
        return_basis=return_basis,
        occupancy_basis=TIER2_OCCUPANCY_BASIS_SYMBOL_TIME,
    )


# ---------------------------------------------------------------------------
# Tier 3 — Secondary Diagnostic Estimand (Predetermined Episode Matching)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EpisodeComparisonSummary:
    """Per-episode diagnostic summary for a predetermined market episode."""

    episode_key: str
    status: str
    s02_trade_count: int
    b2_trade_count: int
    s02_net_r: Decimal | None
    b2_net_r: Decimal | None
    diff_r: Decimal | None

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "episode_key": self.episode_key,
                "status": self.status,
                "s02_trade_count": self.s02_trade_count,
                "b2_trade_count": self.b2_trade_count,
                "s02_net_r": self.s02_net_r,
                "b2_net_r": self.b2_net_r,
                "diff_r": self.diff_r,
            }
        )


@dataclass(frozen=True, slots=True)
class Tier3EpisodeMatchingResult:
    """Tier 3 Secondary Diagnostic Estimand over predetermined causal episodes.

    Never requires exact 5m trigger cut timestamp equality and is explicitly
    never a sole admission gate (``is_sole_admission_gate = False``).
    """

    predetermined_episode_keys: tuple[str, ...]
    total_predetermined_episodes: int
    matched_both_active_count: int
    s02_only_count: int
    b2_only_count: int
    neither_active_count: int
    unassigned_trade_count: int
    s02_unassigned_trade_count: int
    b2_unassigned_trade_count: int
    matched_mean_s02_r: Decimal | None
    matched_mean_b2_r: Decimal | None
    matched_mean_diff_r: Decimal | None
    matched_episode_diffs: tuple[EpisodeComparisonSummary, ...]
    all_episodes: tuple[EpisodeComparisonSummary, ...]
    estimand_role: str = TIER3_ESTIMAND_ROLE
    is_sole_admission_gate: Literal[False] = False
    requires_exact_5m_cut_equality: Literal[False] = False

    def __post_init__(self) -> None:
        if self.estimand_role != TIER3_ESTIMAND_ROLE:
            raise ResearchError(f"Invalid Tier 3 estimand_role: {self.estimand_role!r}")
        if self.is_sole_admission_gate is not False:
            raise ResearchError("Tier 3 episode matching cannot act as a sole admission gate")
        if self.requires_exact_5m_cut_equality is not False:
            raise ResearchError("Tier 3 episode matching must never require exact 5m cut equality")
        if (
            self.matched_both_active_count
            + self.s02_only_count
            + self.b2_only_count
            + self.neither_active_count
            != self.total_predetermined_episodes
        ):
            raise ResearchError("Tier 3 episode activity partition counts do not sum to total")

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "estimand_role": self.estimand_role,
                "is_sole_admission_gate": self.is_sole_admission_gate,
                "requires_exact_5m_cut_equality": self.requires_exact_5m_cut_equality,
                "predetermined_episode_keys": list(self.predetermined_episode_keys),
                "total_predetermined_episodes": self.total_predetermined_episodes,
                "matched_both_active_count": self.matched_both_active_count,
                "s02_only_count": self.s02_only_count,
                "b2_only_count": self.b2_only_count,
                "neither_active_count": self.neither_active_count,
                "unassigned_trade_count": self.unassigned_trade_count,
                "s02_unassigned_trade_count": self.s02_unassigned_trade_count,
                "b2_unassigned_trade_count": self.b2_unassigned_trade_count,
                "matched_mean_s02_r": self.matched_mean_s02_r,
                "matched_mean_b2_r": self.matched_mean_b2_r,
                "matched_mean_diff_r": self.matched_mean_diff_r,
                "matched_episode_diffs": [ep.to_canonical_dict() for ep in self.matched_episode_diffs],
                "all_episodes": [ep.to_canonical_dict() for ep in self.all_episodes],
            }
        )


@exact
def evaluate_tier3_predetermined_episode_matching(
    predetermined_episode_keys: Sequence[str],
    s02_trades: Sequence[TradeObservation],
    b2_trades: Sequence[TradeObservation],
) -> Tier3EpisodeMatchingResult:
    """Evaluate Tier 3 diagnostic matching onto predetermined causal market episodes.

    Fails closed if ``predetermined_episode_keys`` is empty, contains invalid or
    duplicate keys, or if any trade references an undeclared non-None
    ``episode_key``. Trades with ``episode_key is None`` are counted as
    unassigned. Never requires exact 5m trigger cut equality.
    """
    if isinstance(predetermined_episode_keys, (str, bytes)) or not isinstance(
        predetermined_episode_keys, Sequence
    ):
        raise ResearchError("predetermined_episode_keys must be a non-empty sequence of strings")
    if not predetermined_episode_keys:
        raise ResearchError("predetermined_episode_keys must be pre-declared and non-empty")

    declared_keys: list[str] = []
    seen_keys: set[str] = set()
    for key in predetermined_episode_keys:
        _require_non_empty_str(key, "predetermined_episode_keys[]")
        if key in seen_keys:
            raise ResearchError(f"Duplicate predetermined episode key: {key!r}")
        seen_keys.add(key)
        declared_keys.append(key)

    validated_s02 = _validate_trade_sequence(
        s02_trades, "s02_trades", expected_strategy_id=S02_V2_STRATEGY_ID
    )
    validated_b2 = _validate_trade_sequence(
        b2_trades, "b2_trades", expected_strategy_id=ALWAYS_B2_ANCHOR_ID
    )

    s02_by_ep: dict[str, list[TradeObservation]] = {k: [] for k in declared_keys}
    b2_by_ep: dict[str, list[TradeObservation]] = {k: [] for k in declared_keys}
    s02_unassigned = 0
    b2_unassigned = 0

    for trade in validated_s02:
        if trade.episode_key is None:
            s02_unassigned += 1
        elif trade.episode_key not in seen_keys:
            raise ResearchError(
                f"s02 trade {trade.trade_id!r} references undeclared episode_key {trade.episode_key!r}"
            )
        else:
            s02_by_ep[trade.episode_key].append(trade)

    for trade in validated_b2:
        if trade.episode_key is None:
            b2_unassigned += 1
        elif trade.episode_key not in seen_keys:
            raise ResearchError(
                f"b2 trade {trade.trade_id!r} references undeclared episode_key {trade.episode_key!r}"
            )
        else:
            b2_by_ep[trade.episode_key].append(trade)

    all_episodes: list[EpisodeComparisonSummary] = []
    matched_diffs: list[EpisodeComparisonSummary] = []
    s02_only_count = 0
    b2_only_count = 0
    neither_count = 0

    for key in declared_keys:
        s02_ep = s02_by_ep[key]
        b2_ep = b2_by_ep[key]
        s02_active = bool(s02_ep)
        b2_active = bool(b2_ep)
        s02_r = sum((t.net_r for t in s02_ep), ZERO) if s02_active else None
        b2_r = sum((t.net_r for t in b2_ep), ZERO) if b2_active else None
        if s02_active and b2_active:
            assert s02_r is not None and b2_r is not None
            status = "BOTH_ACTIVE"
            diff_r: Decimal | None = s02_r - b2_r
        elif s02_active:
            status = "S02_ONLY"
            diff_r = None
            s02_only_count += 1
        elif b2_active:
            status = "B2_ONLY"
            diff_r = None
            b2_only_count += 1
        else:
            status = "NEITHER_ACTIVE"
            diff_r = None
            neither_count += 1

        summary = EpisodeComparisonSummary(
            episode_key=key,
            status=status,
            s02_trade_count=len(s02_ep),
            b2_trade_count=len(b2_ep),
            s02_net_r=s02_r,
            b2_net_r=b2_r,
            diff_r=diff_r,
        )
        all_episodes.append(summary)
        if status == "BOTH_ACTIVE":
            matched_diffs.append(summary)

    matched_s02_values = [ep.s02_net_r for ep in matched_diffs if ep.s02_net_r is not None]
    matched_b2_values = [ep.b2_net_r for ep in matched_diffs if ep.b2_net_r is not None]
    matched_diff_values = [ep.diff_r for ep in matched_diffs if ep.diff_r is not None]

    return Tier3EpisodeMatchingResult(
        predetermined_episode_keys=tuple(declared_keys),
        total_predetermined_episodes=len(declared_keys),
        matched_both_active_count=len(matched_diffs),
        s02_only_count=s02_only_count,
        b2_only_count=b2_only_count,
        neither_active_count=neither_count,
        unassigned_trade_count=s02_unassigned + b2_unassigned,
        s02_unassigned_trade_count=s02_unassigned,
        b2_unassigned_trade_count=b2_unassigned,
        matched_mean_s02_r=mean(matched_s02_values),
        matched_mean_b2_r=mean(matched_b2_values),
        matched_mean_diff_r=mean(matched_diff_values),
        matched_episode_diffs=tuple(matched_diffs),
        all_episodes=tuple(all_episodes),
    )


# ---------------------------------------------------------------------------
# Top-Level Orchestrator & Sealed Preregistration Manifest
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class S02V2HierarchyReport:
    """Sealed 3-tier Sol Amendment A4 comparator report for S02-V2."""

    window: EligibleWindowSpec
    disclosure: PriorExposureDisclosure
    tier1_standalone_ab: Tier1StandaloneABResult
    tier2_calendar_portfolio: Tier2CalendarPortfolioResult
    tier3_predetermined_episodes: Tier3EpisodeMatchingResult | None = None
    schema_version: str = S02_V2_SCHEMA_VERSION
    study_id: str = S02_V2_STUDY_ID
    strategy_id: str = S02_V2_STRATEGY_ID
    anchor_id: str = ALWAYS_B2_ANCHOR_ID
    horizon_hours: int = S02_V2_HORIZON_HOURS
    legacy_superseded_ids: tuple[str, ...] = S02_V2_LEGACY_SUPERSEDED_IDS
    exact_cut_pairing_as_sole_gate_abandoned: Literal[True] = True
    report_sha256: str = ""

    def __post_init__(self) -> None:
        if self.schema_version != S02_V2_SCHEMA_VERSION:
            raise ResearchError(f"Invalid S02-V2 report schema_version: {self.schema_version!r}")
        assert_not_reopening_closed_h1_s01(self.study_id, self.strategy_id, self.anchor_id)
        if not isinstance(self.window, EligibleWindowSpec):
            raise ResearchError("window must be an EligibleWindowSpec")
        if not isinstance(self.disclosure, PriorExposureDisclosure):
            raise ResearchError("disclosure must be a PriorExposureDisclosure")
        if not isinstance(self.tier1_standalone_ab, Tier1StandaloneABResult):
            raise ResearchError("tier1_standalone_ab must be a Tier1StandaloneABResult")
        if not isinstance(self.tier2_calendar_portfolio, Tier2CalendarPortfolioResult):
            raise ResearchError("tier2_calendar_portfolio must be a Tier2CalendarPortfolioResult")
        if self.tier3_predetermined_episodes is not None and not isinstance(
            self.tier3_predetermined_episodes, Tier3EpisodeMatchingResult
        ):
            raise ResearchError(
                "tier3_predetermined_episodes must be a Tier3EpisodeMatchingResult or None"
            )
        if self.exact_cut_pairing_as_sole_gate_abandoned is not True:
            raise ResearchError("exact_cut_pairing_as_sole_gate_abandoned must remain True")
        expected_sha = digest(self._canonical_payload_without_sha())
        if not self.report_sha256:
            object.__setattr__(self, "report_sha256", expected_sha)
        elif self.report_sha256 != expected_sha:
            raise ResearchError("S02-V2 hierarchy report SHA-256 mismatch")

    def _canonical_payload_without_sha(self) -> dict[str, Any]:
        return _canonicalize(
            {
                "schema_version": self.schema_version,
                "study_id": self.study_id,
                "strategy_id": self.strategy_id,
                "anchor_id": self.anchor_id,
                "horizon_hours": self.horizon_hours,
                "legacy_superseded_ids": list(self.legacy_superseded_ids),
                "exact_cut_pairing_as_sole_gate_abandoned": self.exact_cut_pairing_as_sole_gate_abandoned,
                "closed_h1_s01_ids": sorted(CLOSED_H1_S01_IDS),
                "window": self.window.to_canonical_dict(),
                "disclosure": self.disclosure.to_canonical_dict(),
                "tier1_standalone_ab": self.tier1_standalone_ab.to_canonical_dict(),
                "tier2_calendar_portfolio": self.tier2_calendar_portfolio.to_canonical_dict(),
                "tier3_predetermined_episodes": (
                    None
                    if self.tier3_predetermined_episodes is None
                    else self.tier3_predetermined_episodes.to_canonical_dict()
                ),
            }
        )

    @property
    def tier1(self) -> Tier1StandaloneABResult:
        return self.tier1_standalone_ab

    @property
    def tier2(self) -> Tier2CalendarPortfolioResult:
        return self.tier2_calendar_portfolio

    @property
    def tier3(self) -> Tier3EpisodeMatchingResult | None:
        return self.tier3_predetermined_episodes

    def to_canonical_dict(self) -> dict[str, Any]:
        payload = self._canonical_payload_without_sha()
        payload["report_sha256"] = self.report_sha256
        return _canonicalize(payload)


@exact
def evaluate_s02_v2_hierarchy(
    window: EligibleWindowSpec,
    s02_trades: Sequence[TradeObservation],
    b2_trades: Sequence[TradeObservation],
    predetermined_episode_keys: Sequence[str] | None = None,
    disclosure: PriorExposureDisclosure = PriorExposureDisclosure(),
    *,
    executable_signal_count_by_partition: Mapping[str, int] | None = None,
    s02_risk_budget_usdt: Decimal | None = None,
    b2_risk_budget_usdt: Decimal | None = None,
    s02_cost_model: CostModel | None = None,
    b2_cost_model: CostModel | None = None,
    boundary_policy: WindowBoundaryPolicy = WindowBoundaryPolicy.STRICT_COMPLETE_IN_WINDOW,
    boundary_marks: Mapping[str, BoundaryMarkToMarket] | None = None,
    risk_budget_rel_tolerance: Decimal = DEFAULT_RISK_BUDGET_REL_TOLERANCE,
) -> S02V2HierarchyReport:
    """Run Sol Amendment A4 tiers (Tier 1 & Tier 2 required, Tier 3 independently optional)."""
    if not isinstance(disclosure, PriorExposureDisclosure):
        raise ResearchError("disclosure must be a PriorExposureDisclosure instance")
    validated_s02 = _validate_trade_sequence(
        s02_trades, "s02_trades", expected_strategy_id=S02_V2_STRATEGY_ID
    )
    validated_b2 = _validate_trade_sequence(
        b2_trades, "b2_trades", expected_strategy_id=ALWAYS_B2_ANCHOR_ID
    )
    assert_not_reopening_closed_h1_s01(
        disclosure.study_id,
        S02_V2_STUDY_ID,
        S02_V2_STRATEGY_ID,
        ALWAYS_B2_ANCHOR_ID,
        *(t.strategy_id for t in validated_s02),
        *(t.strategy_id for t in validated_b2),
    )
    tier1 = evaluate_tier1_standalone_ab_economics(
        validated_s02,
        executable_signal_count_by_partition=executable_signal_count_by_partition,
    )
    tier2 = evaluate_tier2_calendar_portfolio_comparison(
        window,
        validated_s02,
        validated_b2,
        s02_risk_budget_usdt=s02_risk_budget_usdt,
        b2_risk_budget_usdt=b2_risk_budget_usdt,
        s02_cost_model=s02_cost_model,
        b2_cost_model=b2_cost_model,
        boundary_policy=boundary_policy,
        boundary_marks=boundary_marks,
        risk_budget_rel_tolerance=risk_budget_rel_tolerance,
    )
    tier3 = (
        None
        if predetermined_episode_keys is None
        else evaluate_tier3_predetermined_episode_matching(
            predetermined_episode_keys,
            validated_s02,
            validated_b2,
        )
    )
    return S02V2HierarchyReport(
        window=window,
        disclosure=disclosure,
        tier1_standalone_ab=tier1,
        tier2_calendar_portfolio=tier2,
        tier3_predetermined_episodes=tier3,
    )


def build_s02_v2_preregistration_spec(
    *,
    disclosure: PriorExposureDisclosure = PriorExposureDisclosure(),
    symbols: Sequence[str] = SYMBOLS,
    cost_model_id: str = "STAGE2A_CANONICAL_COST_V1",
    cost_model: CostModel | None = None,
    reserved_trial_upper_bound: int = 1,
) -> dict[str, Any]:
    """Build the float-free, SHA-256 sealed S02-V2 preregistration manifest."""
    if not isinstance(disclosure, PriorExposureDisclosure):
        raise ResearchError("disclosure must be a PriorExposureDisclosure instance")
    assert_not_reopening_closed_h1_s01(
        disclosure.study_id,
        S02_V2_STUDY_ID,
        S02_V2_STRATEGY_ID,
        ALWAYS_B2_ANCHOR_ID,
    )
    if isinstance(symbols, (str, bytes)) or not isinstance(symbols, Sequence) or not symbols:
        raise ResearchError("symbols must be a non-empty sequence of valid symbols")
    validated_symbols = tuple(_require_symbol(sym, "symbols[]") for sym in symbols)
    if list(validated_symbols) != sorted(set(validated_symbols)):
        validated_symbols = tuple(sorted(set(validated_symbols)))
    _require_non_empty_str(cost_model_id, "cost_model_id")
    effective_cost_model = CostModel() if cost_model is None else cost_model
    if not isinstance(effective_cost_model, CostModel):
        raise ResearchError("cost_model must be a CostModel instance")
    if type(reserved_trial_upper_bound) is not int or reserved_trial_upper_bound < 1:
        raise ResearchError("reserved_trial_upper_bound must be a positive integer")

    payload = _canonicalize(
        {
            "schema_version": S02_V2_SCHEMA_VERSION,
            "study_id": S02_V2_STUDY_ID,
            "strategy_id": S02_V2_STRATEGY_ID,
            "horizon_hours": S02_V2_HORIZON_HOURS,
            "legacy_superseded_ids": list(S02_V2_LEGACY_SUPERSEDED_IDS),
            "always_b2_anchor_id": ALWAYS_B2_ANCHOR_ID,
            "admitted_ab_regimes": list(_ORDERED_AB_REGIMES),
            "exact_cut_pairing_as_sole_gate_abandoned": EXACT_CUT_PAIRING_AS_SOLE_GATE_ABANDONED,
            "reserved_trial_upper_bound": reserved_trial_upper_bound,
            "anchor_control_trial_cost": 0,
            "symbols": list(validated_symbols),
            "cost_model_id": cost_model_id,
            "cost_model": _canonical_cost_model_dict(effective_cost_model),
            "partition_governance": {
                "dev_wf_silently_pooled": False,
                "allowed_partition_kinds": [kind.value for kind in PartitionKind],
                "forbidden_holdout_labels": sorted(FORBIDDEN_HOLDOUT_LABELS),
                "holdout_status": disclosure.holdout_status,
            },
            "closed_h1_s01": {
                "status": disclosure.closed_h1_s01_status,
                "permanently_closed_ids": sorted(CLOSED_H1_S01_IDS),
                "reopen_allowed": False,
            },
            "trial_accounting": {
                "prior_m_global_baseline": disclosure.prior_m_global_baseline,
                "reserved_trial_upper_bound": reserved_trial_upper_bound,
                "anchor_control_id": ALWAYS_B2_ANCHOR_ID,
                "anchor_control_trial_cost": 0,
                "m_global_upper_bound_after_s02_v2": (
                    disclosure.prior_m_global_baseline + reserved_trial_upper_bound
                ),
            },
            "prior_exposure_disclosure": disclosure.to_canonical_dict(),
            "estimand_hierarchy": {
                "amendment": "SOL_AMENDMENT_A4",
                "tier1": {
                    "role": TIER1_ESTIMAND_ROLE,
                    "admitted_regimes": list(_ORDERED_AB_REGIMES),
                    "dev_wf_silently_pooled": False,
                    "non_ab_trades_excluded_from_economics": True,
                },
                "tier2": {
                    "role": TIER2_ESTIMAND_ROLE,
                    "comparator_anchor_id": ALWAYS_B2_ANCHOR_ID,
                    "requires_identical_eligible_window": True,
                    "requires_identical_risk_budget": True,
                    "requires_identical_cost_model": True,
                    "s02_causal_ab_regime_enforced": True,
                    "default_boundary_policy": WindowBoundaryPolicy.STRICT_COMPLETE_IN_WINDOW.value,
                    "return_basis": TIER2_RETURN_BASIS_REALIZED_DAILY_NET_R,
                    "occupancy_basis": TIER2_OCCUPANCY_BASIS_SYMBOL_TIME,
                    "daily_grid": "COMMON_UTC_REALIZED_DAILY_NET_R",
                },
                "tier3": {
                    "role": TIER3_ESTIMAND_ROLE,
                    "is_sole_admission_gate": False,
                    "optional_independent_diagnostic": True,
                    "requires_exact_5m_cut_equality": False,
                    "requires_predetermined_episode_keys": True,
                },
            },
        }
    )
    prereg_sha256 = digest(payload)
    return _canonicalize({**payload, "prereg_sha256": prereg_sha256})


# ---------------------------------------------------------------------------
# Versioned Causal ATR Stop-Floor Extension Spec (Non-Mutating, 0 Trials)
# ---------------------------------------------------------------------------

S02_V2_ATR_FLOOR_SCHEMA_VERSION = "QUANT_RESEARCH_S02_V2_ATR_FLOOR_SPEC_V1"
S02_V2_ATR_FLOOR_STUDY_ID = "S02-V2-ATR-FLOOR"
S02_V2_ATR_FLOOR_STRATEGY_ID = "RH1_SWING_SHORT_48H_V2_ATR_FLOOR"
S02_V2_ATR_FLOOR_MULT_4H = D("2.0")
S02_V2_ATR_FLOOR_PERIOD_4H = 14
S02_V2_ATR_FLOOR_CORRIDOR_MIN_BPS = D("260")
S02_V2_ATR_FLOOR_CORRIDOR_MAX_BPS = D("800")


@dataclass(frozen=True, slots=True)
class S02V2CausalStopFloorSpec:
    """Versioned causal stop-floor spec remedying tight <260 bps S02-V2 structural stops.

    Preserves the existing ``S02-V2`` (``RH1_SWING_SHORT_48H_V2``) spec untouched and
    defines a distinct versioned hypothesis ``d_stop = max(d_stop_structural, atr_floor_mult * ATR_14(4h))``
    strictly from finalized causal 4h bars (``available_ms <= decision_ms``) inside
    ``[260, 800] bps`` with zero outcome tuning.
    """

    strategy_id: str = S02_V2_ATR_FLOOR_STRATEGY_ID
    parent_strategy_id: str = S02_V2_STRATEGY_ID
    study_id: str = S02_V2_ATR_FLOOR_STUDY_ID
    atr_period_4h: int = S02_V2_ATR_FLOOR_PERIOD_4H
    atr_floor_mult: Decimal = S02_V2_ATR_FLOOR_MULT_4H
    stop_corridor_min_bps: Decimal = S02_V2_ATR_FLOOR_CORRIDOR_MIN_BPS
    stop_corridor_max_bps: Decimal = S02_V2_ATR_FLOOR_CORRIDOR_MAX_BPS
    max_hold_hours: int = S02_V2_HORIZON_HOURS

    def __post_init__(self) -> None:
        _require_non_empty_str(self.strategy_id, "strategy_id")
        assert_not_reopening_closed_h1_s01(self.strategy_id, self.study_id)
        if type(self.atr_period_4h) is not int or self.atr_period_4h < 5:
            raise ResearchError("atr_period_4h must be an integer >= 5")
        _require_positive_decimal(self.atr_floor_mult, "atr_floor_mult")
        lo = _require_positive_decimal(self.stop_corridor_min_bps, "stop_corridor_min_bps")
        hi = _require_positive_decimal(self.stop_corridor_max_bps, "stop_corridor_max_bps")
        if lo >= hi:
            raise ResearchError("stop_corridor_min_bps must be strictly less than stop_corridor_max_bps")
        if type(self.max_hold_hours) is not int or self.max_hold_hours <= 0:
            raise ResearchError("max_hold_hours must be a positive integer")


def build_s02_v2_causal_stop_floor_spec(
    spec: S02V2CausalStopFloorSpec | None = None,
) -> dict[str, Any]:
    """Return canonical float-free specification + digest for ``S02-V2-ATR-FLOOR``."""
    cfg = spec or S02V2CausalStopFloorSpec()
    payload = _canonicalize(
        {
            "schema_version": S02_V2_ATR_FLOOR_SCHEMA_VERSION,
            "study_id": cfg.study_id,
            "strategy_id": cfg.strategy_id,
            "parent_strategy_id": cfg.parent_strategy_id,
            "stop_formula": "max(d_stop_structural, atr_floor_mult * ATR_14(4h))",
            "atr_period_4h": cfg.atr_period_4h,
            "atr_floor_mult": cfg.atr_floor_mult,
            "stop_corridor_min_bps": cfg.stop_corridor_min_bps,
            "stop_corridor_max_bps": cfg.stop_corridor_max_bps,
            "max_hold_hours": cfg.max_hold_hours,
            "admitted_regimes": list(_ORDERED_AB_REGIMES),
            "causal_only_zero_outcome_tuning": True,
        }
    )
    return _canonicalize({**payload, "spec_sha256": digest(payload)})


__all__ = [
    "ADMITTED_AB_REGIMES",
    "ALLOWED_DEV_PARTITION_LABELS",
    "ALLOWED_REAL_PARTITION_LABELS",
    "ALLOWED_WF_PARTITION_LABELS",
    "ALWAYS_B2_ANCHOR_ID",
    "CLOSED_H1_S01_IDS",
    "DEFAULT_RISK_BUDGET_REL_TOLERANCE",
    "EXACT_CUT_PAIRING_AS_SOLE_GATE_ABANDONED",
    "FORBIDDEN_HOLDOUT_LABELS",
    "MAX_RISK_BUDGET_REL_TOLERANCE",
    "S02_V2_ATR_FLOOR_CORRIDOR_MAX_BPS",
    "S02_V2_ATR_FLOOR_CORRIDOR_MIN_BPS",
    "S02_V2_ATR_FLOOR_MULT_4H",
    "S02_V2_ATR_FLOOR_PERIOD_4H",
    "S02_V2_ATR_FLOOR_SCHEMA_VERSION",
    "S02_V2_ATR_FLOOR_STRATEGY_ID",
    "S02_V2_ATR_FLOOR_STUDY_ID",
    "S02_V2_HORIZON_HOURS",
    "S02_V2_LEGACY_SUPERSEDED_IDS",
    "S02_V2_SCHEMA_VERSION",
    "S02_V2_STRATEGY_ID",
    "S02_V2_STUDY_ID",
    "TIER1_ESTIMAND_ROLE",
    "TIER2_ESTIMAND_ROLE",
    "TIER2_OCCUPANCY_BASIS_SYMBOL_TIME",
    "TIER2_RETURN_BASIS_REALIZED_DAILY_NET_R",
    "TIER2_RETURN_BASIS_REALIZED_DAILY_NET_R_MTM_BOUNDARY",
    "TIER3_ESTIMAND_ROLE",
    "BoundaryMarkToMarket",
    "EligibleWindowSpec",
    "EpisodeComparisonSummary",
    "PartitionKind",
    "PriorExposureDisclosure",
    "S02V2CausalStopFloorSpec",
    "S02V2HierarchyReport",
    "Tier1MetricsSummary",
    "Tier1PartitionBreakdown",
    "Tier1StandaloneABResult",
    "Tier2CalendarPortfolioResult",
    "Tier2PolicyMetrics",
    "Tier3EpisodeMatchingResult",
    "TradeObservation",
    "WindowBoundaryPolicy",
    "assert_not_reopening_closed_h1_s01",
    "build_s02_v2_causal_stop_floor_spec",
    "build_s02_v2_preregistration_spec",
    "evaluate_s02_v2_hierarchy",
    "evaluate_tier1_standalone_ab_economics",
    "evaluate_tier2_calendar_portfolio_comparison",
    "evaluate_tier3_predetermined_episode_matching",
]
