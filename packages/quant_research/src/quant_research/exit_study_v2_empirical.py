"""Empirical runner adapter and outcome-blind feasibility prep for SCI-EXIT-02.

Wraps the accepted synthetic 4-arm matched-entry evaluator in ``exit_study_v2`` and
reuses accepted Track A1 (``d7c84dc9``) research-foundation helpers without modifying
the locked 4-arm exit semantics:

- Arm A: Fixed-R targets 1.25R / 1.85R / 2.60R (50% / 30% / 20%), hard stop, 6h cap.
- Arm B: 3 distinct causal 4H pivot targets (32 contiguous 4H bars, lag 2, buffer
  max(tick, 0.25 * ATR14)), hard stop, 6h cap.
- Arm C: Fixed-R targets + breakeven ratchet after TP1 + 2.0x 5m ATR14 trail (32 bars),
  6h cap.
- Arm D: 3 causal 4H structure targets + volatility-adaptive 5m ATR14 trail (1.5 / 2.0 /
  2.5x by current ATR vs prior mean; NOT Router V3 regime-adaptive trailing, no explicit
  breakeven ratchet), 6h cap.

Forward horizons (1h / 4h / 6h / 12h, 24h / 48h, 72h / 96h / 120h) are strictly
forward-attribution horizons and NOT executable holding-period variants.
"""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from math import floor
from random import Random
from statistics import NormalDist
from types import MappingProxyType
from typing import Any

from ._common import (
    DAY,
    FRAMES,
    HOUR,
    ZERO,
    D,
    ResearchError,
    decimal,
    digest,
    digest_text,
    exact,
    timestamp,
)
from .baseline_b2 import _kernel_digests as _frozen_b2_kernel_digests
from .causal import atr_series, pivots, round_grid
from .costs import CostModel, Fill, FundingCashflow, funding_cashflow
from .data_store import MarketTape
from .exit_attribution import (
    FORWARD_HORIZONS,
    ExitRejection,
    attribute_funnel_attrition,
    forward_horizon_scorecard,
)
from .exit_study_v2 import (
    _ADAPTIVE_TRAIL,
    _COSTS,
    _FIXED,
    _FIXED_TRAIL,
    _PIVOT_LAG,
    _STRUCTURE_FRAME,
    _STRUCTURE_LOOKBACK,
    _STRUCTURE_PERIOD,
    _WIDTH,
    ArmOutcome,
    EpisodeOutcome,
    ExitCohort,
    MatchedEpisode,
    _trail_stop,
    attribute_blocker_cooccurrence,
    evaluate_exit_study,
)
from .exp0_admission import canonical_value, domain_digest, sign_envelope, verify_envelope
from .funding import Cadence
from .interfaces import EntrySignal, ExitPlan, TradeIntent, TrailingRule
from .metrics import calculate_metrics, mean, percentile, ratio, sharpe_profile
from .multi_horizon_replay import (
    TIER_3_ALL_TAKER_COSTS,
    TIER_3_ALL_TAKER_LABEL,
    FundingReconciliation,
    aggregate_funding_reconciliation,
    reconcile_trade_funding,
    reprice_trade_friction,
    scale_cost_model,
)
from .records import Funding, Kline
from .simulator import NEXT_BAR_OPEN, SimulationConfig, SimulationResult, Trade

EMPIRICAL_ADAPTER_SCHEMA = "SCI_EXIT_02_EMPIRICAL_ADAPTER_V1"
BLINDED_FEASIBILITY_SCHEMA = "SCI_EXIT_02_BLINDED_FEASIBILITY_V1"
FROZEN_B2_VERDICT_POLICY_ID = "B2_TREND_SETUP_V1@1"
B2_VERDICT_RECEIPT_DOMAIN = "QUANT/SCI_EXIT_02/B2_VERDICT_RECEIPT/V1"
B2_FILTER_SNAPSHOT_DOMAIN = "QUANT/SCI_EXIT_02/B2_FILTER_SNAPSHOT/V1"
_FILTER_GEOMETRY_KEYS: frozenset[str] = frozenset(
    {"filters", "tick", "tick_size", "lot_step", "step_size"}
)
ARM_IDS: tuple[str, ...] = ("A", "B", "C", "D")
PAIRWISE_CONTRASTS: tuple[tuple[str, str, str], ...] = (
    ("B_vs_A", "B", "A"),
    ("C_vs_A", "C", "A"),
    ("D_vs_A", "D", "A"),
    ("D_vs_B", "D", "B"),
)
UNAVAILABLE_TARGET_STATUSES: frozenset[str] = frozenset({"NO_TARGET", "WRONG_SIDE_TARGET"})
DEFAULT_BOOTSTRAP_BLOCK_DAYS: tuple[int, ...] = (7, 14)
DEFAULT_BOOTSTRAP_SEEDS: tuple[int, ...] = (20261202, 20261203)
DEFAULT_BOOTSTRAP_RESAMPLES: int = 2000
PRIMARY_PROFIT_CAPTURE_HORIZON_HOURS: int = 6
DEFAULT_INITIAL_EQUITY_USDT: Decimal = D(10_000)
DEFAULT_INITIAL_EQUITY_R: Decimal = D(100)

# Explicit A1 metadata preserving the exact accepted 4-arm contract and forward-attribution labels.
ARM_SPECIFICATIONS = MappingProxyType(
    {
        "A": MappingProxyType(
            {
                "policy_id": _FIXED.policy_id,
                "role": "CONTROL_REFERENCE",
                "selectable": False,
                "ledger_v2_trials_on_grant": 0,
                "targets": tuple(
                    (stage.label, stage.r_multiple, stage.fraction) for stage in _FIXED.targets
                ),
                "target_source": "FIXED_R",
                "breakeven_after_tp1": False,
                "trailing_mode": "NONE",
                "max_hold_hours": _FIXED.max_hold_ms // HOUR,
            }
        ),
        "B": MappingProxyType(
            {
                "policy_id": "SCI_EXIT_02_B_SR_V1",
                "role": "CANDIDATE",
                "selectable": True,
                "ledger_v2_trials_on_grant": 1,
                "target_source": "CAUSAL_4H_PIVOT_SR",
                "structure_frame": _STRUCTURE_FRAME,
                "structure_lookback": _STRUCTURE_LOOKBACK,
                "structure_atr_period": _STRUCTURE_PERIOD,
                "pivot_lag": _PIVOT_LAG,
                "buffer_rule": "max(tick, 0.25 * ATR14_4H)",
                "fractions": tuple(stage.fraction for stage in _FIXED.targets),
                "breakeven_after_tp1": False,
                "trailing_mode": "NONE",
                "max_hold_hours": _FIXED.max_hold_ms // HOUR,
            }
        ),
        "C": MappingProxyType(
            {
                "policy_id": "SCI_EXIT_02_C_FIXED_BE_ATR_V1",
                "role": "CANDIDATE",
                "selectable": True,
                "ledger_v2_trials_on_grant": 1,
                "targets": tuple(
                    (stage.label, stage.r_multiple, stage.fraction) for stage in _FIXED.targets
                ),
                "target_source": "FIXED_R",
                "breakeven_after_tp1": _FIXED_TRAIL.breakeven_reference is not None,
                "trailing_mode": "FIXED_5M_ATR14_2.0X",
                "trail_frame": _FIXED_TRAIL.frame,
                "trail_period": _FIXED_TRAIL.period,
                "trail_lookback": _FIXED_TRAIL.lookback,
                "trail_multiplier": _FIXED_TRAIL.multiplier,
                "max_hold_hours": _FIXED.max_hold_ms // HOUR,
            }
        ),
        "D": MappingProxyType(
            {
                "policy_id": "SCI_EXIT_02_D_SR_ADAPTIVE_ATR_V1",
                "role": "CANDIDATE",
                "selectable": True,
                "ledger_v2_trials_on_grant": 1,
                "target_source": "CAUSAL_4H_PIVOT_SR",
                "structure_frame": _STRUCTURE_FRAME,
                "structure_lookback": _STRUCTURE_LOOKBACK,
                "structure_atr_period": _STRUCTURE_PERIOD,
                "pivot_lag": _PIVOT_LAG,
                "buffer_rule": "max(tick, 0.25 * ATR14_4H)",
                "fractions": tuple(stage.fraction for stage in _FIXED.targets),
                "breakeven_after_tp1": _ADAPTIVE_TRAIL.breakeven_reference is not None,
                "trailing_mode": "VOLATILITY_ADAPTIVE_5M_ATR14_1.5_2.0_2.5X_NOT_ROUTER_V3",
                "trail_frame": _ADAPTIVE_TRAIL.frame,
                "trail_period": _ADAPTIVE_TRAIL.period,
                "trail_lookback": _ADAPTIVE_TRAIL.lookback,
                "trail_multipliers_low_normal_high": (D("1.5"), D("2.0"), D("2.5")),
                "trail_ratio_thresholds_low_high": (D("0.70"), D("1.50")),
                "router_v3_regime_adaptive": False,
                "max_hold_hours": _FIXED.max_hold_ms // HOUR,
            }
        ),
    }
)

FORWARD_ATTRIBUTION_HORIZON_SPEC = MappingProxyType(
    {
        "semantics": "FORWARD_ATTRIBUTION_HORIZON_ONLY_NOT_EXECUTABLE_HOLDING_PERIOD",
        "executable_holding_cap_hours": _FIXED.max_hold_ms // HOUR,
        "intraday_attribution_hours": FORWARD_HORIZONS["INTRADAY"],
        "swing_short_attribution_hours": FORWARD_HORIZONS["SWING_SHORT"],
        "swing_medium_attribution_hours": FORWARD_HORIZONS["SWING_MEDIUM"],
        "all_attribution_hours": tuple(
            hours for bucket in FORWARD_HORIZONS.values() for hours in bucket
        ),
    }
)

LEDGER_V2_TRIAL_MAPPING = MappingProxyType(
    {
        "schema": "QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2",
        "study_id": "SCI-EXIT-02",
        "counting_rule": "CONSERVATIVE_SELECTABLE_ARM_COUNTING",
        "baseline_m_global_before_authorization": 20,
        "prep_phase_trial_increment": 0,
        "per_arm_trials_on_access_granted": MappingProxyType(
            {"A": 0, "B": 1, "C": 1, "D": 1}
        ),
        "max_full_study_trial_increment": 3,
        "zero_trial_components": (
            "ARM_A_REFERENCE_CONTROL",
            "SIX_SCENARIO_COST_FUNDING_STRESS_MATRIX",
            "DUAL_ESTIMAND_POLICY_AND_COMMON_COHORT_REPORTING",
            "FORCED_ENTRY_DIAGNOSTIC_COHORT_NON_SELECTABLE",
            "FORWARD_ATTRIBUTION_HORIZONS",
            "PROFIT_CAPTURE_AND_CONCENTRATION_DIAGNOSTICS",
            "OUTCOME_BLIND_FEASIBILITY_AND_SYNTHETIC_TESTS",
        ),
    }
)


class UnavailableTargetPolicy(StrEnum):
    """Explicit ex-ante handling rule when Arm B or Arm D has NO_TARGET / WRONG_SIDE_TARGET."""

    NO_TRADE_ZERO_R = "NO_TRADE_ZERO_R"
    FALLBACK_TO_ARM_A = "FALLBACK_TO_ARM_A"


@dataclass(frozen=True, slots=True)
class StressScenarioSpec:
    """Definition of one scenario in the 6-scenario cost/funding stress matrix."""

    label: str
    description: str
    costs: CostModel
    cost_multiplier: Decimal
    funding_multiplier: Decimal


def build_six_scenario_stress_matrix(
    base_costs: CostModel = _COSTS,
) -> tuple[StressScenarioSpec, ...]:
    """Return the locked 6-scenario Track A1 cost and adverse-funding stress matrix."""
    if not isinstance(base_costs, CostModel):
        raise ResearchError("Expected a CostModel for the stress matrix")
    return (
        StressScenarioSpec(
            label="baseline_1x",
            description="1.0x fees, 1.0x slippage, 1.0x adverse funding",
            costs=base_costs,
            cost_multiplier=D("1.0"),
            funding_multiplier=D("1.0"),
        ),
        StressScenarioSpec(
            label="friction_1_5x",
            description="1.5x fees, 1.5x slippage, 1.5x adverse funding",
            costs=scale_cost_model(base_costs, D("1.5")),
            cost_multiplier=D("1.5"),
            funding_multiplier=D("1.5"),
        ),
        StressScenarioSpec(
            label="friction_2x",
            description="2.0x fees, 2.0x slippage, 2.0x adverse funding",
            costs=scale_cost_model(base_costs, D("2.0")),
            cost_multiplier=D("2.0"),
            funding_multiplier=D("2.0"),
        ),
        StressScenarioSpec(
            label=TIER_3_ALL_TAKER_LABEL,
            description="Tier 3 all-taker 5bp fee + 4bp slippage/side (18bp RT), 1.0x adverse funding",
            costs=TIER_3_ALL_TAKER_COSTS,
            cost_multiplier=D("1.0"),
            funding_multiplier=D("1.0"),
        ),
        StressScenarioSpec(
            label="funding_only_1_5x",
            description="1.0x primary execution costs, 1.5x adverse funding",
            costs=base_costs,
            cost_multiplier=D("1.0"),
            funding_multiplier=D("1.5"),
        ),
        StressScenarioSpec(
            label="funding_only_2x",
            description="1.0x primary execution costs, 2.0x adverse funding",
            costs=base_costs,
            cost_multiplier=D("1.0"),
            funding_multiplier=D("2.0"),
        ),
    )


def _freeze_canonical(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_canonical(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_canonical(item) for item in value)
    return value


def compute_b2_filter_snapshot_sha256(filter_snapshot: Mapping[str, Any]) -> str:
    """Compute canonical domain-separated SHA-256 over upstream B2 filter snapshot content."""
    if not isinstance(filter_snapshot, Mapping) or not filter_snapshot:
        raise ResearchError("Upstream B2 filter_snapshot must be a non-empty Mapping")
    return domain_digest(B2_FILTER_SNAPSHOT_DOMAIN, canonical_value(filter_snapshot))


def compute_b2_verdict_receipt_sha256(verdict_payload: Mapping[str, Any]) -> str:
    """Compute canonical domain-separated SHA-256 over upstream Frozen B2 verdict content."""
    if not isinstance(verdict_payload, Mapping) or not verdict_payload:
        raise ResearchError("Upstream B2 verdict_payload must be a non-empty Mapping")
    return domain_digest(B2_VERDICT_RECEIPT_DOMAIN, canonical_value(verdict_payload))


@dataclass(frozen=True, slots=True)
class FrozenB2VerdictReceipt:
    """Verified upstream Frozen B2 eligibility receipt bound to one episode decision cut.

    Binds actual canonical upstream B2 verdict content, Frozen B2 kernel digests, and
    filter snapshot content to their domain-separated SHA-256 digests, and supports
    Ed25519 envelope authentication via ``exp0_admission`` helpers.
    """

    episode_id: str
    symbol: str
    decision_ms: int
    b2_executable: bool
    verdict_receipt_sha256: str
    filter_snapshot_sha256: str
    verdict_policy_id: str = FROZEN_B2_VERDICT_POLICY_ID
    first_rejection: ExitRejection | None = None
    blockers: tuple[str, ...] = ()
    verdict_payload: Mapping[str, Any] | None = None
    filter_snapshot: Mapping[str, Any] | None = None
    signed_envelope: bytes | None = None

    def __post_init__(self):
        if (
            not isinstance(self.episode_id, str)
            or not self.episode_id.strip()
            or not isinstance(self.symbol, str)
            or not self.symbol.strip()
            or type(self.b2_executable) is not bool
            or not isinstance(self.verdict_policy_id, str)
            or not self.verdict_policy_id.strip()
        ):
            raise ResearchError("Invalid Frozen B2 verdict receipt identity or verdict")
        if self.verdict_policy_id != FROZEN_B2_VERDICT_POLICY_ID:
            raise ResearchError(
                f"FrozenB2VerdictReceipt requires exact Frozen B2 policy identity "
                f"{FROZEN_B2_VERDICT_POLICY_ID!r}, got {self.verdict_policy_id!r}"
            )
        timestamp(self.decision_ms)
        verdict_sha = digest_text(self.verdict_receipt_sha256)
        filter_sha = digest_text(self.filter_snapshot_sha256)
        object.__setattr__(self, "verdict_receipt_sha256", verdict_sha)
        object.__setattr__(self, "filter_snapshot_sha256", filter_sha)
        if self.first_rejection is not None:
            object.__setattr__(self, "first_rejection", ExitRejection(self.first_rejection))
        blockers = tuple(self.blockers)
        if any(not isinstance(item, str) or not item.strip() for item in blockers):
            raise ResearchError("FrozenB2VerdictReceipt blockers must be non-empty strings")
        object.__setattr__(self, "blockers", blockers)

        if not isinstance(self.filter_snapshot, Mapping) or not self.filter_snapshot:
            raise ResearchError(
                "FrozenB2VerdictReceipt requires actual upstream filter_snapshot content "
                "(unbacked 64-hex digests are rejected fail-closed)"
            )
        canonical_filter = canonical_value(self.filter_snapshot)
        if canonical_filter.get("symbol") != self.symbol or not (
            _FILTER_GEOMETRY_KEYS & set(canonical_filter.keys())
        ):
            raise ResearchError(
                "Upstream filter_snapshot must bind matching symbol and filter geometry"
            )
        expected_filter_sha = domain_digest(B2_FILTER_SNAPSHOT_DOMAIN, canonical_filter)
        if expected_filter_sha != filter_sha:
            raise ResearchError(
                "FrozenB2VerdictReceipt filter_snapshot_sha256 does not match filter_snapshot content"
            )
        object.__setattr__(self, "filter_snapshot", _freeze_canonical(canonical_filter))

        if not isinstance(self.verdict_payload, Mapping) or not self.verdict_payload:
            raise ResearchError(
                "FrozenB2VerdictReceipt requires actual upstream verdict_payload content "
                "(unbacked 64-hex digests are rejected fail-closed)"
            )
        canonical_verdict = canonical_value(self.verdict_payload)
        expected_first_rej = None if self.first_rejection is None else self.first_rejection.value
        expected_kernels = canonical_value(_frozen_b2_kernel_digests())
        if (
            canonical_verdict.get("episode_id") != self.episode_id
            or canonical_verdict.get("symbol") != self.symbol
            or canonical_verdict.get("decision_ms") != self.decision_ms
            or canonical_verdict.get("b2_executable") is not self.b2_executable
            or canonical_verdict.get("verdict_policy_id") != FROZEN_B2_VERDICT_POLICY_ID
            or canonical_verdict.get("filter_snapshot_sha256") != filter_sha
            or canonical_verdict.get("first_rejection") != expected_first_rej
            or canonical_verdict.get("blockers") != list(blockers)
            or canonical_verdict.get("frozen_b2_kernel_sha256") != expected_kernels
        ):
            raise ResearchError(
                "FrozenB2VerdictReceipt verdict_payload does not match bound B2 verdict fields or frozen kernel digests"
            )
        expected_verdict_sha = domain_digest(B2_VERDICT_RECEIPT_DOMAIN, canonical_verdict)
        if expected_verdict_sha != verdict_sha:
            raise ResearchError(
                "FrozenB2VerdictReceipt verdict_receipt_sha256 does not match verdict_payload content"
            )
        object.__setattr__(self, "verdict_payload", _freeze_canonical(canonical_verdict))

        if self.signed_envelope is not None and (
            type(self.signed_envelope) is not bytes or not self.signed_envelope
        ):
            raise ResearchError("FrozenB2VerdictReceipt signed_envelope must be non-empty bytes")


def build_frozen_b2_verdict_receipt(
    *,
    episode_id: str,
    symbol: str,
    decision_ms: int,
    b2_executable: bool,
    filter_snapshot: Mapping[str, Any],
    first_rejection: ExitRejection | None = None,
    blockers: Sequence[str] = (),
    verdict_policy_id: str = FROZEN_B2_VERDICT_POLICY_ID,
    source_publication_sha256: str | None = None,
    decision_code: str | None = None,
    signer_private_key: bytes | None = None,
) -> FrozenB2VerdictReceipt:
    """Build a content-bound (and optionally Ed25519-signed) FrozenB2VerdictReceipt."""
    if verdict_policy_id != FROZEN_B2_VERDICT_POLICY_ID:
        raise ResearchError(
            f"FrozenB2VerdictReceipt requires exact Frozen B2 policy identity "
            f"{FROZEN_B2_VERDICT_POLICY_ID!r}, got {verdict_policy_id!r}"
        )
    canonical_filter = canonical_value(filter_snapshot)
    filter_sha = compute_b2_filter_snapshot_sha256(canonical_filter)
    rej = None if first_rejection is None else ExitRejection(first_rejection)
    blocker_tuple = tuple(blockers)
    payload: dict[str, Any] = {
        "episode_id": episode_id,
        "symbol": symbol,
        "decision_ms": decision_ms,
        "b2_executable": b2_executable,
        "verdict_policy_id": verdict_policy_id,
        "filter_snapshot_sha256": filter_sha,
        "first_rejection": None if rej is None else rej.value,
        "blockers": list(blocker_tuple),
        "frozen_b2_kernel_sha256": _frozen_b2_kernel_digests(),
    }
    if source_publication_sha256 is not None:
        payload["source_publication_sha256"] = digest_text(source_publication_sha256)
    if decision_code is not None:
        if not isinstance(decision_code, str) or not decision_code.strip():
            raise ResearchError("decision_code must be a non-empty string")
        payload["decision_code"] = decision_code
    canonical_payload = canonical_value(payload)
    verdict_sha = compute_b2_verdict_receipt_sha256(canonical_payload)
    signed = (
        None
        if signer_private_key is None
        else sign_envelope(B2_VERDICT_RECEIPT_DOMAIN, canonical_payload, signer_private_key)
    )
    return FrozenB2VerdictReceipt(
        episode_id=episode_id,
        symbol=symbol,
        decision_ms=decision_ms,
        b2_executable=b2_executable,
        verdict_receipt_sha256=verdict_sha,
        filter_snapshot_sha256=filter_sha,
        verdict_policy_id=verdict_policy_id,
        first_rejection=rej,
        blockers=blocker_tuple,
        verdict_payload=canonical_payload,
        filter_snapshot=canonical_filter,
        signed_envelope=signed,
    )


def verify_frozen_b2_verdict_receipt(
    receipt: FrozenB2VerdictReceipt,
    *,
    trusted_public_key: bytes,
) -> None:
    """Verify cryptographic signature, policy identity, and content digests of a B2 receipt."""
    if not isinstance(receipt, FrozenB2VerdictReceipt):
        raise ResearchError("Expected a FrozenB2VerdictReceipt")
    if type(trusted_public_key) is not bytes or len(trusted_public_key) != 32:
        raise ResearchError(
            "require_verdict_receipts=True requires a 32-byte Ed25519 verdict_signer_public_key"
        )
    if receipt.verdict_policy_id != FROZEN_B2_VERDICT_POLICY_ID:
        raise ResearchError(
            f"FrozenB2VerdictReceipt policy mismatch: expected {FROZEN_B2_VERDICT_POLICY_ID!r}"
        )
    if receipt.filter_snapshot is None or receipt.verdict_payload is None:
        raise ResearchError("FrozenB2VerdictReceipt missing bound filter or verdict content")
    if compute_b2_filter_snapshot_sha256(receipt.filter_snapshot) != receipt.filter_snapshot_sha256:
        raise ResearchError("FrozenB2VerdictReceipt filter_snapshot digest mismatch")
    canonical_verdict = canonical_value(receipt.verdict_payload)
    if compute_b2_verdict_receipt_sha256(canonical_verdict) != receipt.verdict_receipt_sha256:
        raise ResearchError("FrozenB2VerdictReceipt verdict_payload digest mismatch")
    if canonical_verdict.get("frozen_b2_kernel_sha256") != canonical_value(_frozen_b2_kernel_digests()):
        raise ResearchError("FrozenB2VerdictReceipt frozen B2 kernel digest mismatch")
    if receipt.signed_envelope is None:
        raise ResearchError(
            "Unauthenticated FrozenB2VerdictReceipt rejected fail-closed "
            "(missing signed_envelope under require_verdict_receipts=True)"
        )
    verified_body = verify_envelope(
        B2_VERDICT_RECEIPT_DOMAIN, receipt.signed_envelope, trusted_public_key
    )
    if verified_body != canonical_verdict:
        raise ResearchError(
            "Signed FrozenB2VerdictReceipt envelope body does not match verdict_payload"
        )


@dataclass(frozen=True, slots=True)
class EmpiricalMatchedEpisode:
    """One SCI-EXIT-02 matched episode with causal funding schedule and provenance metadata."""

    episode: MatchedEpisode
    funding: tuple[Funding, ...] = ()
    fold_id: str = "DEFAULT"
    b2_verdict_receipt: FrozenB2VerdictReceipt | None = None
    first_rejection: ExitRejection | None = None
    blockers: tuple[str, ...] = ()

    def __post_init__(self):
        if not isinstance(self.episode, MatchedEpisode):
            raise ResearchError("Expected a MatchedEpisode")
        if not isinstance(self.fold_id, str) or not self.fold_id.strip():
            raise ResearchError("Expected a non-empty fold identifier")
        funding = tuple(self.funding)
        symbol = self.episode.signal.symbol
        if any(not isinstance(row, Funding) or row.symbol != symbol for row in funding) or any(
            left.available_ms >= right.available_ms for left, right in pairwise(funding)
        ):
            raise ResearchError("Funding schedule must be strictly chronological same-symbol rows")
        object.__setattr__(self, "funding", funding)
        if self.b2_verdict_receipt is not None:
            if not isinstance(self.b2_verdict_receipt, FrozenB2VerdictReceipt):
                raise ResearchError("Expected a FrozenB2VerdictReceipt")
            receipt = self.b2_verdict_receipt
            if (
                receipt.episode_id != self.episode.episode_id
                or receipt.symbol != symbol
                or receipt.decision_ms != self.episode.signal.decision_ms
                or receipt.b2_executable != self.episode.b2_executable
            ):
                raise ResearchError("Frozen B2 verdict receipt does not match episode metadata")
            if self.first_rejection is None and receipt.first_rejection is not None:
                object.__setattr__(self, "first_rejection", receipt.first_rejection)
            if not self.blockers and receipt.blockers:
                object.__setattr__(self, "blockers", receipt.blockers)
        if self.first_rejection is not None:
            object.__setattr__(self, "first_rejection", ExitRejection(self.first_rejection))
        object.__setattr__(self, "blockers", tuple(self.blockers))


@dataclass(frozen=True, slots=True)
class BlindedEpisodeSpec:
    """Strictly pre-outcome episode metadata for outcome-blind feasibility verification.

    Contains ZERO execution bars at or after ``decision_ms`` and ZERO post-cut funding.
    """

    episode_id: str
    signal: EntrySignal
    b2_executable: bool
    reference_price: Decimal
    hard_stop: Decimal
    quantity: Decimal
    tick: Decimal
    window_end_ms: int
    data_through_ms: int
    structure_bars: tuple[Kline, ...] = ()
    fold_id: str = "DEFAULT"
    b2_verdict_receipt: FrozenB2VerdictReceipt | None = None
    first_rejection: ExitRejection | None = None
    blockers: tuple[str, ...] = ()

    @exact
    def __post_init__(self):
        if (
            not isinstance(self.signal, EntrySignal)
            or not isinstance(self.episode_id, str)
            or not self.episode_id.strip()
            or type(self.b2_executable) is not bool
            or not isinstance(self.fold_id, str)
            or not self.fold_id.strip()
        ):
            raise ResearchError("Invalid blinded episode identity, signal, or B2 verdict")
        for name in ("reference_price", "hard_stop", "quantity", "tick"):
            object.__setattr__(self, name, decimal(getattr(self, name)))
        timestamp(self.window_end_ms)
        timestamp(self.data_through_ms)
        cut = self.signal.decision_ms
        if (
            cut % _WIDTH
            or self.window_end_ms <= cut
            or self.window_end_ms % _WIDTH
            or self.data_through_ms < cut
            or min(self.reference_price, self.hard_stop, self.quantity, self.tick) <= 0
            or self.signal.sign * (self.reference_price - self.hard_stop) <= 0
            or round_grid(self.hard_stop, self.tick, up=False) != self.hard_stop
        ):
            raise ResearchError("Invalid blinded episode clock or initial risk geometry")
        bars = tuple(self.structure_bars)
        if any(
            not isinstance(bar, Kline)
            or bar.frame != _STRUCTURE_FRAME
            or bar.symbol != self.signal.symbol
            for bar in bars
        ) or any(left.open_ms >= right.open_ms for left, right in pairwise(bars)):
            raise ResearchError("Expected ordered, unique, same-symbol 4h structure bars")
        if any(bar.available_ms > cut for bar in bars):
            raise ResearchError(
                "Outcome-blind feasibility forbids post-cut structure bars (available_ms > decision_ms)"
            )
        object.__setattr__(self, "structure_bars", bars)
        if self.b2_verdict_receipt is not None:
            receipt = self.b2_verdict_receipt
            if (
                not isinstance(receipt, FrozenB2VerdictReceipt)
                or receipt.episode_id != self.episode_id
                or receipt.symbol != self.signal.symbol
                or receipt.decision_ms != cut
                or receipt.b2_executable != self.b2_executable
            ):
                raise ResearchError("Frozen B2 verdict receipt does not match blinded episode")
            if self.first_rejection is None and receipt.first_rejection is not None:
                object.__setattr__(self, "first_rejection", receipt.first_rejection)
            if not self.blockers and receipt.blockers:
                object.__setattr__(self, "blockers", receipt.blockers)
        if self.first_rejection is not None:
            object.__setattr__(self, "first_rejection", ExitRejection(self.first_rejection))
        object.__setattr__(self, "blockers", tuple(self.blockers))


@dataclass(frozen=True, slots=True)
class EmpiricalArmResult:
    """Single-arm empirical evaluation including settled funding and Track A1 Trade binding."""

    arm: str
    status: str
    censor_reason: str | None
    synthetic_arm: ArmOutcome
    funding: tuple[FundingCashflow, ...]
    funding_reconciliation: FundingReconciliation
    trade: Trade | None
    gross_pnl_usdt: Decimal | None
    fees_usdt: Decimal | None
    slippage_usdt: Decimal | None
    signed_net_pnl_usdt: Decimal | None
    signed_net_r: Decimal | None
    signed_net_return: Decimal | None
    adverse_funding_net_pnl_usdt: Decimal | None
    adverse_funding_net_r: Decimal | None
    adverse_funding_net_return: Decimal | None


@dataclass(frozen=True, slots=True)
class EmpiricalEpisodeResult:
    """Single deduplicated episode evaluated across Arms A-D with funding and cohort provenance."""

    cohort: ExitCohort
    episode_id: str
    symbol: str
    decision_ms: int
    fold_id: str
    b2_executable: bool
    status: str
    opened: Fill | None
    initial_stop: Decimal | None
    initial_risk: Decimal | None
    synthetic_outcome: EpisodeOutcome
    arms: MappingProxyType  # arm -> EmpiricalArmResult


@dataclass(frozen=True, slots=True)
class ConcentrationDiagnostic:
    """Prospective LLWO / L2LWO concentration fragility check (Sol Amendment A3)."""

    series_name: str
    observation_count: int
    positive_winner_count: int
    full_sum_r: Decimal
    full_mean_r: Decimal | None
    leave_1_removed_ids: tuple[str, ...]
    leave_1_removed_r: Decimal
    leave_1_remaining_count: int
    leave_1_sum_r: Decimal
    leave_1_mean_r: Decimal | None
    top1_share_of_net_gain: Decimal | None
    leave_2_removed_ids: tuple[str, ...]
    leave_2_removed_r: Decimal
    leave_2_remaining_count: int
    leave_2_sum_r: Decimal
    leave_2_mean_r: Decimal | None
    top2_share_of_net_gain: Decimal | None
    fragile_leave_1: bool
    fragile_leave_2: bool
    top1_share_exceeds_50pct: bool
    status: str  # CONCENTRATION_FRAGILE | CONCENTRATION_OK | NOT_POSITIVE_EDGE


@dataclass(frozen=True, slots=True)
class ProfitCaptureDiagnostic:
    """Prospective diagnostic profit-capture summary (Sol Amendment A3)."""

    arm: str
    horizon_hours: int
    return_basis: str
    denominator_rule: str
    nonpositive_mfe_rule: str
    complete_arm_count: int
    eligible_positive_mfe_count: int
    nonpositive_mfe_count: int
    censored_horizon_count: int
    accounting_conserved: bool
    mean_episode_capture: Decimal | None
    median_episode_capture: Decimal | None
    pooled_ratio_capture: Decimal | None
    mean_positive_mfe: Decimal | None
    mean_eligible_modeled_return: Decimal | None
    diagnostic_only: bool = True


@dataclass(frozen=True, slots=True)
class DependenceAwareInterval:
    """Synchronized UTC-day cluster & circular-block bootstrap interval for paired contrasts."""

    observation_count: int
    active_utc_days: int
    point_estimate_r: Decimal | None
    iid_se_r: Decimal | None
    cluster_se_r: Decimal | None
    cluster_effective_n: int | None
    cluster_ci_95: tuple[Decimal, Decimal] | None
    block_results: MappingProxyType
    conservative_effective_n: int | None
    conservative_lower_80_r: Decimal | None
    conservative_upper_95_r: Decimal | None
    conservative_ci_95: tuple[Decimal, Decimal] | None
    conservative_one_sided_p_value: Decimal | None


@dataclass(frozen=True, slots=True)
class PairedContrastResult:
    """Paired net-R contrast on a matched-entry cohort with uncertainty & concentration."""

    contrast: str
    arm: str
    reference_arm: str
    cohort_scope: str
    pair_count: int
    episode_ids: tuple[str, ...]
    mean_adverse_delta_r: Decimal | None
    sum_adverse_delta_r: Decimal
    mean_signed_delta_r: Decimal | None
    sum_signed_delta_r: Decimal
    win_rate_delta_positive: Decimal | None
    interval_adverse_r: DependenceAwareInterval
    concentration_adverse_r: ConcentrationDiagnostic


@dataclass(frozen=True, slots=True)
class PolicyLevelArmComparison:
    """Policy-level comparison on the original evaluated opportunity population."""

    arm: str
    policy_rule: UnavailableTargetPolicy
    evaluated_opportunity_count: int
    native_complete_count: int
    unavailable_handled_count: int
    no_target_handled_count: int
    wrong_side_target_handled_count: int
    censored_excluded_count: int
    resolved_policy_count: int
    accounting_conserved: bool
    mean_adverse_net_r: Decimal | None
    sum_adverse_net_r: Decimal
    mean_signed_net_r: Decimal | None
    sum_signed_net_r: Decimal
    paired_vs_arm_a: PairedContrastResult | None
    concentration_adverse_r: ConcentrationDiagnostic
    episode_provenance: MappingProxyType  # episode_id -> NATIVE | NO_TRADE_ZERO_R | FALLBACK_TO_ARM_A


@dataclass(frozen=True, slots=True)
class StressScenarioArmSummary:
    """Single-arm metrics under one of the 6 cost/funding stress scenarios."""

    label: str
    description: str
    costs: CostModel
    cost_multiplier: Decimal
    funding_multiplier: Decimal
    trade_count: int
    episode_ids: tuple[str, ...]
    fixed_episode_parity: bool
    gross_pnl_usdt: Decimal
    fees_usdt: Decimal
    slippage_usdt: Decimal
    funding_reconciliation: FundingReconciliation
    stressed_adverse_funding_debit_usdt: Decimal
    adverse_funding_net_pnl_usdt: Decimal
    adverse_funding_cumulative_net_r: Decimal
    adverse_funding_net_expectancy_r: Decimal | None
    signed_net_pnl_usdt: Decimal
    signed_cumulative_net_r: Decimal
    signed_net_expectancy_r: Decimal | None
    ledger_hash: str


@dataclass(frozen=True, slots=True)
class PortfolioRiskSummary:
    """Portfolio MTM equity curve, marked max drawdown, realized drawdown & CVaR05."""

    arm: str
    trade_count: int
    initial_equity_usdt: Decimal
    initial_equity_r: Decimal
    mark_to_market_usdt: MappingProxyType | None
    realized_metrics_usdt: MappingProxyType | None
    marked_max_drawdown_usdt: Decimal | None
    marked_max_drawdown_percent_usdt: Decimal | None
    marked_max_drawdown_r: Decimal
    marked_max_drawdown_percent_r: Decimal
    realized_max_drawdown_r: Decimal
    cvar_05_adverse_r: Decimal | None
    cvar_05_signed_r: Decimal | None
    equal_risk_daily_series: tuple[MappingProxyType, ...]
    equal_risk_daily_sharpe_profile: MappingProxyType | None


@dataclass(frozen=True, slots=True)
class EmpiricalStudyReport:
    """Complete SCI-EXIT-02 empirical adapter output for one isolated cohort."""

    schema: str
    cohort: ExitCohort
    diagnostic_only: bool
    verdict_receipts_enforced: bool
    arm_specifications: MappingProxyType
    forward_attribution_horizon_spec: MappingProxyType
    ledger_v2_trial_mapping: MappingProxyType
    accounting: MappingProxyType
    episodes: tuple[EmpiricalEpisodeResult, ...]
    common_pairwise_contrasts: MappingProxyType
    common_four_arm_contrasts: MappingProxyType
    policy_level_comparisons: MappingProxyType
    stress_matrix_by_arm: MappingProxyType
    stress_matrix_paired_vs_arm_a: MappingProxyType
    portfolio_risk_by_arm: MappingProxyType
    profit_capture_by_arm: MappingProxyType
    concentration_by_arm: MappingProxyType
    forward_scorecards_by_arm: MappingProxyType
    upstream_funnel_attrition: MappingProxyType | None
    upstream_blocker_cooccurrence: MappingProxyType | None


@dataclass(frozen=True, slots=True)
class BlindedFeasibilityReport:
    """Outcome-blind feasibility report with strict zero-outcome-read accounting."""

    schema: str
    cohort: ExitCohort
    outcome_prices_read: int
    post_cut_bars_read: int
    post_cut_funding_read: int
    trial_increment: int
    m_global_unchanged: int
    raw_input_count: int
    deduplicated_episode_count: int
    b2_executable_count: int
    b2_non_executable_count: int
    b2_ineligible_count: int
    planned_boundary_exclusion_count: int
    insufficient_data_through_count: int
    fixed_geometry_invalid_count: int
    blinded_eligible_count: int
    accounting_conserved: bool
    arm_pre_entry_availability: MappingProxyType
    common_four_arm_blinded_available_count: int
    structure_availability_rate: Decimal | None
    by_symbol: MappingProxyType
    by_fold: MappingProxyType
    upstream_funnel_attrition: MappingProxyType | None
    upstream_blocker_cooccurrence: MappingProxyType | None


def _zero_funding_reconciliation() -> FundingReconciliation:
    return FundingReconciliation(
        crossing_count=0,
        adverse_crossing_count=0,
        favorable_crossing_count=0,
        zero_crossing_count=0,
        mark_proxy_crossing_count=0,
        adverse_funding_debit_usdt=ZERO,
        favorable_funding_credit_usdt=ZERO,
        signed_funding_pnl_usdt=ZERO,
        signed_reconciliation_delta_usdt=ZERO,
        reconciliation_exact=True,
    )


def _contiguous_execution_prefix(episode: MatchedEpisode) -> tuple[Kline, ...]:
    cut = episode.signal.decision_ms
    data_through = min(episode.data_through_ms, episode.window_end_ms - 1)
    prefix = []
    expected = cut
    for bar in episode.bars:
        if bar.close_ms > data_through or bar.open_ms != expected:
            break
        prefix.append(bar)
        expected = bar.close_ms
    return tuple(prefix)


@exact
def compute_cvar_05(values: Sequence[Decimal]) -> Decimal | None:
    """Mean of the worst 5% of observations with fractional boundary weighting."""
    sample = sorted(decimal(v) for v in values)
    n = len(sample)
    if n == 0:
        return None
    tail = D("0.05") * D(n)
    whole = int(tail)
    frac = tail - whole
    if whole == 0:
        return sample[0]
    total = sum(sample[:whole], ZERO)
    if frac > 0 and whole < n:
        total += sample[whole] * frac
    return total / tail


@exact
def _settle_arm_funding(
    episode: MatchedEpisode,
    opened: Fill,
    arm: ArmOutcome,
    prefix: tuple[Kline, ...],
    funding_records: tuple[Funding, ...],
    *,
    strict_cadence: bool = True,
) -> tuple[tuple[FundingCashflow, ...], bool]:
    """Replay causal funding settlements aligned with EXIT_CONTRACT_V1 bar event precedence.

    Returns ``(funding_cashflows, funding_gap_detected)``.
    Precedence per 5m bar ``[bar.open_ms, bar.close_ms]`` matches ``simulator.py``:
      1. Next-open entry and gap stop at ``bar.open_ms``.
      2. Strictly interior funding (``bar.open_ms <= when < bar.close_ms``, ``when > opened.time_ms``).
      3. Intrabar stop or target fills at ``bar.close_ms``.
      4. Boundary funding at ``bar.close_ms`` (if ``when > opened.time_ms`` and position still open).
      5. ``TIME_EXIT`` at ``bar.close_ms``.
    """
    if arm.status != "COMPLETE" or not arm.exits:
        return (), False

    terminal_ms = arm.exits[-1].time_ms
    events: list[tuple[int, Funding | None]] = []
    cadence = Cadence()
    for row in funding_records:
        if row.available_ms > terminal_ms:
            break
        previous = cadence.previous_ms
        missing = cadence.observe(row.event_ms, row.interval_hours)
        if missing and strict_cadence:
            for step in range(1, missing + 1):
                when = previous + step * cadence.interval_ms
                if opened.time_ms < when <= terminal_ms:
                    events.append((when, None))
        if opened.time_ms < row.event_ms <= terminal_ms:
            events.append((row.event_ms, row))
    if cadence.interval_ms and strict_cadence:
        when = cadence.previous_ms + cadence.interval_ms
        if opened.time_ms < when <= terminal_ms:
            events.append((when, None))

    if not events:
        return (), False

    # Classify exits per bar with exact EXIT_CONTRACT_V1 stop/target/time precedence.
    # Replaying the exact active stop prevents any ambiguity when a bar[i] close_ms equals
    # bar[i+1] open_ms (e.g., TP1 + BE ratchet on bar[i] followed by gap BE stop on bar[i+1]).
    sign = episode.signal.sign
    trail = _FIXED_TRAIL if arm.arm == "C" else (_ADAPTIVE_TRAIL if arm.arm == "D" else None)
    stop = episode.hard_stop
    watermark = opened.price
    target_index = 0
    open_exits_by_bar: dict[int, list[Fill]] = defaultdict(list)
    intrabar_exits_by_bar: dict[int, list[Fill]] = defaultdict(list)
    time_exits_by_bar: dict[int, list[Fill]] = defaultdict(list)

    exit_cursor = 0
    total_exits = len(arm.exits)
    target_labels = {target.label for target in arm.targets}
    for bar_idx, bar in enumerate(prefix):
        if exit_cursor >= total_exits or bar.open_ms > terminal_ms:
            break
        adverse, favorable = (bar.low, bar.high) if sign > 0 else (bar.high, bar.low)
        if sign * (adverse - stop) <= 0:
            gap = sign * (bar.open - stop) <= 0
            row = arm.exits[exit_cursor]
            exit_cursor += 1
            if gap:
                open_exits_by_bar[bar_idx].append(row)
            else:
                intrabar_exits_by_bar[bar_idx].append(row)
            break

        while (
            exit_cursor < total_exits
            and arm.exits[exit_cursor].time_ms == bar.close_ms
            and arm.exits[exit_cursor].reason in target_labels
        ):
            row = arm.exits[exit_cursor]
            exit_cursor += 1
            intrabar_exits_by_bar[bar_idx].append(row)
            target_index += 1

        if (
            exit_cursor < total_exits
            and arm.exits[exit_cursor].time_ms == bar.close_ms
            and arm.exits[exit_cursor].reason == "TIME_EXIT"
        ):
            time_exits_by_bar[bar_idx].append(arm.exits[exit_cursor])
            exit_cursor += 1
            break

        watermark = sign * max(sign * watermark, sign * favorable)
        if trail is not None and target_index:
            if trail.breakeven_reference is not None:
                breakeven = round_grid(opened.price, episode.tick, up=sign < 0)
                if sign * breakeven > sign * stop:
                    stop = breakeven
            if bar_idx + 1 >= trail.lookback:
                candidate = _trail_stop(episode, trail, bar_idx, prefix, watermark)
                if sign * candidate > sign * stop:
                    stop = candidate

    event_iter = iter(sorted(events, key=lambda pair: pair[0]))
    nxt = next(event_iter, None)
    remaining = opened.quantity
    last_close: Decimal | None = None
    settled: list[FundingCashflow] = []

    for bar_idx, bar in enumerate(prefix):
        if remaining <= 0 or bar.open_ms > terminal_ms:
            break
        # 1. Gap stop at bar.open_ms.
        for row in open_exits_by_bar.get(bar_idx, ()):
            remaining -= row.quantity
        if remaining <= 0:
            break

        # 2. Strictly interior funding: when < bar.close_ms.
        while nxt is not None and nxt[0] < bar.close_ms:
            when, record = nxt
            nxt = next(event_iter, None)
            if when <= opened.time_ms:
                continue
            if record is None:
                return tuple(settled), True
            settled.append(
                funding_cashflow(
                    record,
                    sign=sign,
                    quantity=remaining,
                    last_closed_price=last_close,
                    multiplier=D(1),
                )
            )

        last_close = bar.close

        # 3. Intrabar stop / target exits at bar.close_ms.
        for row in intrabar_exits_by_bar.get(bar_idx, ()):
            remaining -= row.quantity

        # 4. Boundary funding at bar.close_ms (only if position remains open after intrabar exits).
        while nxt is not None and nxt[0] == bar.close_ms:
            when, record = nxt
            nxt = next(event_iter, None)
            if when <= opened.time_ms or remaining <= 0:
                continue
            if record is None:
                return tuple(settled), True
            settled.append(
                funding_cashflow(
                    record,
                    sign=sign,
                    quantity=remaining,
                    last_closed_price=last_close,
                    multiplier=D(1),
                )
            )

        # 5. TIME_EXIT at bar.close_ms.
        for row in time_exits_by_bar.get(bar_idx, ()):
            remaining -= row.quantity

    return tuple(settled), False


@exact
def _build_arm_trade(
    episode: MatchedEpisode,
    opened: Fill,
    initial_risk: Decimal,
    arm: ArmOutcome,
    funding: tuple[FundingCashflow, ...],
) -> Trade:
    """Convert one completed SCI-EXIT-02 arm outcome + funding into a Track A1 ``Trade``."""
    sign = episode.signal.sign
    unit_risk = initial_risk / opened.quantity
    trailing = None
    if arm.arm == "C":
        trailing = TrailingRule(
            _FIXED_TRAIL.activate_after,
            True,
            _FIXED_TRAIL.frame,
            _FIXED_TRAIL.period,
            _FIXED_TRAIL.multiplier,
            tick=episode.tick,
        )
    elif arm.arm == "D":
        trailing = TrailingRule(
            _ADAPTIVE_TRAIL.activate_after,
            False,
            _ADAPTIVE_TRAIL.frame,
            _ADAPTIVE_TRAIL.period,
            _ADAPTIVE_TRAIL.multiplier,
            tick=episode.tick,
        )
    intent = TradeIntent(
        replace(episode.signal, signal_id=f"{episode.signal.symbol}:{episode.episode_id}"),
        ExitPlan(episode.hard_stop, arm.targets, unit_risk, _FIXED.max_hold_ms, trailing),
        entry_invalidation_price=episode.hard_stop,
    )
    gross = sum(
        (sign * (row.reference_price - opened.reference_price) * row.quantity for row in arm.exits),
        ZERO,
    )
    fees = opened.fee + sum((row.fee for row in arm.exits), ZERO)
    slippage = opened.slippage + sum((row.slippage for row in arm.exits), ZERO)
    funding_pnl = sum((row.cashflow for row in funding), ZERO)
    net_pnl = gross - fees - slippage + funding_pnl
    return Trade(
        intent=intent,
        opened=opened,
        exits=arm.exits,
        funding=funding,
        initial_risk=initial_risk,
        gross_pnl=gross,
        fees=fees,
        slippage=slippage,
        funding_pnl=funding_pnl,
        net_pnl=net_pnl,
        net_r=net_pnl / initial_risk,
    )


@exact
def compute_concentration_diagnostic(
    series_name: str,
    observations: Sequence[tuple[str, Decimal]],
) -> ConcentrationDiagnostic:
    """Prospective LLWO / L2LWO concentration fragility diagnostic (Sol Amendment A3).

    Triggers ``CONCENTRATION_FRAGILE`` when full-sample mean is strictly positive and ANY of:
      1. Removing the single largest positive winner yields mean <= 0 (or empty sample);
      2. Removing the two largest positive winners yields mean <= 0 (or empty sample);
      3. The single largest positive winner accounts for >50% of total net R gain.
    """
    rows = tuple((str(ep_id), decimal(val)) for ep_id, val in observations)
    n = len(rows)
    full_sum = sum((val for _, val in rows), ZERO)
    full_mean = ratio(full_sum, n)
    positives = sorted(
        ((ep_id, val) for ep_id, val in rows if val > 0),
        key=lambda item: (-item[1], item[0]),
    )

    def _leave_k(k: int):
        removed = positives[:k]
        removed_ids = tuple(ep_id for ep_id, _ in removed)
        removed_sum = sum((val for _, val in removed), ZERO)
        rem_count = n - len(removed)
        rem_sum = full_sum - removed_sum
        rem_mean = ratio(rem_sum, rem_count)
        share = ratio(removed_sum, full_sum) if full_sum > 0 else None
        return removed_ids, removed_sum, rem_count, rem_sum, rem_mean, share

    l1_ids, l1_rem_r, l1_cnt, l1_sum, l1_mean, top1_share = _leave_k(1)
    l2_ids, l2_rem_r, l2_cnt, l2_sum, l2_mean, top2_share = _leave_k(2)

    if full_mean is not None and full_mean > 0:
        fragile_1 = l1_mean is None or l1_mean <= 0
        fragile_2 = l2_mean is None or l2_mean <= 0
        top1_gt_50 = top1_share is not None and top1_share > D("0.50")
        status = (
            "CONCENTRATION_FRAGILE"
            if (fragile_1 or fragile_2 or top1_gt_50)
            else "CONCENTRATION_OK"
        )
    else:
        fragile_1 = False
        fragile_2 = False
        top1_gt_50 = False
        status = "NOT_POSITIVE_EDGE"

    return ConcentrationDiagnostic(
        series_name=series_name,
        observation_count=n,
        positive_winner_count=len(positives),
        full_sum_r=full_sum,
        full_mean_r=full_mean,
        leave_1_removed_ids=l1_ids,
        leave_1_removed_r=l1_rem_r,
        leave_1_remaining_count=l1_cnt,
        leave_1_sum_r=l1_sum,
        leave_1_mean_r=l1_mean,
        top1_share_of_net_gain=top1_share,
        leave_2_removed_ids=l2_ids,
        leave_2_removed_r=l2_rem_r,
        leave_2_remaining_count=l2_cnt,
        leave_2_sum_r=l2_sum,
        leave_2_mean_r=l2_mean,
        top2_share_of_net_gain=top2_share,
        fragile_leave_1=fragile_1,
        fragile_leave_2=fragile_2,
        top1_share_exceeds_50pct=top1_gt_50,
        status=status,
    )


@exact
def compute_profit_capture_diagnostic(
    arm: str,
    episodes: Sequence[EmpiricalEpisodeResult],
    *,
    horizon_hours: int = PRIMARY_PROFIT_CAPTURE_HORIZON_HOURS,
    return_basis: str = "ADVERSE_FUNDING_AFTER_COST_RETURN",
) -> ProfitCaptureDiagnostic:
    """Prospective diagnostic profit capture against complete-horizon MFE (Sol Amendment A3).

    Prospective lock:
      - Horizon: default 6h (the shared executable holding cap; must be a supported
        forward-attribution horizon).
      - Numerator: after-cost modeled exit return (``adverse_funding_net_return`` by default,
        or ``signed_net_return`` when ``return_basis == 'SIGNED_FUNDING_AFTER_COST_RETURN'``).
      - Denominator: unsigned ``mfe`` over the complete ``horizon_hours`` window from the
        adverse entry fill price.
      - Nonpositive MFE handling: episodes with ``mfe is None`` or ``mfe <= 0`` are excluded
        from the ratio denominator (never divided by zero or clamped) and counted explicitly
        in ``nonpositive_mfe_count``.
      - Incomplete / censored horizons: excluded from ratio denominator and counted in
        ``censored_horizon_count``.
      - Aggregation: reports both unweighted ``mean_episode_capture`` (and median) AND
        ``pooled_ratio_capture = sum(modeled_return) / sum(mfe)`` on the identical positive-MFE
        eligible set.
    """
    supported = set(FORWARD_ATTRIBUTION_HORIZON_SPEC["all_attribution_hours"])
    if horizon_hours not in supported:
        raise ResearchError(f"Unsupported profit-capture horizon: {horizon_hours}h")
    if return_basis not in {
        "ADVERSE_FUNDING_AFTER_COST_RETURN",
        "SIGNED_FUNDING_AFTER_COST_RETURN",
    }:
        raise ResearchError(f"Unsupported profit-capture return basis: {return_basis}")

    complete_arm_count = 0
    nonpositive_mfe_count = 0
    censored_horizon_count = 0
    ratios: list[Decimal] = []
    eligible_returns: list[Decimal] = []
    eligible_mfes: list[Decimal] = []

    for ep in episodes:
        if ep.status != "EVALUATED" or arm not in ep.arms:
            continue
        arm_res: EmpiricalArmResult = ep.arms[arm]
        if arm_res.status != "COMPLETE":
            continue
        complete_arm_count += 1
        obs = next(
            (row for row in arm_res.synthetic_arm.forward if row.horizon_hours == horizon_hours),
            None,
        )
        if obs is None or obs.censor_reason is not None:
            censored_horizon_count += 1
            continue
        if obs.mfe is None or obs.mfe <= 0:
            nonpositive_mfe_count += 1
            continue
        ret = (
            arm_res.adverse_funding_net_return
            if return_basis == "ADVERSE_FUNDING_AFTER_COST_RETURN"
            else arm_res.signed_net_return
        )
        eligible_returns.append(ret)
        eligible_mfes.append(obs.mfe)
        ratios.append(ret / obs.mfe)

    eligible_count = len(ratios)
    sorted_ratios = sorted(ratios)
    conserved = complete_arm_count == (
        eligible_count + nonpositive_mfe_count + censored_horizon_count
    )
    return ProfitCaptureDiagnostic(
        arm=arm,
        horizon_hours=horizon_hours,
        return_basis=return_basis,
        denominator_rule=f"COMPLETE_ARM_AND_COMPLETE_{horizon_hours}H_HORIZON_WITH_MFE_GT_ZERO",
        nonpositive_mfe_rule="EXCLUDE_FROM_RATIO_AND_COUNT_SEPARATELY_NO_ZERO_DIVISION_NO_CLAMP",
        complete_arm_count=complete_arm_count,
        eligible_positive_mfe_count=eligible_count,
        nonpositive_mfe_count=nonpositive_mfe_count,
        censored_horizon_count=censored_horizon_count,
        accounting_conserved=conserved,
        mean_episode_capture=mean(ratios),
        median_episode_capture=percentile(sorted_ratios, D("0.50")),
        pooled_ratio_capture=ratio(sum(eligible_returns, ZERO), sum(eligible_mfes, ZERO)),
        mean_positive_mfe=mean(eligible_mfes),
        mean_eligible_modeled_return=mean(eligible_returns),
        diagnostic_only=True,
    )


@exact
def compute_dependence_aware_interval(
    observations: Sequence[tuple[str, int, Decimal]],
    *,
    block_days: Sequence[int] = DEFAULT_BOOTSTRAP_BLOCK_DAYS,
    seeds: Sequence[int] = DEFAULT_BOOTSTRAP_SEEDS,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
) -> DependenceAwareInterval:
    """Dependence-aware UTC-day cluster & circular-block bootstrap interval for paired deltas.

    Each observation is ``(fold_id, entry_decision_ms, delta_r)``. All symbols triggered on
    the same ``(fold_id, entry_utc_day)`` are resampled together as one synchronized cluster,
    respecting fold boundaries and retaining zero-activity days inside each fold span.
    """
    rows = tuple((fold, int(ms), decimal(val)) for fold, ms, val in observations)
    n = len(rows)
    if len(block_days) != len(seeds) or not block_days or resamples < 1:
        raise ResearchError("Invalid bootstrap block lengths, seeds, or resample count")
    if n == 0:
        return DependenceAwareInterval(
            observation_count=0,
            active_utc_days=0,
            point_estimate_r=None,
            iid_se_r=None,
            cluster_se_r=None,
            cluster_effective_n=None,
            cluster_ci_95=None,
            block_results=MappingProxyType({}),
            conservative_effective_n=None,
            conservative_lower_80_r=None,
            conservative_upper_95_r=None,
            conservative_ci_95=None,
            conservative_one_sided_p_value=None,
        )

    deltas = tuple(val for _, _, val in rows)
    point = mean(deltas)
    iid_se: Decimal | None = None
    if n >= 2:
        iid_var = sum(((v - point) ** 2 for v in deltas), ZERO) / D(n - 1)
        iid_se = (iid_var / D(n)).sqrt()

    # Group by synchronized (fold_id, entry_utc_day) clusters.
    by_fold_day: dict[tuple[str, int], list[Decimal]] = defaultdict(list)
    fold_days: dict[str, list[int]] = defaultdict(list)
    for fold, ms, val in rows:
        day = ms // DAY
        by_fold_day[(fold, day)].append(val)
        fold_days[fold].append(day)

    active_clusters = len(by_fold_day)
    cluster_se: Decimal | None = None
    cluster_eff_n: int | None = None
    cluster_ci_95: tuple[Decimal, Decimal] | None = None
    if active_clusters >= 2:
        # Cluster-robust SE for ratio mean = sum(delta_i) / sum(n_c):
        # Var(mean) = (G / (G - 1)) * sum_g (sum_{i in g} (delta_i - mean))^2 / n^2
        cluster_residuals = [
            sum((val - point for val in vals), ZERO) for vals in by_fold_day.values()
        ]
        var_cluster = (
            D(active_clusters)
            / D(active_clusters - 1)
            * sum((res**2 for res in cluster_residuals), ZERO)
            / D(n * n)
        )
        cluster_se = var_cluster.sqrt()
        z95 = D(str(NormalDist().inv_cdf(0.975)))
        cluster_ci_95 = (point - z95 * cluster_se, point + z95 * cluster_se)
        if iid_se is not None and iid_se > 0:
            deff = max(D(1), (cluster_se / iid_se) ** 2)
            cluster_eff_n = floor(float(D(n) / deff))

    # Build contiguous fold calendars (retaining zero-activity days inside each fold).
    fold_series: list[tuple[tuple[Decimal, int], ...]] = []
    for fold in sorted(fold_days):
        lo, hi = min(fold_days[fold]), max(fold_days[fold])
        entries = []
        for day in range(lo, hi + 1):
            vals = by_fold_day.get((fold, day), ())
            entries.append((sum(vals, ZERO), len(vals)))
        fold_series.append(tuple(entries))

    block_results: dict[str, MappingProxyType] = {}
    lowers_80: list[Decimal] = []
    uppers_95: list[Decimal] = []
    ci95_lows: list[Decimal] = []
    ci95_highs: list[Decimal] = []
    eff_ns: list[int] = []
    p_values: list[Decimal] = []

    for length, seed in zip(block_days, seeds, strict=True):
        if length < 1:
            raise ResearchError("Bootstrap block length must be positive")
        rng = Random(seed)
        boot_means: list[Decimal] = []
        null_exceed = 0
        valid_draws = 0
        # Precompute wrapped day tuples per fold for circular block sampling.
        wrapped_folds = []
        for series in fold_series:
            m = len(series)
            width = min(length, m)
            wrapped_folds.append((m, width, series + series[: width - 1]))

        for _ in range(resamples):
            draw_sum = ZERO
            draw_cnt = 0
            for m, width, wrapped in wrapped_folds:
                taken = 0
                while taken < m:
                    start = rng.randrange(m)
                    step = min(width, m - taken)
                    for idx in range(start, start + step):
                        s, c = wrapped[idx]
                        draw_sum += s
                        draw_cnt += c
                    taken += step
            if draw_cnt > 0:
                valid_draws += 1
                bmean = draw_sum / D(draw_cnt)
                boot_means.append(bmean)
                # One-sided null-centered test H0: E[delta] <= 0.
                if (bmean - point) >= point:
                    null_exceed += 1

        if valid_draws >= 2:
            boot_means.sort()
            b_avg = mean(boot_means)
            b_se = (
                sum(((v - b_avg) ** 2 for v in boot_means), ZERO) / D(valid_draws - 1)
            ).sqrt()
            eff_n: int | None = None
            if iid_se is not None and iid_se > 0:
                deff = max(D(1), (b_se / iid_se) ** 2)
                eff_n = floor(float(D(n) / deff))
                eff_ns.append(eff_n)
            lo_80 = percentile(boot_means, D("0.20"))
            hi_95 = percentile(boot_means, D("0.95"))
            ci_lo = percentile(boot_means, D("0.025"))
            ci_hi = percentile(boot_means, D("0.975"))
            pval = D(null_exceed + 1) / D(valid_draws + 1)
            lowers_80.append(lo_80)
            uppers_95.append(hi_95)
            ci95_lows.append(ci_lo)
            ci95_highs.append(ci_hi)
            p_values.append(pval)
            block_results[f"{length}d"] = MappingProxyType(
                {
                    "block_days": length,
                    "seed": seed,
                    "resamples": resamples,
                    "valid_draws": valid_draws,
                    "se_block_r": b_se,
                    "effective_n": eff_n,
                    "lower_80_r": lo_80,
                    "upper_95_r": hi_95,
                    "ci_95": (ci_lo, ci_hi),
                    "one_sided_p_value": pval,
                }
            )
        else:
            block_results[f"{length}d"] = MappingProxyType(
                {
                    "block_days": length,
                    "seed": seed,
                    "resamples": resamples,
                    "valid_draws": valid_draws,
                    "se_block_r": None,
                    "effective_n": None,
                    "lower_80_r": None,
                    "upper_95_r": None,
                    "ci_95": None,
                    "one_sided_p_value": None,
                }
            )

    return DependenceAwareInterval(
        observation_count=n,
        active_utc_days=active_clusters,
        point_estimate_r=point,
        iid_se_r=iid_se,
        cluster_se_r=cluster_se,
        cluster_effective_n=cluster_eff_n,
        cluster_ci_95=cluster_ci_95,
        block_results=MappingProxyType(block_results),
        conservative_effective_n=min(eff_ns) if eff_ns else None,
        conservative_lower_80_r=min(lowers_80) if lowers_80 else None,
        conservative_upper_95_r=max(uppers_95) if uppers_95 else None,
        conservative_ci_95=(min(ci95_lows), max(ci95_highs)) if ci95_lows else None,
        conservative_one_sided_p_value=max(p_values) if p_values else None,
    )


@exact
def _build_paired_contrast(
    contrast: str,
    arm: str,
    ref_arm: str,
    cohort_scope: str,
    paired_rows: Sequence[tuple[str, str, int, Decimal, Decimal]],
    *,
    bootstrap_block_days: Sequence[int],
    bootstrap_seeds: Sequence[int],
    bootstrap_resamples: int,
) -> PairedContrastResult:
    """Summarize paired (arm - ref_arm) after-cost net-R differences."""
    ep_ids = tuple(row[0] for row in paired_rows)
    adverse_deltas = tuple(row[3] for row in paired_rows)
    signed_deltas = tuple(row[4] for row in paired_rows)
    n = len(paired_rows)
    wins = sum(1 for v in adverse_deltas if v > 0)
    interval = compute_dependence_aware_interval(
        tuple((row[1], row[2], row[3]) for row in paired_rows),
        block_days=bootstrap_block_days,
        seeds=bootstrap_seeds,
        resamples=bootstrap_resamples,
    )
    concentration = compute_concentration_diagnostic(
        f"{contrast}:{cohort_scope}",
        tuple((row[0], row[3]) for row in paired_rows),
    )
    return PairedContrastResult(
        contrast=contrast,
        arm=arm,
        reference_arm=ref_arm,
        cohort_scope=cohort_scope,
        pair_count=n,
        episode_ids=ep_ids,
        mean_adverse_delta_r=mean(adverse_deltas),
        sum_adverse_delta_r=sum(adverse_deltas, ZERO),
        mean_signed_delta_r=mean(signed_deltas),
        sum_signed_delta_r=sum(signed_deltas, ZERO),
        win_rate_delta_positive=ratio(D(wins), n),
        interval_adverse_r=interval,
        concentration_adverse_r=concentration,
    )


@exact
def _compute_arm_stress_matrix(
    trades: Sequence[Trade],
    stress_specs: Sequence[StressScenarioSpec],
    *,
    start_ms: int,
    end_ms: int,
    symbols: tuple[str, ...],
    initial_equity_usdt: Decimal,
    arm: str,
) -> tuple[dict[str, StressScenarioArmSummary], dict[str, dict[str, tuple[Decimal, Decimal]]]]:
    """Run the 6-scenario cost/funding stress matrix on fixed episodes for one arm."""
    baseline_ids = tuple(trade.intent.entry.signal_id for trade in trades)
    funding_rec = aggregate_funding_reconciliation(trades)
    adverse_debits = tuple(
        reconcile_trade_funding(trade).adverse_funding_debit_usdt for trade in trades
    )
    summaries: dict[str, StressScenarioArmSummary] = {}
    per_episode_r: dict[str, dict[str, tuple[Decimal, Decimal]]] = {}

    for spec in stress_specs:
        repriced = tuple(reprice_trade_friction(trade, spec.costs) for trade in trades)
        ids = tuple(trade.intent.entry.signal_id for trade in repriced)
        gross = sum((trade.gross_pnl for trade in repriced), ZERO)
        fees = sum((trade.fees for trade in repriced), ZERO)
        slippage = sum((trade.slippage for trade in repriced), ZERO)
        signed_net = sum((trade.net_pnl for trade in repriced), ZERO)
        signed_cum_r = sum((trade.net_r for trade in repriced), ZERO)
        stressed_debit = funding_rec.adverse_funding_debit_usdt * spec.funding_multiplier
        adverse_net = gross - fees - slippage - stressed_debit
        ep_map: dict[str, tuple[Decimal, Decimal]] = {}
        adverse_cum_r = ZERO
        for trade, debit in zip(repriced, adverse_debits, strict=True):
            adv_r = (
                trade.gross_pnl - trade.fees - trade.slippage - debit * spec.funding_multiplier
            ) / trade.initial_risk
            adverse_cum_r += adv_r
            ep_map[trade.intent.entry.signal_id] = (adv_r, trade.net_r)

        sim_result = SimulationResult(
            config=SimulationConfig(
                start_ms=start_ms,
                end_ms=end_ms,
                costs=spec.costs,
                initial_equity_usdt=initial_equity_usdt,
                execution_mode=NEXT_BAR_OPEN,
                funding_multiplier=spec.funding_multiplier,
            ),
            spec_hash=digest([EMPIRICAL_ADAPTER_SCHEMA, arm, spec.label]),
            symbols=symbols,
            decisions=(),
            trades=repriced,
            ambiguous_intrabar_count=0,
            data_gap_count=0,
            canceled_entry_count=0,
            suppressed_entry_count=0,
            execution_coverage=(),
        )
        n = len(repriced)
        summaries[spec.label] = StressScenarioArmSummary(
            label=spec.label,
            description=spec.description,
            costs=spec.costs,
            cost_multiplier=spec.cost_multiplier,
            funding_multiplier=spec.funding_multiplier,
            trade_count=n,
            episode_ids=ids,
            fixed_episode_parity=(ids == baseline_ids),
            gross_pnl_usdt=gross,
            fees_usdt=fees,
            slippage_usdt=slippage,
            funding_reconciliation=funding_rec,
            stressed_adverse_funding_debit_usdt=stressed_debit,
            adverse_funding_net_pnl_usdt=adverse_net,
            adverse_funding_cumulative_net_r=adverse_cum_r,
            adverse_funding_net_expectancy_r=ratio(adverse_cum_r, n),
            signed_net_pnl_usdt=signed_net,
            signed_cumulative_net_r=signed_cum_r,
            signed_net_expectancy_r=ratio(signed_cum_r, n),
            ledger_hash=sim_result.ledger_hash,
        )
        per_episode_r[spec.label] = ep_map
    return summaries, per_episode_r


@exact
def _compute_portfolio_risk(
    arm: str,
    trades: Sequence[Trade],
    tapes: tuple[MarketTape, ...],
    *,
    start_ms: int,
    end_ms: int,
    symbols: tuple[str, ...],
    initial_equity_usdt: Decimal,
    initial_equity_r: Decimal,
) -> PortfolioRiskSummary:
    """Compute USDT Track A1 MTM + equal-risk R-basis MTM equity curve, drawdowns & CVaR05."""
    ordered = tuple(
        sorted(trades, key=lambda row: (row.closed_ms, row.intent.entry.symbol, row.opened.time_ms))
    )
    if not ordered:
        return PortfolioRiskSummary(
            arm=arm,
            trade_count=0,
            initial_equity_usdt=initial_equity_usdt,
            initial_equity_r=initial_equity_r,
            mark_to_market_usdt=None,
            realized_metrics_usdt=None,
            marked_max_drawdown_usdt=None,
            marked_max_drawdown_percent_usdt=None,
            marked_max_drawdown_r=ZERO,
            marked_max_drawdown_percent_r=ZERO,
            realized_max_drawdown_r=ZERO,
            cvar_05_adverse_r=None,
            cvar_05_signed_r=None,
            equal_risk_daily_series=(),
            equal_risk_daily_sharpe_profile=None,
        )

    sim_result = SimulationResult(
        config=SimulationConfig(
            start_ms=start_ms,
            end_ms=end_ms,
            costs=_COSTS,
            initial_equity_usdt=initial_equity_usdt,
            execution_mode=NEXT_BAR_OPEN,
        ),
        spec_hash=digest([EMPIRICAL_ADAPTER_SCHEMA, arm, "PORTFOLIO_RISK"]),
        symbols=symbols,
        decisions=(),
        trades=ordered,
        ambiguous_intrabar_count=0,
        data_gap_count=0,
        canceled_entry_count=0,
        suppressed_entry_count=0,
        execution_coverage=(),
    )
    realized_metrics = calculate_metrics(sim_result, tapes=tapes)
    mtm_usdt = realized_metrics["mark_to_market"]
    max_dd_usdt = max(row["drawdown_usdt"] for row in mtm_usdt["daily_series"])

    # Equal-risk R-basis cashflows & MTM daily equity (matching Track A1 MARK_TO_MARKET_5M_CLOSE).
    cash_r_by_time: dict[int, Decimal] = defaultdict(lambda: ZERO)
    daily_cash_r: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for trade in ordered:
        risk = trade.initial_risk
        sign = trade.intent.entry.sign
        entry_flow = -trade.opened.fee / risk
        cash_r_by_time[trade.opened.time_ms] += entry_flow
        daily_cash_r[trade.opened.time_ms // DAY] += entry_flow
        for f_row in trade.funding:
            # Primary conservative R-basis uses adverse-only funding debits;
            # signed reconciliation is preserved on USDT metrics & funding_reconciliation.
            if f_row.cashflow < 0:
                flow = f_row.cashflow / risk
                cash_r_by_time[f_row.time_ms] += flow
                daily_cash_r[f_row.time_ms // DAY] += flow
        for x_row in trade.exits:
            flow = (sign * (x_row.price - trade.opened.price) * x_row.quantity - x_row.fee) / risk
            cash_r_by_time[x_row.time_ms] += flow
            daily_cash_r[x_row.time_ms // DAY] += flow

    # Realized cash-flow drawdown in R space.
    eq_r = peak_r = max_realized_dd_r = ZERO
    for _, flow in sorted(cash_r_by_time.items()):
        eq_r += flow
        peak_r = max(peak_r, eq_r)
        max_realized_dd_r = max(max_realized_dd_r, peak_r - eq_r)

    # MTM unrealized R at each UTC midnight cut (using exact Track A1 5m close-before-cut rule).
    bars_by_symbol = {tape.symbol: tape.bars.get("5m", ()) for tape in tapes}
    marks: dict[tuple[str, int], Decimal] = {}
    unrealized_r: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for trade in ordered:
        sym = trade.intent.entry.symbol
        sign = trade.intent.entry.sign
        remaining = trade.opened.quantity
        exit_index = 0
        for day in range(trade.opened.time_ms // DAY, trade.closed_ms // DAY):
            cut = (day + 1) * DAY
            while trade.exits[exit_index].time_ms < cut:
                remaining -= trade.exits[exit_index].quantity
                exit_index += 1
            key = (sym, day)
            if key not in marks:
                bars = bars_by_symbol.get(sym, ())
                idx = bisect_left(bars, cut, key=lambda bar: bar.available_ms) - 1
                if idx < 0 or bars[idx].close_ms != cut - _WIDTH:
                    raise ResearchError(f"Missing 5m mark for {sym} before UTC cut {cut}")
                marks[key] = bars[idx].close
            unrealized_r[day] += sign * remaining * (marks[key] - trade.opened.price) / trade.initial_risk

    balance_r = previous_r = peak_mtm_r = initial_equity_r
    eq_series = []
    returns_r = []
    days = list(range(start_ms // DAY, (end_ms - 1) // DAY + 1))
    for day in days:
        balance_r += daily_cash_r[day]
        marked_eq_r = balance_r + unrealized_r[day]
        peak_mtm_r = max(peak_mtm_r, marked_eq_r)
        dd_r = peak_mtm_r - marked_eq_r
        dd_pct = ratio(dd_r * 100, peak_mtm_r) or ZERO
        daily_ret = (marked_eq_r - previous_r) / previous_r if previous_r > 0 else None
        returns_r.append(daily_ret)
        eq_series.append(
            MappingProxyType(
                {
                    "day_start_ms": day * DAY,
                    "cutoff_ms_exclusive": min((day + 1) * DAY, end_ms),
                    "equity_r": marked_eq_r,
                    "unrealized_r": unrealized_r[day],
                    "drawdown_r": dd_r,
                    "drawdown_percent": dd_pct,
                    "return": daily_ret,
                }
            )
        )
        previous_r = marked_eq_r

    marked_dd_r = max((row["drawdown_r"] for row in eq_series), default=ZERO)
    marked_dd_pct = max((row["drawdown_percent"] for row in eq_series), default=ZERO)
    eq_sharpe = (
        MappingProxyType(sharpe_profile(returns_r, day_indices=days))
        if None not in returns_r
        else None
    )

    adverse_rs = tuple(
        (
            trade.gross_pnl
            - trade.fees
            - trade.slippage
            - reconcile_trade_funding(trade).adverse_funding_debit_usdt
        )
        / trade.initial_risk
        for trade in ordered
    )
    signed_rs = tuple(trade.net_r for trade in ordered)

    return PortfolioRiskSummary(
        arm=arm,
        trade_count=len(ordered),
        initial_equity_usdt=initial_equity_usdt,
        initial_equity_r=initial_equity_r,
        mark_to_market_usdt=MappingProxyType(mtm_usdt),
        realized_metrics_usdt=MappingProxyType(
            {k: v for k, v in realized_metrics.items() if k != "mark_to_market"}
        ),
        marked_max_drawdown_usdt=max_dd_usdt,
        marked_max_drawdown_percent_usdt=mtm_usdt["max_drawdown_percent"],
        marked_max_drawdown_r=marked_dd_r,
        marked_max_drawdown_percent_r=marked_dd_pct,
        realized_max_drawdown_r=max_realized_dd_r,
        cvar_05_adverse_r=compute_cvar_05(adverse_rs),
        cvar_05_signed_r=compute_cvar_05(signed_rs),
        equal_risk_daily_series=tuple(eq_series),
        equal_risk_daily_sharpe_profile=eq_sharpe,
    )


def _deduplicate_empirical_episodes(
    episodes: Iterable[EmpiricalMatchedEpisode],
) -> tuple[int, tuple[EmpiricalMatchedEpisode, ...]]:
    """Apply exact exit_study_v2 earliest-cut deduplication per (symbol, episode_id)."""
    raw_list = tuple(episodes)
    seen: dict[tuple[str, str, int], EmpiricalMatchedEpisode] = {}
    for item in raw_list:
        if not isinstance(item, EmpiricalMatchedEpisode):
            raise ResearchError("Expected EmpiricalMatchedEpisode instances")
        key = (item.episode.signal.symbol, item.episode.episode_id, item.episode.signal.decision_ms)
        if seen.setdefault(key, item) != item:
            raise ResearchError("Conflicting empirical inputs at the same episode entry cut")
    earliest: dict[tuple[str, str], EmpiricalMatchedEpisode] = {}
    for (symbol, episode_id, _), item in sorted(seen.items()):
        earliest.setdefault((symbol, episode_id), item)
    return len(raw_list), tuple(earliest.values())


def _build_market_tapes(
    deduped: Sequence[EmpiricalMatchedEpisode],
) -> tuple[MarketTape, ...]:
    """Assemble per-symbol MarketTapes from episode 5m bars for Track A1 MTM valuation."""
    bars_by_sym: dict[str, dict[int, Kline]] = defaultdict(dict)
    funding_by_sym: dict[str, dict[int, Funding]] = defaultdict(dict)
    for item in deduped:
        sym = item.episode.signal.symbol
        for bar in item.episode.bars:
            existing = bars_by_sym[sym].setdefault(bar.open_ms, bar)
            if existing != bar:
                raise ResearchError(f"Conflicting 5m bar for {sym} at {bar.open_ms}")
        for row in item.funding:
            existing = funding_by_sym[sym].setdefault(row.available_ms, row)
            if existing != row:
                raise ResearchError(f"Conflicting funding row for {sym} at {row.available_ms}")
    tapes = []
    for sym in sorted(bars_by_sym):
        ordered_bars = tuple(bar for _, bar in sorted(bars_by_sym[sym].items()))
        ordered_funding = tuple(row for _, row in sorted(funding_by_sym[sym].items()))
        tapes.append(MarketTape(sym, {"5m": ordered_bars}, ordered_funding, ()))
    return tuple(tapes)


@exact
def evaluate_empirical_exit_study(
    episodes: Iterable[EmpiricalMatchedEpisode],
    *,
    cohort: ExitCohort,
    require_verdict_receipts: bool = False,
    verdict_signer_public_key: bytes | None = None,
    strict_funding_cadence: bool = True,
    initial_equity_usdt: Decimal = DEFAULT_INITIAL_EQUITY_USDT,
    initial_equity_r: Decimal = DEFAULT_INITIAL_EQUITY_R,
    bootstrap_block_days: Sequence[int] = DEFAULT_BOOTSTRAP_BLOCK_DAYS,
    bootstrap_seeds: Sequence[int] = DEFAULT_BOOTSTRAP_SEEDS,
    bootstrap_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    profit_capture_horizon_hours: int = PRIMARY_PROFIT_CAPTURE_HORIZON_HOURS,
) -> EmpiricalStudyReport:
    """Run the empirical SCI-EXIT-02 adapter for one strictly isolated cohort.

    Wraps ``exit_study_v2.evaluate_exit_study`` verbatim (preserving A1 4-arm definitions)
    and adds Track A1 funding settlement, portfolio MTM equity/drawdown, 6-scenario
    cost/funding stress matrix, dual common-cohort & policy-level estimands with
    dependence-aware intervals, prospective profit capture, and LLWO/L2LWO concentration
    fragility diagnostics.
    """
    cohort = ExitCohort(cohort)
    initial_equity_usdt = decimal(initial_equity_usdt)
    initial_equity_r = decimal(initial_equity_r)
    if initial_equity_usdt <= 0 or initial_equity_r <= 0:
        raise ResearchError("Initial portfolio equity must be positive")

    raw_count, deduped = _deduplicate_empirical_episodes(episodes)
    if require_verdict_receipts:
        if verdict_signer_public_key is None:
            raise ResearchError(
                "require_verdict_receipts=True requires a trusted 32-byte Ed25519 verdict_signer_public_key"
            )
        for item in deduped:
            if item.b2_verdict_receipt is None:
                raise ResearchError(
                    "require_verdict_receipts=True requires a verified FrozenB2VerdictReceipt on every episode"
                )
            verify_frozen_b2_verdict_receipt(
                item.b2_verdict_receipt, trusted_public_key=verdict_signer_public_key
            )
    elif verdict_signer_public_key is not None:
        for item in deduped:
            if item.b2_verdict_receipt is not None:
                verify_frozen_b2_verdict_receipt(
                    item.b2_verdict_receipt, trusted_public_key=verdict_signer_public_key
                )

    synthetic_outcomes = evaluate_exit_study(
        tuple(item.episode for item in deduped), cohort=cohort
    )
    meta_by_key = {
        (item.episode.signal.symbol, item.episode.episode_id): item for item in deduped
    }

    empirical_episodes: list[EmpiricalEpisodeResult] = []
    trades_by_arm: dict[str, list[Trade]] = {arm: [] for arm in ARM_IDS}
    forward_obs_by_arm: dict[str, list] = {arm: [] for arm in ARM_IDS}

    # Cohort accounting counters.
    b2_exec_count = 0
    b2_non_exec_count = 0
    status_counts: dict[str, int] = defaultdict(int)
    arm_counts: dict[str, dict[str, int]] = {
        arm: {
            "complete_count": 0,
            "censored_count": 0,
            "censored_data_gap_count": 0,
            "censored_observation_end_count": 0,
            "censored_funding_gap_count": 0,
            "no_target_count": 0,
            "wrong_side_target_count": 0,
            "unavailable_target_count": 0,
        }
        for arm in ARM_IDS
    }

    for outcome in synthetic_outcomes:
        item = meta_by_key[(outcome.symbol, outcome.episode_id)]
        if outcome.b2_executable:
            b2_exec_count += 1
        else:
            b2_non_exec_count += 1
        status_counts[outcome.status] += 1

        if outcome.status != "EVALUATED":
            empirical_episodes.append(
                EmpiricalEpisodeResult(
                    cohort=cohort,
                    episode_id=outcome.episode_id,
                    symbol=outcome.symbol,
                    decision_ms=outcome.decision_ms,
                    fold_id=item.fold_id,
                    b2_executable=outcome.b2_executable,
                    status=outcome.status,
                    opened=None,
                    initial_stop=None,
                    initial_risk=None,
                    synthetic_outcome=outcome,
                    arms=MappingProxyType({}),
                )
            )
            continue

        prefix = _contiguous_execution_prefix(item.episode)
        arm_map: dict[str, EmpiricalArmResult] = {}
        for arm_out in outcome.arms:
            forward_obs_by_arm[arm_out.arm].extend(arm_out.forward)
            funding_rows, funding_gap = _settle_arm_funding(
                item.episode,
                outcome.opened,
                arm_out,
                prefix,
                item.funding,
                strict_cadence=strict_funding_cadence,
            )
            if funding_gap:
                arm_status = "CENSORED"
                censor_reason = "FUNDING_DATA_GAP"
                trade = None
                f_rec = _zero_funding_reconciliation()
                gross = fees = slip = signed_net = signed_r = signed_ret = None
                adv_net = adv_r = adv_ret = None
            elif arm_out.status == "COMPLETE":
                arm_status = "COMPLETE"
                censor_reason = None
                trade = _build_arm_trade(
                    item.episode, outcome.opened, outcome.initial_risk, arm_out, funding_rows
                )
                f_rec = reconcile_trade_funding(trade)
                gross = trade.gross_pnl
                fees = trade.fees
                slip = trade.slippage
                signed_net = trade.net_pnl
                signed_r = trade.net_r
                notional = outcome.opened.price * outcome.opened.quantity
                signed_ret = signed_net / notional
                adv_net = gross - fees - slip - f_rec.adverse_funding_debit_usdt
                adv_r = adv_net / outcome.initial_risk
                adv_ret = adv_net / notional
                trades_by_arm[arm_out.arm].append(trade)
            else:
                arm_status = arm_out.status
                censor_reason = arm_out.censor_reason
                trade = None
                f_rec = _zero_funding_reconciliation()
                gross = fees = slip = signed_net = signed_r = signed_ret = None
                adv_net = adv_r = adv_ret = None

            counts = arm_counts[arm_out.arm]
            if arm_status == "COMPLETE":
                counts["complete_count"] += 1
            elif arm_status == "CENSORED":
                counts["censored_count"] += 1
                if censor_reason == "DATA_GAP":
                    counts["censored_data_gap_count"] += 1
                elif censor_reason == "OBSERVATION_END":
                    counts["censored_observation_end_count"] += 1
                elif censor_reason == "FUNDING_DATA_GAP":
                    counts["censored_funding_gap_count"] += 1
            elif arm_status == "NO_TARGET":
                counts["no_target_count"] += 1
                counts["unavailable_target_count"] += 1
            elif arm_status == "WRONG_SIDE_TARGET":
                counts["wrong_side_target_count"] += 1
                counts["unavailable_target_count"] += 1

            arm_map[arm_out.arm] = EmpiricalArmResult(
                arm=arm_out.arm,
                status=arm_status,
                censor_reason=censor_reason,
                synthetic_arm=arm_out,
                funding=funding_rows,
                funding_reconciliation=f_rec,
                trade=trade,
                gross_pnl_usdt=gross,
                fees_usdt=fees,
                slippage_usdt=slip,
                signed_net_pnl_usdt=signed_net,
                signed_net_r=signed_r,
                signed_net_return=signed_ret,
                adverse_funding_net_pnl_usdt=adv_net,
                adverse_funding_net_r=adv_r,
                adverse_funding_net_return=adv_ret,
            )

        empirical_episodes.append(
            EmpiricalEpisodeResult(
                cohort=cohort,
                episode_id=outcome.episode_id,
                symbol=outcome.symbol,
                decision_ms=outcome.decision_ms,
                fold_id=item.fold_id,
                b2_executable=outcome.b2_executable,
                status=outcome.status,
                opened=outcome.opened,
                initial_stop=outcome.initial_stop,
                initial_risk=outcome.initial_risk,
                synthetic_outcome=outcome,
                arms=MappingProxyType(arm_map),
            )
        )

    evaluated_episodes = tuple(ep for ep in empirical_episodes if ep.status == "EVALUATED")
    evaluated_count = len(evaluated_episodes)

    # Estimand 1: Primary paired exit-effect contrasts (pairwise & four-arm common cohorts).
    four_arm_episodes = tuple(
        ep for ep in evaluated_episodes if all(ep.arms[arm].status == "COMPLETE" for arm in ARM_IDS)
    )
    pairwise_contrasts: dict[str, PairedContrastResult] = {}
    four_arm_contrasts: dict[str, PairedContrastResult] = {}
    pairwise_counts: dict[str, int] = {}

    for label, arm, ref in PAIRWISE_CONTRASTS:
        pw_rows = tuple(
            (
                f"{ep.symbol}:{ep.episode_id}",
                ep.fold_id,
                ep.decision_ms,
                ep.arms[arm].adverse_funding_net_r - ep.arms[ref].adverse_funding_net_r,
                ep.arms[arm].signed_net_r - ep.arms[ref].signed_net_r,
            )
            for ep in evaluated_episodes
            if ep.arms[arm].status == "COMPLETE" and ep.arms[ref].status == "COMPLETE"
        )
        pairwise_counts[label] = len(pw_rows)
        pairwise_contrasts[label] = _build_paired_contrast(
            label,
            arm,
            ref,
            "COMMON_PAIRWISE_VALID_MATCHED_ENTRY",
            pw_rows,
            bootstrap_block_days=bootstrap_block_days,
            bootstrap_seeds=bootstrap_seeds,
            bootstrap_resamples=bootstrap_resamples,
        )
        fa_rows = tuple(
            (
                f"{ep.symbol}:{ep.episode_id}",
                ep.fold_id,
                ep.decision_ms,
                ep.arms[arm].adverse_funding_net_r - ep.arms[ref].adverse_funding_net_r,
                ep.arms[arm].signed_net_r - ep.arms[ref].signed_net_r,
            )
            for ep in four_arm_episodes
        )
        four_arm_contrasts[label] = _build_paired_contrast(
            label,
            arm,
            ref,
            "COMMON_FOUR_ARM_INTERSECTION",
            fa_rows,
            bootstrap_block_days=bootstrap_block_days,
            bootstrap_seeds=bootstrap_seeds,
            bootstrap_resamples=bootstrap_resamples,
        )

    # Estimand 2: Complete policy-level comparison on original evaluated opportunity population.
    policy_comparisons: dict[str, MappingProxyType] = {}
    for policy_rule in UnavailableTargetPolicy:
        arm_policies: dict[str, PolicyLevelArmComparison] = {}
        # Pre-resolve per-episode policy values per arm under this ex-ante rule.
        resolved_by_arm: dict[str, dict[str, tuple[str, int, Decimal, Decimal]]] = {}
        for arm in ARM_IDS:
            native_cnt = 0
            no_target_cnt = 0
            wrong_side_cnt = 0
            censored_cnt = 0
            provenance: dict[str, str] = {}
            resolved: dict[str, tuple[str, int, Decimal, Decimal]] = {}
            for ep in evaluated_episodes:
                ep_key = f"{ep.symbol}:{ep.episode_id}"
                res: EmpiricalArmResult = ep.arms[arm]
                if res.status == "COMPLETE":
                    native_cnt += 1
                    provenance[ep_key] = "NATIVE"
                    resolved[ep_key] = (
                        ep.fold_id,
                        ep.decision_ms,
                        res.adverse_funding_net_r,
                        res.signed_net_r,
                    )
                elif res.status in UNAVAILABLE_TARGET_STATUSES:
                    if res.status == "NO_TARGET":
                        no_target_cnt += 1
                    else:
                        wrong_side_cnt += 1
                    if policy_rule is UnavailableTargetPolicy.NO_TRADE_ZERO_R:
                        provenance[ep_key] = "NO_TRADE_ZERO_R"
                        resolved[ep_key] = (ep.fold_id, ep.decision_ms, ZERO, ZERO)
                    else:
                        arm_a_res: EmpiricalArmResult = ep.arms["A"]
                        if arm_a_res.status == "COMPLETE":
                            provenance[ep_key] = "FALLBACK_TO_ARM_A"
                            resolved[ep_key] = (
                                ep.fold_id,
                                ep.decision_ms,
                                arm_a_res.adverse_funding_net_r,
                                arm_a_res.signed_net_r,
                            )
                        else:
                            # If Arm A itself was censored on the path, fallback cannot complete.
                            censored_cnt += 1
                            if res.status == "NO_TARGET":
                                no_target_cnt -= 1
                            else:
                                wrong_side_cnt -= 1
                            provenance[ep_key] = "FALLBACK_CENSORED"
                else:
                    censored_cnt += 1
                    provenance[ep_key] = "CENSORED_EXCLUDED"

            resolved_by_arm[arm] = resolved
            unavailable_handled = no_target_cnt + wrong_side_cnt
            resolved_count = native_cnt + unavailable_handled
            conserved = evaluated_count == (resolved_count + censored_cnt)
            adv_vals = tuple(v[2] for v in resolved.values())
            sig_vals = tuple(v[3] for v in resolved.values())
            conc = compute_concentration_diagnostic(
                f"POLICY:{policy_rule.value}:{arm}",
                tuple((k, v[2]) for k, v in resolved.items()),
            )
            arm_policies[arm] = PolicyLevelArmComparison(
                arm=arm,
                policy_rule=policy_rule,
                evaluated_opportunity_count=evaluated_count,
                native_complete_count=native_cnt,
                unavailable_handled_count=unavailable_handled,
                no_target_handled_count=no_target_cnt,
                wrong_side_target_handled_count=wrong_side_cnt,
                censored_excluded_count=censored_cnt,
                resolved_policy_count=resolved_count,
                accounting_conserved=conserved,
                mean_adverse_net_r=mean(adv_vals),
                sum_adverse_net_r=sum(adv_vals, ZERO),
                mean_signed_net_r=mean(sig_vals),
                sum_signed_net_r=sum(sig_vals, ZERO),
                paired_vs_arm_a=None,  # populated immediately below once Arm A is resolved
                concentration_adverse_r=conc,
                episode_provenance=MappingProxyType(provenance),
            )

        # Attach paired policy-level contrast vs Arm A across the full resolved population.
        ref_resolved = resolved_by_arm["A"]
        for arm in ("B", "C", "D"):
            arm_resolved = resolved_by_arm[arm]
            common_keys = tuple(k for k in ref_resolved if k in arm_resolved)
            p_rows = tuple(
                (
                    k,
                    arm_resolved[k][0],
                    arm_resolved[k][1],
                    arm_resolved[k][2] - ref_resolved[k][2],
                    arm_resolved[k][3] - ref_resolved[k][3],
                )
                for k in common_keys
            )
            paired = _build_paired_contrast(
                f"{arm}_vs_A",
                arm,
                "A",
                f"POLICY_LEVEL_{policy_rule.value}",
                p_rows,
                bootstrap_block_days=bootstrap_block_days,
                bootstrap_seeds=bootstrap_seeds,
                bootstrap_resamples=bootstrap_resamples,
            )
            arm_policies[arm] = replace(arm_policies[arm], paired_vs_arm_a=paired)

        policy_comparisons[policy_rule.value] = MappingProxyType(arm_policies)

    # Portfolio MTM equity curves, drawdowns & 6-scenario cost/funding stress matrix.
    tapes = _build_market_tapes(deduped)
    symbols = tuple(sorted({item.episode.signal.symbol for item in deduped})) if deduped else ()
    all_trades = [t for arm_trades in trades_by_arm.values() for t in arm_trades]
    if all_trades:
        span_start_ms = min(t.opened.time_ms for t in all_trades)
        span_end_ms = max(t.closed_ms for t in all_trades) + _WIDTH
    elif deduped:
        span_start_ms = min(item.episode.signal.decision_ms for item in deduped)
        span_end_ms = max(item.episode.window_end_ms for item in deduped)
    else:
        span_start_ms, span_end_ms = 0, DAY

    stress_specs = build_six_scenario_stress_matrix(_COSTS)
    stress_by_arm: dict[str, MappingProxyType] = {}
    stress_ep_r: dict[str, dict[str, dict[str, tuple[Decimal, Decimal]]]] = {}
    portfolio_risk_by_arm: dict[str, PortfolioRiskSummary] = {}
    profit_capture_by_arm: dict[str, ProfitCaptureDiagnostic] = {}
    concentration_by_arm: dict[str, ConcentrationDiagnostic] = {}
    forward_scorecards: dict[str, MappingProxyType] = {}

    for arm in ARM_IDS:
        arm_trades = tuple(trades_by_arm[arm])
        summaries, ep_r = _compute_arm_stress_matrix(
            arm_trades,
            stress_specs,
            start_ms=span_start_ms,
            end_ms=span_end_ms,
            symbols=symbols,
            initial_equity_usdt=initial_equity_usdt,
            arm=arm,
        )
        stress_by_arm[arm] = MappingProxyType(summaries)
        stress_ep_r[arm] = ep_r
        portfolio_risk_by_arm[arm] = _compute_portfolio_risk(
            arm,
            arm_trades,
            tapes,
            start_ms=span_start_ms,
            end_ms=span_end_ms,
            symbols=symbols,
            initial_equity_usdt=initial_equity_usdt,
            initial_equity_r=initial_equity_r,
        )
        profit_capture_by_arm[arm] = compute_profit_capture_diagnostic(
            arm,
            empirical_episodes,
            horizon_hours=profit_capture_horizon_hours,
        )
        concentration_by_arm[arm] = compute_concentration_diagnostic(
            f"ARM_{arm}",
            tuple(
                (
                    f"{ep.symbol}:{ep.episode_id}",
                    ep.arms[arm].adverse_funding_net_r,
                )
                for ep in evaluated_episodes
                if ep.arms[arm].status == "COMPLETE"
            ),
        )
        forward_scorecards[arm] = MappingProxyType(
            forward_horizon_scorecard(forward_obs_by_arm[arm])
        )

    # Paired 6-scenario stress contrasts vs Arm A on the common valid matched-entry cohort.
    stress_paired: dict[str, MappingProxyType] = {}
    for label, arm, ref in PAIRWISE_CONTRASTS:
        per_scenario: dict[str, MappingProxyType] = {}
        for spec in stress_specs:
            arm_map = stress_ep_r[arm][spec.label]
            ref_map = stress_ep_r[ref][spec.label]
            common = tuple(ep_id for ep_id in ref_map if ep_id in arm_map)
            adv_deltas = tuple(arm_map[k][0] - ref_map[k][0] for k in common)
            sig_deltas = tuple(arm_map[k][1] - ref_map[k][1] for k in common)
            per_scenario[spec.label] = MappingProxyType(
                {
                    "pair_count": len(common),
                    "mean_adverse_delta_r": mean(adv_deltas),
                    "sum_adverse_delta_r": sum(adv_deltas, ZERO),
                    "mean_signed_delta_r": mean(sig_deltas),
                    "sum_signed_delta_r": sum(sig_deltas, ZERO),
                }
            )
        stress_paired[label] = MappingProxyType(per_scenario)

    # Upstream first-rejection funnel & blocker co-occurrence when supplied.
    has_first_rej = any(item.first_rejection is not None for item in deduped)
    has_blockers = any(item.blockers for item in deduped)
    upstream_funnel = (
        MappingProxyType(attribute_funnel_attrition(item.first_rejection for item in deduped))
        if has_first_rej
        else None
    )
    upstream_blockers = (
        MappingProxyType(attribute_blocker_cooccurrence(item.blockers for item in deduped))
        if has_blockers
        else None
    )

    # Conservation verification across cohort & per-arm denominators.
    dedup_count = len(deduped)
    b2_inelig = status_counts["B2_INELIGIBLE"]
    planned_excl = status_counts["PLANNED_BOUNDARY_EXCLUSION"]
    pre_gap = status_counts["DATA_GAP"]
    pre_obs_end = status_counts["OBSERVATION_END"]
    entry_veto = status_counts["ENTRY_VETO"]
    cohort_conserved = dedup_count == (
        b2_inelig + planned_excl + pre_gap + pre_obs_end + entry_veto + evaluated_count
    )
    arms_conserved = all(
        evaluated_count
        == (
            c["complete_count"]
            + c["censored_count"]
            + c["no_target_count"]
            + c["wrong_side_target_count"]
        )
        for c in arm_counts.values()
    )
    per_arm_accounting = MappingProxyType(
        {
            arm: MappingProxyType(
                {
                    **counts,
                    "coverage_of_evaluated": ratio(D(counts["complete_count"]), evaluated_count),
                }
            )
            for arm, counts in arm_counts.items()
        }
    )

    accounting = MappingProxyType(
        {
            "cohort": cohort.value,
            "raw_input_count": raw_count,
            "deduplicated_episode_count": dedup_count,
            "b2_executable_count": b2_exec_count,
            "b2_non_executable_count": b2_non_exec_count,
            "b2_ineligible_count": b2_inelig,
            "planned_boundary_exclusion_count": planned_excl,
            "pre_entry_data_gap_count": pre_gap,
            "pre_entry_observation_end_count": pre_obs_end,
            "entry_veto_count": entry_veto,
            "evaluated_episode_count": evaluated_count,
            "common_four_arm_complete_count": len(four_arm_episodes),
            "pairwise_complete_counts": MappingProxyType(pairwise_counts),
            "per_arm": per_arm_accounting,
            "cohort_accounting_conserved": cohort_conserved,
            "per_arm_accounting_conserved": arms_conserved,
            "accounting_conserved": cohort_conserved and arms_conserved,
        }
    )

    return EmpiricalStudyReport(
        schema=EMPIRICAL_ADAPTER_SCHEMA,
        cohort=cohort,
        diagnostic_only=(cohort is ExitCohort.FORCED_ENTRY_DIAGNOSTIC),
        verdict_receipts_enforced=require_verdict_receipts,
        arm_specifications=ARM_SPECIFICATIONS,
        forward_attribution_horizon_spec=FORWARD_ATTRIBUTION_HORIZON_SPEC,
        ledger_v2_trial_mapping=LEDGER_V2_TRIAL_MAPPING,
        accounting=accounting,
        episodes=tuple(empirical_episodes),
        common_pairwise_contrasts=MappingProxyType(pairwise_contrasts),
        common_four_arm_contrasts=MappingProxyType(four_arm_contrasts),
        policy_level_comparisons=MappingProxyType(policy_comparisons),
        stress_matrix_by_arm=MappingProxyType(stress_by_arm),
        stress_matrix_paired_vs_arm_a=MappingProxyType(stress_paired),
        portfolio_risk_by_arm=MappingProxyType(portfolio_risk_by_arm),
        profit_capture_by_arm=MappingProxyType(profit_capture_by_arm),
        concentration_by_arm=MappingProxyType(concentration_by_arm),
        forward_scorecards_by_arm=MappingProxyType(forward_scorecards),
        upstream_funnel_attrition=upstream_funnel,
        upstream_blocker_cooccurrence=upstream_blockers,
    )


@exact
def _blinded_structure_status(spec: BlindedEpisodeSpec) -> str:
    """Evaluate causal 4H structure-target availability using ONLY pre-cut data & reference_price."""
    cut = spec.signal.decision_ms
    sign = spec.signal.sign
    width = FRAMES[_STRUCTURE_FRAME]
    # BlindedEpisodeSpec.__post_init__ already enforces bar.available_ms <= cut.
    tail = spec.structure_bars[-_STRUCTURE_LOOKBACK:]
    if (
        len(tail) != _STRUCTURE_LOOKBACK
        or tail[-1].close_ms != cut // width * width
        or any(left.close_ms != right.open_ms for left, right in pairwise(tail))
    ):
        return "NO_TARGET"

    levels = {price for price, _ in pivots(tail, highs=sign > 0, lag=_PIVOT_LAG)}
    if not levels:
        return "NO_TARGET"
    anchor = spec.reference_price
    eligible = sorted((price for price in levels if sign * (price - anchor) > 0), reverse=sign < 0)
    if not eligible:
        return "WRONG_SIDE_TARGET"

    buffer = max(spec.tick, D("0.25") * atr_series(tail, _STRUCTURE_PERIOD)[-1])
    prices = tuple(
        round_grid(price - sign * buffer, spec.tick, up=sign < 0)
        for price in eligible[: len(_FIXED.targets)]
    )
    if any(price <= 0 or sign * (price - anchor) <= 0 for price in prices):
        return "WRONG_SIDE_TARGET"
    if len(prices) != len(_FIXED.targets) or len(set(prices)) != len(prices):
        return "NO_TARGET"
    return "AVAILABLE"


@exact
def _blinded_fixed_valid(spec: BlindedEpisodeSpec) -> bool:
    sign = spec.signal.sign
    distance = sign * (spec.reference_price - spec.hard_stop)
    prices = tuple(
        round_grid(
            spec.reference_price + sign * stage.r_multiple * distance, spec.tick, up=sign < 0
        )
        for stage in _FIXED.targets
    )
    return not (
        any(price <= 0 for price in prices)
        or len(set(prices)) != len(prices)
        or sign * prices[0] <= sign * spec.reference_price
    )


@exact
def run_outcome_blind_feasibility(
    specs: Iterable[BlindedEpisodeSpec],
    *,
    cohort: ExitCohort,
    require_verdict_receipts: bool = False,
    verdict_signer_public_key: bytes | None = None,
    baseline_m_global: int = 20,
) -> BlindedFeasibilityReport:
    """Run strictly outcome-blind feasibility check for SCI-EXIT-02 (outcome_prices_read=0).

    Consumes ONLY ``BlindedEpisodeSpec`` records (which structurally exclude post-cut 5m
    execution bars and post-cut funding). Emits conserved eligibility, boundary, pre-entry
    structure-target availability, symbol/fold counts, and upstream blocker attribution
    with ZERO realized PnL, ZERO forward returns, and ZERO trial consumption.
    """
    cohort = ExitCohort(cohort)
    raw = tuple(specs)
    seen: dict[tuple[str, str, int], BlindedEpisodeSpec] = {}
    for spec in raw:
        if not isinstance(spec, BlindedEpisodeSpec):
            raise ResearchError(
                "Outcome-blind feasibility accepts BlindedEpisodeSpec only (zero outcome bars)"
            )
        key = (spec.signal.symbol, spec.episode_id, spec.signal.decision_ms)
        if seen.setdefault(key, spec) != spec:
            raise ResearchError("Conflicting blinded inputs at the same episode entry cut")
    earliest: dict[tuple[str, str], BlindedEpisodeSpec] = {}
    for (symbol, episode_id, _), spec in sorted(seen.items()):
        earliest.setdefault((symbol, episode_id), spec)
    deduped = tuple(earliest.values())
    if require_verdict_receipts:
        if verdict_signer_public_key is None:
            raise ResearchError(
                "require_verdict_receipts=True requires a trusted 32-byte Ed25519 verdict_signer_public_key"
            )
        for spec in deduped:
            if spec.b2_verdict_receipt is None:
                raise ResearchError(
                    "require_verdict_receipts=True requires FrozenB2VerdictReceipt"
                )
            verify_frozen_b2_verdict_receipt(
                spec.b2_verdict_receipt, trusted_public_key=verdict_signer_public_key
            )
    elif verdict_signer_public_key is not None:
        for spec in deduped:
            if spec.b2_verdict_receipt is not None:
                verify_frozen_b2_verdict_receipt(
                    spec.b2_verdict_receipt, trusted_public_key=verdict_signer_public_key
                )

    b2_exec = b2_non_exec = 0
    b2_inelig = planned_excl = insuff_data = fixed_invalid = eligible = 0
    arm_avail = {
        arm: {"available_count": 0, "no_target_count": 0, "wrong_side_target_count": 0}
        for arm in ARM_IDS
    }
    common_four_arm = 0
    by_symbol: dict[str, dict[str, int]] = defaultdict(
        lambda: {"deduplicated": 0, "eligible": 0, "four_arm_available": 0}
    )
    by_fold: dict[str, dict[str, int]] = defaultdict(
        lambda: {"deduplicated": 0, "eligible": 0, "four_arm_available": 0}
    )

    for spec in deduped:
        by_symbol[spec.signal.symbol]["deduplicated"] += 1
        by_fold[spec.fold_id]["deduplicated"] += 1
        if spec.b2_executable:
            b2_exec += 1
        else:
            b2_non_exec += 1

        if cohort is ExitCohort.FAITHFUL_B2 and not spec.b2_executable:
            b2_inelig += 1
            continue
        if spec.signal.decision_ms + _FIXED.max_hold_ms >= spec.window_end_ms:
            planned_excl += 1
            continue
        if spec.data_through_ms < spec.signal.decision_ms + _FIXED.max_hold_ms:
            insuff_data += 1
            continue
        if not _blinded_fixed_valid(spec):
            fixed_invalid += 1
            continue

        eligible += 1
        by_symbol[spec.signal.symbol]["eligible"] += 1
        by_fold[spec.fold_id]["eligible"] += 1

        sr_status = _blinded_structure_status(spec)
        arm_avail["A"]["available_count"] += 1
        arm_avail["C"]["available_count"] += 1
        for arm in ("B", "D"):
            if sr_status == "AVAILABLE":
                arm_avail[arm]["available_count"] += 1
            elif sr_status == "NO_TARGET":
                arm_avail[arm]["no_target_count"] += 1
            else:
                arm_avail[arm]["wrong_side_target_count"] += 1
        if sr_status == "AVAILABLE":
            common_four_arm += 1
            by_symbol[spec.signal.symbol]["four_arm_available"] += 1
            by_fold[spec.fold_id]["four_arm_available"] += 1

    conserved = len(deduped) == (b2_inelig + planned_excl + insuff_data + fixed_invalid + eligible)
    has_first_rej = any(spec.first_rejection is not None for spec in deduped)
    has_blockers = any(spec.blockers for spec in deduped)

    return BlindedFeasibilityReport(
        schema=BLINDED_FEASIBILITY_SCHEMA,
        cohort=cohort,
        outcome_prices_read=0,
        post_cut_bars_read=0,
        post_cut_funding_read=0,
        trial_increment=0,
        m_global_unchanged=baseline_m_global,
        raw_input_count=len(raw),
        deduplicated_episode_count=len(deduped),
        b2_executable_count=b2_exec,
        b2_non_executable_count=b2_non_exec,
        b2_ineligible_count=b2_inelig,
        planned_boundary_exclusion_count=planned_excl,
        insufficient_data_through_count=insuff_data,
        fixed_geometry_invalid_count=fixed_invalid,
        blinded_eligible_count=eligible,
        accounting_conserved=conserved,
        arm_pre_entry_availability=MappingProxyType(
            {
                arm: MappingProxyType(
                    {
                        **counts,
                        "availability_rate": ratio(D(counts["available_count"]), eligible),
                    }
                )
                for arm, counts in arm_avail.items()
            }
        ),
        common_four_arm_blinded_available_count=common_four_arm,
        structure_availability_rate=ratio(D(common_four_arm), eligible),
        by_symbol=MappingProxyType(
            {sym: MappingProxyType(vals) for sym, vals in sorted(by_symbol.items())}
        ),
        by_fold=MappingProxyType(
            {fold: MappingProxyType(vals) for fold, vals in sorted(by_fold.items())}
        ),
        upstream_funnel_attrition=(
            MappingProxyType(attribute_funnel_attrition(spec.first_rejection for spec in deduped))
            if has_first_rej
            else None
        ),
        upstream_blocker_cooccurrence=(
            MappingProxyType(attribute_blocker_cooccurrence(spec.blockers for spec in deduped))
            if has_blockers
            else None
        ),
    )
