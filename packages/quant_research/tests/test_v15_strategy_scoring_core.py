"""Deterministic offline tests for Wave 1 Track C (OpportunityScoreV2 & Candidate Pool V2).

Covers R1 + R2 consolidated remediation (C-BLOCK-01, C-BLOCK-02, C-BLOCK-03):
- Pure-stdlib / zero-I/O / zero-float / zero-Track-B-direct-import AST purity
  for opportunity_scoring_v2.py and strategy_candidates_v2.py.
- Structural RegimeSnapshotV3Protocol consumption & full Track B R3 (8cc3ffae)
  M-03 cross-field coherence, symbol/cycle provenance, and certified admission.
- Real Track B R3 (8cc3ffae) producer integration tests across A-D regimes and
  E/F/INSUFFICIENT_WARMUP/UNKNOWN abstention (C-BLOCK-01).
- Explicit non-aliasing research candidate admission namespace alignment
  without granting production eligibility or allowing Frozen B2 injection.
- Negative counterexample tests for cross-symbol mismatch, cross-cycle/stale
  and lookahead mismatch, forged router eligible_strategy_ids, and Frozen B2
  (B2_TREND_SETUP_V1) injection (C-BLOCK-02).
- Three-state missing-funding admission (ECONOMICALLY_VERIFIED_ADMITTED,
  INCOMPLETE_DATA_RESEARCH_ONLY, REJECTED) reproducing Sol WEB's exact paired
  known-funding vs missing-funding counterexample (C-BLOCK-03).
- Exact UTC 8-hour funding settlement counting (no // 8h truncation).
- Disjoint u_rr vs u_carry (zero double-penalization of adverse funding).
- Reproducible u_geom, volatility-adjusted cross-sectional u_rs, gamma_crowd,
  A_common common-intersection peer ranking, and default-omitted flow_var.
- Versioned candidate descriptors (Donchian 96h, RH1 48h, PURE_RANGE 12h/24h,
  Price-only Squeeze 48h distinct from Squeeze-OI and V2 <0.70 vs V3 <0.65)
  plus opt-in deterministic portfolio conflict specs.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, dataclass, replace
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

import pytest
from quant_research.strategy_lab.opportunity_scoring_v2 import (
    ADMISSION_STATUS_ECONOMICALLY_VERIFIED,
    ADMISSION_STATUS_INCOMPLETE_RESEARCH_ONLY,
    ADMISSION_STATUS_REJECTED,
    CARRY_DISJOINT_SEMANTIC,
    CERTIFIED_ROUTER_V3_SHADOW_ADMISSION_MATRIX,
    COMPRESSION_SEMANTICS_V3,
    CROWDING_PENALTY_SEMANTIC,
    FLOW_VAR_MIN_FINALIZED_5M_BARS,
    FROZEN_B2_EXEMPT_STRATEGY_ID,
    FUNDING_SETTLEMENT_INTERVAL_MS,
    MEMBERSHIP_SCORES_SEMANTIC,
    PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL,
    REASON_ADMITTED,
    REASON_CANDIDATE_EXPIRED,
    REASON_FLOW_VAR_OMITTED_BY_DEFAULT,
    REASON_FLOW_VAR_OMITTED_LT_336_5M_BARS,
    REASON_FUNDING_MISSING_RR_UNVERIFIED,
    REASON_INVALID_GEOMETRY_LEVELS,
    REASON_NET_RR_BELOW_MINIMUM,
    REASON_PROVISIONAL_TOP5_DEPTH_TELEMETRY_ONLY,
    REASON_REGIME_CYCLE_LOOKAHEAD,
    REASON_REGIME_CYCLE_MISMATCH,
    REASON_REGIME_CYCLE_STALE,
    REASON_REGIME_DIRECTION_MISMATCH,
    REASON_REGIME_SHOCK_ACTIVE,
    REASON_REGIME_STATE_NOT_ADMITTING,
    REASON_REGIME_WARMUP_NOT_OK,
    REASON_SOURCE_STALE,
    REASON_SPREAD_EXCEEDS_LIMIT,
    REASON_STRATEGY_NOT_ELIGIBLE_FOR_REGIME,
    REGIME_V3_EXPECTED_SCHEMA,
    REGIME_V3_PRIMARY_STATES,
    REGIME_V3_STATE_CODES,
    RESEARCH_CANDIDATE_ADMISSION_MATRIX_V2,
    RESEARCH_CANDIDATE_ADMISSION_SEMANTIC,
    ROUTER_SHADOW_ADMISSION_SEMANTIC,
    RS_METRIC_NAME,
    SCORING_AUTHORITY_ROLE,
    ActiveExposureV2,
    OpportunityCandidateV2,
    OpportunityScoringPolicyV2,
    RegimeSnapshotV3Protocol,
    RegimeSnapshotV3View,
    compute_gamma_crowd,
    compute_rr_and_carry,
    compute_rr_floor_upper_bound,
    compute_u_geom,
    conservative_funding_settlement_ceiling,
    count_utc_8h_funding_settlements,
    list_utc_8h_funding_settlements,
    score_opportunities_v2,
    validate_regime_snapshot_v3,
)
from quant_research.strategy_lab.regime_router import (
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TREND_PULLBACK_SHADOW_V1,
)
from quant_research.strategy_lab.regime_router_v2 import SWING_MEDIUM_TREND_V1, SWING_SHORT_TREND_V1
from quant_research.strategy_lab.strategy_candidates_v2 import (
    CANDIDATE_IDS_V2,
    CANDIDATE_POOL_V2,
    COMPATIBILITY_SEMANTIC_TAG,
    CONFLICT_OPPOSING_DIRECTION,
    CONFLICT_OPPOSING_EXISTING_POSITION,
    CONFLICT_SAME_SYMBOL_MULTI_CANDIDATE,
    DISPOSITION_SELECTED,
    DISPOSITION_SUPPRESSED_OPPOSING_EXISTING_POSITION,
    DISPOSITION_SUPPRESSED_SAME_SYMBOL_EXCLUSIVITY,
    DISPOSITION_UNCHANGED_OPT_IN_DISABLED,
    PRICE_ONLY_SQUEEZE_48H_DESCRIPTOR,
    PRICE_ONLY_SQUEEZE_48H_V1,
    PURE_RANGE_SWEEP_12H_24H_DESCRIPTOR,
    PURE_RANGE_SWEEP_12H_24H_V1,
    RH1_SWING_SHORT_48H_DESCRIPTOR,
    RH1_SWING_SHORT_48H_V1,
    SIMPLE_DONCHIAN_ATR_BASELINE_DESCRIPTOR,
    SIMPLE_DONCHIAN_ATR_BASELINE_V1,
    V2_VOLATILITY_LOW_THRESHOLD,
    V3_COMPRESSION_THRESHOLD,
    ConflictCandidateInputV2,
    FundingReserveSpecV2,
    PortfolioConflictPolicyV2,
    StrategyCandidateDescriptorV2,
    candidate_pool_manifest_v2,
    classify_compression_v2_v3_distinction,
    compatible_candidates_for_regime_v3,
    get_candidate_descriptor_v2,
    list_candidate_descriptors_v2,
    resolve_portfolio_conflicts_v2,
)

from quant_core.market_context.contracts import exact
from quant_core.strategy_contracts import (
    FRAME_WIDTH_MS,
    HOUR_MS,
    MINUTE_MS,
    HorizonLane,
    StrategyContractError,
    StrategyEvaluationInput,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
QUANT_CORE_DIR = REPO_ROOT / "packages/quant_research/src/quant_research/strategy_lab"
TRACK_B_R3_ROUTER_PATH = QUANT_CORE_DIR / "regime_router_v3.py"
STDLIB_TOP_LEVEL = frozenset(sys.stdlib_module_names) | frozenset({"__future__"})
FORBIDDEN_IO_CLOCK_STDLIB = frozenset(
    {
        "os",
        "sys",
        "pathlib",
        "sqlite3",
        "time",
        "datetime",
        "socket",
        "http",
        "urllib",
        "subprocess",
        "shutil",
        "tempfile",
        "io",
        "random",
        "ssl",
    }
)

# 2026-12-05T00:00:00Z exact UTC epoch ms (divisible by 1D and 8h = 28_800_000 ms).
UTC_DAY_00Z_MS = 1_796_428_800_000
DEFAULT_TICK_MS = UTC_DAY_00Z_MS + 60_000
SHA_PLACEHOLDER = "a" * 64


class _ExternalStateEnum(StrEnum):
    ALIGNED_TREND = "ALIGNED_TREND"
    TREND_PULLBACK_CONTINUATION = "TREND_PULLBACK_CONTINUATION"
    PURE_RANGE = "PURE_RANGE"
    VOLATILITY_COMPRESSION_SQUEEZE = "VOLATILITY_COMPRESSION_SQUEEZE"
    TRANSITION_OR_DRIFTING_RANGE = "TRANSITION_OR_DRIFTING_RANGE"
    SHOCK_DISLOCATION = "SHOCK_DISLOCATION"
    INSUFFICIENT_WARMUP = "INSUFFICIENT_WARMUP"
    UNKNOWN = "UNKNOWN"


class _ExternalDirectionEnum(StrEnum):
    UP = "UP"
    DOWN = "DOWN"
    NEUTRAL = "NEUTRAL"
    UNKNOWN = "UNKNOWN"


class _ExternalStructureEnum(StrEnum):
    TREND = "TREND"
    RANGE = "RANGE"
    TRANSITION = "TRANSITION"
    UNKNOWN = "UNKNOWN"


class _ExternalVolStateEnum(StrEnum):
    LOW_COMP = "LOW_COMP"
    RELEASE = "RELEASE"
    NORMAL = "NORMAL"
    HIGH = "HIGH"
    UNKNOWN = "UNKNOWN"


class _ExternalLiquidityModeEnum(StrEnum):
    LIVE_L2_STRICT = "LIVE_L2_STRICT"
    STAGE2A_HISTORICAL_NO_L2 = "STAGE2A_HISTORICAL_NO_L2"


@dataclass(frozen=True, slots=True)
class _DuckTypedRegimeSnapshotV3:
    """Coherent duck-typed Track B R3 RegimeSnapshotV3 fixture (exact 8cc3ffae schema)."""

    schema_version: str
    cycle_ms: int
    symbol: str
    state: _ExternalStateEnum
    state_code: str
    direction: _ExternalDirectionEnum
    direction_1d: _ExternalDirectionEnum
    direction_4h: _ExternalDirectionEnum
    structure_1d: _ExternalStructureEnum
    structure_4h: _ExternalStructureEnum
    vol_state_4h: _ExternalVolStateEnum
    compression_active: bool
    comp_release_bar: bool
    shock_active: bool
    shock_1d_active: bool
    shock_4h_active: bool
    liquidity_mode: _ExternalLiquidityModeEnum
    liquidity_status: str
    liquidity_heuristic_ok: bool | None
    liquidity_heuristic_label: str
    observed_cost_scientific_qualification: bool
    reason_codes: tuple[str, ...]
    warmup_ok: bool
    er_1d: Decimal | None
    er_4h: Decimal | None
    vol_ratio_4h: Decimal | None
    membership_scores: Mapping[str, Decimal]
    selected_membership_score: Decimal
    eligible_strategy_ids: tuple[str, ...]
    membership_scores_semantic: str = MEMBERSHIP_SCORES_SEMANTIC
    compression_semantics: str = COMPRESSION_SEMANTICS_V3


def _zero_membership() -> Mapping[str, Decimal]:
    return MappingProxyType({state: Decimal("0") for state in REGIME_V3_PRIMARY_STATES})


def _make_regime_fixture(
    state: str = "ALIGNED_TREND",
    *,
    symbol: str = "BTCUSDT",
    cycle_ms: int = DEFAULT_TICK_MS,
    direction: str = "UP",
    selected_score: Decimal = Decimal("0.80"),
    eligible_strategy_ids: tuple[str, ...] | None = None,
    liquidity_heuristic_ok: bool | None = True,
    vol_ratio_4h: Decimal | None = Decimal("1.05"),
) -> _DuckTypedRegimeSnapshotV3:
    state_enum = _ExternalStateEnum(state)
    state_code = REGIME_V3_STATE_CODES[state]
    certified_eligible = CERTIFIED_ROUTER_V3_SHADOW_ADMISSION_MATRIX[state]
    actual_eligible = certified_eligible if eligible_strategy_ids is None else eligible_strategy_ids

    if state in ("INSUFFICIENT_WARMUP", "UNKNOWN"):
        return _DuckTypedRegimeSnapshotV3(
            schema_version=REGIME_V3_EXPECTED_SCHEMA,
            cycle_ms=cycle_ms,
            symbol=symbol,
            state=state_enum,
            state_code=state_code,
            direction=_ExternalDirectionEnum.UNKNOWN,
            direction_1d=_ExternalDirectionEnum.UNKNOWN,
            direction_4h=_ExternalDirectionEnum.UNKNOWN,
            structure_1d=_ExternalStructureEnum.UNKNOWN,
            structure_4h=_ExternalStructureEnum.UNKNOWN,
            vol_state_4h=_ExternalVolStateEnum.UNKNOWN,
            compression_active=False,
            comp_release_bar=False,
            shock_active=False,
            shock_1d_active=False,
            shock_4h_active=False,
            liquidity_mode=_ExternalLiquidityModeEnum.LIVE_L2_STRICT,
            liquidity_status="NORMAL",
            liquidity_heuristic_ok=liquidity_heuristic_ok,
            liquidity_heuristic_label=PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL,
            observed_cost_scientific_qualification=False,
            reason_codes=("INSUFFICIENT_1D_WARMUP_LT_64",) if state == "INSUFFICIENT_WARMUP" else ("UNKNOWN",),
            warmup_ok=False,
            er_1d=None,
            er_4h=None,
            vol_ratio_4h=None,
            membership_scores=_zero_membership(),
            selected_membership_score=Decimal("0"),
            eligible_strategy_ids=actual_eligible,
        )

    if state == "SHOCK_DISLOCATION":
        return _DuckTypedRegimeSnapshotV3(
            schema_version=REGIME_V3_EXPECTED_SCHEMA,
            cycle_ms=cycle_ms,
            symbol=symbol,
            state=state_enum,
            state_code=state_code,
            direction=_ExternalDirectionEnum.UNKNOWN,
            direction_1d=_ExternalDirectionEnum.UNKNOWN,
            direction_4h=_ExternalDirectionEnum.UNKNOWN,
            structure_1d=_ExternalStructureEnum.TRANSITION,
            structure_4h=_ExternalStructureEnum.TRANSITION,
            vol_state_4h=_ExternalVolStateEnum.HIGH,
            compression_active=False,
            comp_release_bar=False,
            shock_active=True,
            shock_1d_active=False,
            shock_4h_active=True,
            liquidity_mode=_ExternalLiquidityModeEnum.LIVE_L2_STRICT,
            liquidity_status="NORMAL",
            liquidity_heuristic_ok=liquidity_heuristic_ok,
            liquidity_heuristic_label=PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL,
            observed_cost_scientific_qualification=False,
            reason_codes=("SHOCK_4H_ACTIVE",),
            warmup_ok=True,
            er_1d=Decimal("0.40"),
            er_4h=Decimal("0.35"),
            vol_ratio_4h=Decimal("2.40"),
            membership_scores=_zero_membership(),
            selected_membership_score=Decimal("0"),
            eligible_strategy_ids=actual_eligible,
        )

    if state == "TRANSITION_OR_DRIFTING_RANGE":
        scores = {s: Decimal("0") for s in REGIME_V3_PRIMARY_STATES}
        scores["PURE_RANGE"] = Decimal("0.20")
        return _DuckTypedRegimeSnapshotV3(
            schema_version=REGIME_V3_EXPECTED_SCHEMA,
            cycle_ms=cycle_ms,
            symbol=symbol,
            state=state_enum,
            state_code=state_code,
            direction=_ExternalDirectionEnum.UNKNOWN,
            direction_1d=_ExternalDirectionEnum.UP,
            direction_4h=_ExternalDirectionEnum.UP,
            structure_1d=_ExternalStructureEnum.RANGE,
            structure_4h=_ExternalStructureEnum.RANGE,
            vol_state_4h=_ExternalVolStateEnum.NORMAL,
            compression_active=False,
            comp_release_bar=False,
            shock_active=False,
            shock_1d_active=False,
            shock_4h_active=False,
            liquidity_mode=_ExternalLiquidityModeEnum.LIVE_L2_STRICT,
            liquidity_status="NORMAL",
            liquidity_heuristic_ok=liquidity_heuristic_ok,
            liquidity_heuristic_label=PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL,
            observed_cost_scientific_qualification=False,
            reason_codes=("DRIFTING_RANGE",),
            warmup_ok=True,
            er_1d=Decimal("0.30"),
            er_4h=Decimal("0.42"),
            vol_ratio_4h=vol_ratio_4h or Decimal("1.00"),
            membership_scores=MappingProxyType(scores),
            selected_membership_score=Decimal("0"),
            eligible_strategy_ids=actual_eligible,
        )

    scores = {s: Decimal("0") for s in REGIME_V3_PRIMARY_STATES}
    scores[state] = selected_score
    dir_enum = _ExternalDirectionEnum(direction)

    if state == "ALIGNED_TREND":
        d1_dir, h4_dir = dir_enum, dir_enum
        s1d, s4h = _ExternalStructureEnum.TREND, _ExternalStructureEnum.TREND
        vol_st = _ExternalVolStateEnum.NORMAL
        comp_active, comp_rel = False, False
        actual_vol = vol_ratio_4h or Decimal("1.05")
    elif state == "TREND_PULLBACK_CONTINUATION":
        d1_dir, h4_dir = dir_enum, _ExternalDirectionEnum.NEUTRAL
        s1d, s4h = _ExternalStructureEnum.TREND, _ExternalStructureEnum.RANGE
        vol_st = _ExternalVolStateEnum.NORMAL
        comp_active, comp_rel = False, False
        actual_vol = vol_ratio_4h or Decimal("1.05")
    elif state == "PURE_RANGE":
        dir_enum = _ExternalDirectionEnum.NEUTRAL
        d1_dir, h4_dir = _ExternalDirectionEnum.NEUTRAL, _ExternalDirectionEnum.NEUTRAL
        s1d, s4h = _ExternalStructureEnum.RANGE, _ExternalStructureEnum.RANGE
        vol_st = _ExternalVolStateEnum.NORMAL
        comp_active, comp_rel = False, False
        actual_vol = vol_ratio_4h or Decimal("1.05")
    else:  # VOLATILITY_COMPRESSION_SQUEEZE
        d1_dir = dir_enum
        h4_dir = _ExternalDirectionEnum.NEUTRAL
        s1d, s4h = _ExternalStructureEnum.RANGE, _ExternalStructureEnum.RANGE
        vol_st = _ExternalVolStateEnum.LOW_COMP
        comp_active, comp_rel = True, False
        actual_vol = Decimal("0.58")

    return _DuckTypedRegimeSnapshotV3(
        schema_version=REGIME_V3_EXPECTED_SCHEMA,
        cycle_ms=cycle_ms,
        symbol=symbol,
        state=state_enum,
        state_code=state_code,
        direction=dir_enum,
        direction_1d=d1_dir,
        direction_4h=h4_dir,
        structure_1d=s1d,
        structure_4h=s4h,
        vol_state_4h=vol_st,
        compression_active=comp_active,
        comp_release_bar=comp_rel,
        shock_active=False,
        shock_1d_active=False,
        shock_4h_active=False,
        liquidity_mode=_ExternalLiquidityModeEnum.LIVE_L2_STRICT,
        liquidity_status="NORMAL",
        liquidity_heuristic_ok=liquidity_heuristic_ok,
        liquidity_heuristic_label=PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL,
        observed_cost_scientific_qualification=False,
        reason_codes=(f"STATE_{state_code}",),
        warmup_ok=True,
        er_1d=Decimal("0.72"),
        er_4h=Decimal("0.68"),
        vol_ratio_4h=actual_vol,
        membership_scores=MappingProxyType(scores),
        selected_membership_score=selected_score,
        eligible_strategy_ids=actual_eligible,
    )


def _make_candidate(
    *,
    candidate_id: str = "cand-btc-1",
    symbol: str = "BTCUSDT",
    strategy_id: str = SIMPLE_DONCHIAN_ATR_BASELINE_V1,
    direction: str = "LONG",
    horizon_lane: HorizonLane = HorizonLane.SWING_MEDIUM,
    regime_snapshot: RegimeSnapshotV3Protocol | None = None,
    source_published_ms: int = DEFAULT_TICK_MS,
    entry_price: Decimal = Decimal("100"),
    stop_price: Decimal = Decimal("98"),
    target_price: Decimal = Decimal("106"),
    planned_hold_ms: int = 48 * HOUR_MS,
    planned_entry_ms: int | None = DEFAULT_TICK_MS,
    expiry_ms: int | None = UTC_DAY_00Z_MS + 4 * HOUR_MS,
    spread_bps: Decimal | None = Decimal("4"),
    atr_4h: Decimal | None = Decimal("1.5"),
    return_168h: Decimal | None = Decimal("0.12"),
    realized_vol_168h: Decimal | None = Decimal("0.06"),
    vol_adjusted_rs: Decimal | None = None,
    funding_rate_8h: Decimal | None = Decimal("0.0001"),
    flow_var_z: Decimal | None = None,
    finalized_5m_bar_count: int = 64,
    cluster: str | None = None,
) -> OpportunityCandidateV2:
    snap = regime_snapshot if regime_snapshot is not None else _make_regime_fixture(
        "ALIGNED_TREND",
        symbol=symbol,
        cycle_ms=source_published_ms,
        direction="UP" if direction == "LONG" else "DOWN",
    )
    return OpportunityCandidateV2(
        candidate_id=candidate_id,
        symbol=symbol,
        strategy_id=strategy_id,
        direction=direction,  # type: ignore[arg-type]
        horizon_lane=horizon_lane,
        regime_snapshot=snap,
        source_published_ms=source_published_ms,
        entry_price=entry_price,
        stop_price=stop_price,
        target_price=target_price,
        planned_hold_ms=planned_hold_ms,
        planned_entry_ms=planned_entry_ms,
        expiry_ms=expiry_ms,
        spread_bps=spread_bps,
        atr_4h=atr_4h,
        return_168h=return_168h,
        realized_vol_168h=realized_vol_168h,
        vol_adjusted_rs=vol_adjusted_rs,
        funding_rate_8h=funding_rate_8h,
        flow_var_z=flow_var_z,
        finalized_5m_bar_count=finalized_5m_bar_count,
        cluster=cluster,
    )


# ---------------------------------------------------------------------------
# Track B R3 (8cc3ffae) Read-Only Producer Loader & Synthetic Bar Helpers
# ---------------------------------------------------------------------------


def _load_track_b_r3_router_module():
    if not TRACK_B_R3_ROUTER_PATH.is_file():
        pytest.skip("Track B R3 reference worktree not mounted")
    mod_name = "quant_research.strategy_lab._test_readonly_regime_router_v3_ref"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, TRACK_B_R3_ROUTER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "quant_research.strategy_lab"
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


@dataclass(frozen=True)
class _SynthBar:
    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    finalized: bool = True


def _make_bar(
    frame: str,
    close_ms: int,
    *,
    opened: Decimal | str,
    high: Decimal | str,
    low: Decimal | str,
    close: Decimal | str,
    symbol: str = "BTCUSDT",
) -> _SynthBar:
    width = FRAME_WIDTH_MS[frame]
    return _SynthBar(
        symbol=symbol,
        frame=frame,
        open_ms=close_ms - width,
        close_ms=close_ms,
        available_ms=close_ms,
        open=Decimal(opened),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=Decimal("50"),
        finalized=True,
    )


def _book(cycle_ms: int, *, bid: str = "99.99", ask: str = "100.01", qty: str = "20") -> dict:
    times = {"source_event_ms": cycle_ms - 2, "received_venue_upper_ms": cycle_ms - 1}
    return {
        "quote": {**times, "values": {"bidPrice": bid, "askPrice": ask, "bidQty": qty, "askQty": qty}},
        "depth": {
            **times,
            "values": {"bids": ((bid, qty),), "asks": ((ask, qty),), "event_ms": cycle_ms - 1},
        },
    }


def _series_trend(
    frame: str,
    *,
    count: int = 64,
    direction: int = 1,
    step: Decimal = Decimal("0.50"),
    half_range: Decimal = Decimal("1.00"),
    tail_half_range: Decimal | None = None,
    tail_start: int = 44,
    end_ms: int = UTC_DAY_00Z_MS,
    symbol: str = "BTCUSDT",
) -> tuple[_SynthBar, ...]:
    width = FRAME_WIDTH_MS[frame]
    aligned_end = end_ms // width * width
    rows: list[_SynthBar] = []
    for i in range(count):
        close = Decimal("100") + Decimal(direction) * Decimal(i) * step
        opened = close - Decimal(direction) * (step / Decimal("2"))
        hr = tail_half_range if (tail_half_range is not None and i >= tail_start) else half_range
        rows.append(
            _make_bar(
                frame,
                aligned_end - (count - 1 - i) * width,
                opened=opened,
                high=max(opened, close) + hr,
                low=min(opened, close) - hr,
                close=close,
                symbol=symbol,
            )
        )
    return tuple(rows)


def _series_pure_range(
    frame: str,
    *,
    count: int = 64,
    half_range: Decimal = Decimal("1.00"),
    tail_half_range: Decimal | None = None,
    tail_start: int = 44,
    end_ms: int = UTC_DAY_00Z_MS,
    symbol: str = "BTCUSDT",
) -> tuple[_SynthBar, ...]:
    width = FRAME_WIDTH_MS[frame]
    aligned_end = end_ms // width * width
    rows: list[_SynthBar] = []
    for i in range(count):
        offset = Decimal("0.05") if i % 2 == 0 else Decimal("-0.05")
        close = Decimal("100") + offset
        opened = Decimal("100") - offset
        hr = tail_half_range if (tail_half_range is not None and i >= tail_start) else half_range
        rows.append(
            _make_bar(
                frame,
                aligned_end - (count - 1 - i) * width,
                opened=opened,
                high=max(opened, close) + hr,
                low=min(opened, close) - hr,
                close=close,
                symbol=symbol,
            )
        )
    return tuple(rows)


def _series_drifting_range(
    frame: str,
    *,
    count: int = 64,
    direction: int = 1,
    end_ms: int = UTC_DAY_00Z_MS,
    symbol: str = "BTCUSDT",
) -> tuple[_SynthBar, ...]:
    width = FRAME_WIDTH_MS[frame]
    aligned_end = end_ms // width * width
    closes: list[Decimal] = [Decimal("100")]
    for i in range(1, count):
        delta = Decimal("2.0") if i % 2 == 1 else Decimal("-1.0")
        closes.append(closes[-1] + Decimal(direction) * delta)
    rows: list[_SynthBar] = []
    for i, close in enumerate(closes):
        opened = closes[i - 1] if i > 0 else close
        rows.append(
            _make_bar(
                frame,
                aligned_end - (count - 1 - i) * width,
                opened=opened,
                high=max(opened, close) + Decimal("0.30"),
                low=min(opened, close) - Decimal("0.30"),
                close=close,
                symbol=symbol,
            )
        )
    return tuple(rows)


def _eval_input(
    bars_1d: tuple[_SynthBar, ...],
    bars_4h: tuple[_SynthBar, ...],
    *,
    cycle_ms: int = UTC_DAY_00Z_MS,
    bar_cutoff_ms: int | None = None,
    symbol: str = "BTCUSDT",
    context: dict | None = None,
) -> StrategyEvaluationInput:
    return StrategyEvaluationInput(
        generation_id=SHA_PLACEHOLDER,
        cycle_ms=cycle_ms,
        bar_cutoff_ms=cycle_ms if bar_cutoff_ms is None else bar_cutoff_ms,
        symbol=symbol,
        evidence_lane="SYNTHETIC_QA_ONLY",
        source_origin="FIXTURE",
        source_publication_sha256=SHA_PLACEHOLDER,
        bars={"1d": bars_1d, "4h": bars_4h},
        funding=(),
        oi=(),
        context=_book(cycle_ms) if context is None else context,
    )


# ---------------------------------------------------------------------------
# 1. AST Purity, Zero-Float, Zero-I/O, Zero Direct Track B Import
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filename",
    ("opportunity_scoring_v2.py", "strategy_candidates_v2.py"),
)
def test_ast_pure_stdlib_zero_io_zero_float_and_no_track_b_import(filename: str) -> None:
    path = QUANT_CORE_DIR / filename
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))

    imported_top: set[str] = set()
    for node in ast.walk(tree):
        assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), (
            f"Binary float literal {node.value!r} forbidden in {filename}:{node.lineno}"
        )
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_top.add(alias.name.split(".")[0])
                assert "regime_router_v3" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert "regime_router_v3" not in mod, f"Direct unmerged Track B import forbidden: {mod}"
            for alias in node.names:
                assert alias.name != "regime_router_v3"
            if node.level == 0 and mod:
                imported_top.add(mod.split(".")[0])

    disallowed = imported_top - (STDLIB_TOP_LEVEL | {"quant_core"})
    assert not disallowed, f"{filename} imports non-stdlib/external modules: {sorted(disallowed)}"
    io_hits = imported_top & FORBIDDEN_IO_CLOCK_STDLIB
    assert not io_hits, f"{filename} imports forbidden I/O/clock/random modules: {sorted(io_hits)}"
    assert "quant_research" not in imported_top
    assert "quant_agent_bridge" not in imported_top
    assert "quant_transport" not in imported_top


def test_runtime_rejects_binary_floats_and_booleans_as_numbers() -> None:
    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_OR_BOOL_FORBIDDEN"):
        OpportunityScoringPolicyV2(fee_bps=5.0)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_OR_BOOL_FORBIDDEN"):
        _make_candidate(entry_price=100.5)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_OR_BOOL_FORBIDDEN"):
        FundingReserveSpecV2(planned_hold_hours=48, adverse_funding_floor_rate=0.0001)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="INVALID_INTEGER"):
        count_utc_8h_funding_settlements(True, HOUR_MS)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. C-BLOCK-01: Real Track B R3 (8cc3ffae) Producer Integration Tests
# ---------------------------------------------------------------------------


def test_c_block_01_track_b_r3_producer_matrix_parity_and_regime_a_through_f_integration() -> None:
    router_mod = _load_track_b_r3_router_module()
    router = router_mod.RegimeRouterV3()

    # Exact 1-to-1 parity between Track B R3 SHADOW_ADMISSION_MATRIX_V3 and Track C certified matrix.
    track_b_matrix = {state.value: ids for state, ids in router_mod.SHADOW_ADMISSION_MATRIX_V3.items()}
    assert track_b_matrix == dict(CERTIFIED_ROUTER_V3_SHADOW_ADMISSION_MATRIX)

    # Produce REAL Track B R3 RegimeSnapshotV3 instances across A, B, C, D, E, F, INSUFFICIENT_WARMUP, UNKNOWN.
    snap_a = router.route(_eval_input(_series_trend("1d"), _series_trend("4h")))
    snap_b = router.route(_eval_input(_series_trend("1d"), _series_pure_range("4h")))
    snap_c = router.route(_eval_input(_series_pure_range("1d"), _series_pure_range("4h")))
    snap_d = router.route(
        _eval_input(
            _series_pure_range("1d"),
            _series_pure_range("4h", half_range=Decimal("1.00"), tail_half_range=Decimal("0.20"), tail_start=50),
        )
    )
    snap_e = router.route(_eval_input(_series_drifting_range("1d"), _series_drifting_range("4h")))
    shock_bars = list(_series_pure_range("4h"))
    shock_bars[-1] = _make_bar("4h", UTC_DAY_00Z_MS, opened="100", high="112", low="98", close="110")
    snap_f = router.route(_eval_input(_series_pure_range("1d"), tuple(shock_bars)))
    snap_warmup = router.route(_eval_input(_series_trend("1d", count=45), _series_trend("4h", count=64)))
    snap_unknown = router.route(
        _eval_input(_series_trend("1d"), _series_trend("4h"), bar_cutoff_ms=UTC_DAY_00Z_MS - 20 * MINUTE_MS)
    )

    assert snap_a.state.value == "ALIGNED_TREND"
    assert snap_b.state.value == "TREND_PULLBACK_CONTINUATION"
    assert snap_c.state.value == "PURE_RANGE"
    assert snap_d.state.value == "VOLATILITY_COMPRESSION_SQUEEZE"
    assert snap_e.state.value == "TRANSITION_OR_DRIFTING_RANGE"
    assert snap_f.state.value == "SHOCK_DISLOCATION"
    assert snap_warmup.state.value == "INSUFFICIENT_WARMUP"
    assert snap_unknown.state.value == "UNKNOWN"

    # Every real Track B R3 snapshot conforms to RegimeSnapshotV3Protocol and validates cleanly.
    for snap in (snap_a, snap_b, snap_c, snap_d, snap_e, snap_f, snap_warmup, snap_unknown):
        assert isinstance(snap, RegimeSnapshotV3Protocol)
        view = validate_regime_snapshot_v3(snap)
        assert view.symbol == "BTCUSDT"
        assert view.cycle_ms == UTC_DAY_00Z_MS
        assert view.eligible_strategy_ids == snap.eligible_strategy_ids

    # State A: expected v1.5 research candidates AND certified router shadow IDs admitted; range/squeeze rejected.
    cands_a = [
        _make_candidate(
            candidate_id="a-donchian",
            strategy_id=SIMPLE_DONCHIAN_ATR_BASELINE_V1,
            regime_snapshot=snap_a,
            source_published_ms=UTC_DAY_00Z_MS,
            planned_entry_ms=UTC_DAY_00Z_MS,
        ),
        _make_candidate(
            candidate_id="a-rh1",
            strategy_id=RH1_SWING_SHORT_48H_V1,
            horizon_lane=HorizonLane.SWING_SHORT,
            regime_snapshot=snap_a,
            source_published_ms=UTC_DAY_00Z_MS,
            planned_entry_ms=UTC_DAY_00Z_MS,
        ),
        _make_candidate(
            candidate_id="a-shadow-tp",
            strategy_id=TREND_PULLBACK_SHADOW_V1,
            horizon_lane=HorizonLane.INTRADAY,
            regime_snapshot=snap_a,
            source_published_ms=UTC_DAY_00Z_MS,
            planned_entry_ms=UTC_DAY_00Z_MS,
        ),
        _make_candidate(
            candidate_id="a-wrong-sweep",
            strategy_id=PURE_RANGE_SWEEP_12H_24H_V1,
            horizon_lane=HorizonLane.INTRADAY,
            regime_snapshot=snap_a,
            source_published_ms=UTC_DAY_00Z_MS,
            planned_entry_ms=UTC_DAY_00Z_MS,
        ),
    ]
    res_a = {r.candidate_id: r for r in score_opportunities_v2(cands_a, tick_ms=UTC_DAY_00Z_MS).results}
    assert res_a["a-donchian"].admitted is True
    assert res_a["a-donchian"].admission_namespace == "RESEARCH_CANDIDATE_V2"
    assert res_a["a-donchian"].admission_semantic == RESEARCH_CANDIDATE_ADMISSION_SEMANTIC
    assert res_a["a-donchian"].grants_production_eligibility is False
    assert res_a["a-rh1"].admitted is True
    assert res_a["a-rh1"].admission_namespace == "RESEARCH_CANDIDATE_V2"
    assert res_a["a-shadow-tp"].admitted is True
    assert res_a["a-shadow-tp"].admission_namespace == "ROUTER_V3_SHADOW"
    assert res_a["a-shadow-tp"].admission_semantic == ROUTER_SHADOW_ADMISSION_SEMANTIC
    assert res_a["a-wrong-sweep"].admitted is False
    assert REASON_STRATEGY_NOT_ELIGIBLE_FOR_REGIME in res_a["a-wrong-sweep"].hard_gate_reasons

    # State B: RH1 and Donchian admitted; sweep and squeeze rejected.
    res_b_rh1 = score_opportunities_v2(
        [
            _make_candidate(
                candidate_id="b-rh1",
                strategy_id=RH1_SWING_SHORT_48H_V1,
                horizon_lane=HorizonLane.SWING_SHORT,
                regime_snapshot=snap_b,
                source_published_ms=UTC_DAY_00Z_MS,
                planned_entry_ms=UTC_DAY_00Z_MS,
            )
        ],
        tick_ms=UTC_DAY_00Z_MS,
    ).results[0]
    assert res_b_rh1.admitted is True
    assert res_b_rh1.admission_namespace == "RESEARCH_CANDIDATE_V2"

    # State C (PURE_RANGE): PURE_RANGE_SWEEP_12H_24H_V1 admitted with explicit non-aliasing from SWEEP_RECLAIM_SHADOW_V1.
    res_c_sweep = score_opportunities_v2(
        [
            _make_candidate(
                candidate_id="c-sweep",
                strategy_id=PURE_RANGE_SWEEP_12H_24H_V1,
                horizon_lane=HorizonLane.INTRADAY,
                planned_hold_ms=12 * HOUR_MS,
                regime_snapshot=snap_c,
                source_published_ms=UTC_DAY_00Z_MS,
                planned_entry_ms=UTC_DAY_00Z_MS,
            )
        ],
        tick_ms=UTC_DAY_00Z_MS,
    ).results[0]
    assert res_c_sweep.admitted is True
    assert res_c_sweep.admission_namespace == "RESEARCH_CANDIDATE_V2"
    assert res_c_sweep.certified_router_eligible_ids == (SWEEP_RECLAIM_SHADOW_V1,)
    assert res_c_sweep.distinct_from_router_shadow_ids == (SWEEP_RECLAIM_SHADOW_V1,)
    assert res_c_sweep.grants_production_eligibility is False

    # State D (VOLATILITY_COMPRESSION_SQUEEZE): PRICE_ONLY_SQUEEZE_48H_V1 admitted, explicitly distinct from SQUEEZE_OI_SHADOW_V1.
    res_d_squeeze = score_opportunities_v2(
        [
            _make_candidate(
                candidate_id="d-price-squeeze",
                strategy_id=PRICE_ONLY_SQUEEZE_48H_V1,
                horizon_lane=HorizonLane.SWING_SHORT,
                regime_snapshot=snap_d,
                source_published_ms=UTC_DAY_00Z_MS,
                planned_entry_ms=UTC_DAY_00Z_MS,
            )
        ],
        tick_ms=UTC_DAY_00Z_MS,
    ).results[0]
    assert res_d_squeeze.admitted is True
    assert res_d_squeeze.admission_namespace == "RESEARCH_CANDIDATE_V2"
    assert res_d_squeeze.certified_router_eligible_ids == (SQUEEZE_OI_SHADOW_V1,)
    assert res_d_squeeze.distinct_from_router_shadow_ids == (SQUEEZE_OI_SHADOW_V1,)
    assert res_d_squeeze.grants_production_eligibility is False

    # States E, F, INSUFFICIENT_WARMUP, UNKNOWN: 100% abstention across ALL 4 research candidates and router shadows.
    all_strategies = (
        *CANDIDATE_IDS_V2,
        TREND_PULLBACK_SHADOW_V1,
        SWING_SHORT_TREND_V1,
        SWING_MEDIUM_TREND_V1,
        SWEEP_RECLAIM_SHADOW_V1,
        SQUEEZE_OI_SHADOW_V1,
    )
    for label, bad_snap in (
        ("E", snap_e),
        ("F", snap_f),
        ("WARMUP", snap_warmup),
        ("UNKNOWN", snap_unknown),
    ):
        batch = score_opportunities_v2(
            [
                _make_candidate(
                    candidate_id=f"{label}-{sid}",
                    strategy_id=sid,
                    regime_snapshot=bad_snap,
                    source_published_ms=UTC_DAY_00Z_MS,
                    planned_entry_ms=UTC_DAY_00Z_MS,
                )
                for sid in all_strategies
            ],
            tick_ms=UTC_DAY_00Z_MS,
        )
        assert all(r.admitted is False and r.admission_status == ADMISSION_STATUS_REJECTED for r in batch.results)
        assert all(r.rank is None and r.diagnostic_rank is None for r in batch.results)


# ---------------------------------------------------------------------------
# 3. C-BLOCK-02: Symbol/Cycle Provenance, Certified Matrix, & Forbidden B2
# ---------------------------------------------------------------------------


def test_c_block_02_negative_counterexamples_symbol_cycle_b2_and_forged_matrix() -> None:
    # 1. Cross-symbol mismatch: BTCUSDT snapshot paired with ETHUSDT candidate -> fail-closed error.
    btc_snap = _make_regime_fixture("ALIGNED_TREND", symbol="BTCUSDT", cycle_ms=DEFAULT_TICK_MS)
    with pytest.raises(StrategyContractError, match="REGIME_SNAPSHOT_SYMBOL_MISMATCH"):
        _make_candidate(symbol="ETHUSDT", regime_snapshot=btc_snap)

    # 2. Missing symbol or zero cycle_ms on snapshot paired with candidate -> fail-closed error.
    empty_sym_snap = replace(btc_snap, symbol="")
    with pytest.raises(StrategyContractError, match="REGIME_SNAPSHOT_SYMBOL_MISMATCH"):
        _make_candidate(symbol="BTCUSDT", regime_snapshot=empty_sym_snap)
    zero_cycle_snap = replace(btc_snap, cycle_ms=0)
    with pytest.raises(StrategyContractError, match="MISSING_REGIME_SNAPSHOT_CYCLE_MS"):
        _make_candidate(symbol="BTCUSDT", regime_snapshot=zero_cycle_snap)

    # 3. Cross-cycle mismatch & stale regime snapshot vs tick_ms.
    stale_snap = _make_regime_fixture(
        "ALIGNED_TREND",
        symbol="BTCUSDT",
        cycle_ms=DEFAULT_TICK_MS - 400_000,
    )
    cand_stale_regime = _make_candidate(
        candidate_id="stale-regime-cycle",
        symbol="BTCUSDT",
        regime_snapshot=stale_snap,
        source_published_ms=DEFAULT_TICK_MS,
    )
    res_stale = score_opportunities_v2([cand_stale_regime], tick_ms=DEFAULT_TICK_MS).results[0]
    assert res_stale.admitted is False
    assert res_stale.admission_status == ADMISSION_STATUS_REJECTED
    assert REASON_REGIME_CYCLE_MISMATCH in res_stale.hard_gate_reasons
    assert REASON_REGIME_CYCLE_STALE in res_stale.hard_gate_reasons

    # 4. Future / lookahead regime snapshot (regime.cycle_ms > tick_ms).
    future_snap = _make_regime_fixture(
        "ALIGNED_TREND",
        symbol="BTCUSDT",
        cycle_ms=DEFAULT_TICK_MS + 60_000,
    )
    cand_future_regime = _make_candidate(
        candidate_id="future-regime-cycle",
        symbol="BTCUSDT",
        regime_snapshot=future_snap,
        source_published_ms=DEFAULT_TICK_MS,
    )
    res_future = score_opportunities_v2([cand_future_regime], tick_ms=DEFAULT_TICK_MS).results[0]
    assert res_future.admitted is False
    assert REASON_REGIME_CYCLE_LOOKAHEAD in res_future.hard_gate_reasons

    # 5. Forbidden Frozen B2 (B2_TREND_SETUP_V1) injection rejected everywhere.
    with pytest.raises(StrategyContractError, match="FORBIDDEN_FROZEN_B2_INJECTION"):
        _make_candidate(strategy_id=FROZEN_B2_EXEMPT_STRATEGY_ID, regime_snapshot=btc_snap)

    forged_b2_snap = replace(btc_snap, eligible_strategy_ids=(FROZEN_B2_EXEMPT_STRATEGY_ID,))
    with pytest.raises(StrategyContractError, match="FORBIDDEN_FROZEN_B2_IN_ROUTER_SNAPSHOT"):
        validate_regime_snapshot_v3(forged_b2_snap)

    with pytest.raises(StrategyContractError, match="FORBIDDEN_FROZEN_B2_INJECTION"):
        ConflictCandidateInputV2(
            candidate_id="b2-conflict-inject",
            symbol="BTCUSDT",
            strategy_id=FROZEN_B2_EXEMPT_STRATEGY_ID,
            direction="LONG",
            horizon_lane=HorizonLane.INTRADAY,
            composite_score=Decimal("0.90"),
        )
    with pytest.raises(StrategyContractError, match="INVALID_PRIORITY_TIE_BREAK_ORDER"):
        PortfolioConflictPolicyV2(
            enabled=True,
            priority_tie_break_order=(FROZEN_B2_EXEMPT_STRATEGY_ID,),
        )

    # 6. Forged eligible_strategy_ids deviating from certified Track B R3 matrix fails closed.
    forged_ids_snap = replace(btc_snap, eligible_strategy_ids=(SIMPLE_DONCHIAN_ATR_BASELINE_V1,))
    with pytest.raises(StrategyContractError, match="INCONSISTENT_CERTIFIED_ROUTER_ELIGIBLE_STRATEGIES"):
        validate_regime_snapshot_v3(forged_ids_snap)


def test_regime_snapshot_v3_structural_protocol_accepts_coherent_duck_typed_fixtures() -> None:
    for state, direction in (
        ("ALIGNED_TREND", "UP"),
        ("TREND_PULLBACK_CONTINUATION", "DOWN"),
        ("PURE_RANGE", "NEUTRAL"),
        ("VOLATILITY_COMPRESSION_SQUEEZE", "NEUTRAL"),
        ("TRANSITION_OR_DRIFTING_RANGE", "UNKNOWN"),
        ("SHOCK_DISLOCATION", "UNKNOWN"),
        ("INSUFFICIENT_WARMUP", "UNKNOWN"),
        ("UNKNOWN", "UNKNOWN"),
    ):
        fixture = _make_regime_fixture(state, direction=direction)
        assert isinstance(fixture, RegimeSnapshotV3Protocol)
        view = validate_regime_snapshot_v3(fixture)
        assert isinstance(view, RegimeSnapshotV3View)
        assert view.state == state
        assert view.state_code == REGIME_V3_STATE_CODES[state]
        assert view.symbol == "BTCUSDT"
        assert view.cycle_ms == DEFAULT_TICK_MS
        encoded = json.dumps(view.to_canonical_dict(), sort_keys=True)
        assert state in encoded


def test_regime_snapshot_v3_fail_closed_rejects_contradictory_m03_states() -> None:
    valid_a = _make_regime_fixture("ALIGNED_TREND", direction="UP")

    with pytest.raises(StrategyContractError, match="WARMUP_FALSE_WITH_PRIMARY_STATE"):
        validate_regime_snapshot_v3(replace(valid_a, warmup_ok=False))

    bad_insufficient = replace(
        _make_regime_fixture("INSUFFICIENT_WARMUP"),
        eligible_strategy_ids=(TREND_PULLBACK_SHADOW_V1,),
    )
    with pytest.raises(StrategyContractError, match="INCONSISTENT_CERTIFIED_ROUTER_ELIGIBLE_STRATEGIES"):
        validate_regime_snapshot_v3(bad_insufficient)

    with pytest.raises(StrategyContractError, match="INCONSISTENT_SELECTED_MEMBERSHIP_SCORE"):
        validate_regime_snapshot_v3(replace(valid_a, selected_membership_score=Decimal("0.10")))

    with pytest.raises(StrategyContractError, match="INVALID_MEMBERSHIP_SCORES_SEMANTIC"):
        validate_regime_snapshot_v3(replace(valid_a, membership_scores_semantic="CALIBRATED_POSTERIOR"))

    with pytest.raises(StrategyContractError, match="INCONSISTENT_SHOCK_FLAGS"):
        validate_regime_snapshot_v3(replace(valid_a, shock_active=True))

    with pytest.raises(StrategyContractError, match="SHOCK_ACTIVE_WITH_NON_SHOCK_STATE"):
        validate_regime_snapshot_v3(replace(valid_a, shock_active=True, shock_4h_active=True))

    bad_scores = dict(valid_a.membership_scores)
    bad_scores["SHOCK_DISLOCATION"] = Decimal("0.25")
    with pytest.raises(StrategyContractError, match="NONZERO_STATE_F_MEMBERSHIP_SCORE"):
        validate_regime_snapshot_v3(replace(valid_a, membership_scores=MappingProxyType(bad_scores)))

    with pytest.raises(StrategyContractError, match="INVALID_REGIME_V3_STATE_CODE"):
        validate_regime_snapshot_v3(replace(valid_a, state_code="B"))


# ---------------------------------------------------------------------------
# 4. C-BLOCK-03: Paired Known-Funding vs Missing-Funding Regression Tests
# ---------------------------------------------------------------------------


def test_c_block_03_sol_web_counterexample_missing_funding_cannot_bypass_min_net_rr() -> None:
    """Reproduce Sol WEB exact counterexample:
    LONG entry 100, stop 98, target 102.5, 48h hold, 6 settlements,
    adverse_funding_floor_rate=0.0001, min_net_rr=1.0.
    """
    policy = OpportunityScoringPolicyV2(
        fee_bps=Decimal("5"),
        slippage_bps=Decimal("5"),
        adverse_funding_floor_rate=Decimal("0.0001"),
        min_net_rr=Decimal("1.0"),
    )
    # Paired known-funding (0) vs missing-funding (None) candidates.
    known_zero_funding = _make_candidate(
        candidate_id="sol-counterexample-known-0",
        symbol="BTCUSDT",
        direction="LONG",
        entry_price=Decimal("100"),
        stop_price=Decimal("98"),
        target_price=Decimal("102.5"),
        planned_hold_ms=48 * HOUR_MS,
        planned_entry_ms=UTC_DAY_00Z_MS,
        source_published_ms=DEFAULT_TICK_MS,
        funding_rate_8h=Decimal("0"),
    )
    missing_funding = _make_candidate(
        candidate_id="sol-counterexample-missing",
        symbol="ETHUSDT",
        direction="LONG",
        entry_price=Decimal("100"),
        stop_price=Decimal("98"),
        target_price=Decimal("102.5"),
        planned_hold_ms=48 * HOUR_MS,
        planned_entry_ms=UTC_DAY_00Z_MS,
        source_published_ms=DEFAULT_TICK_MS,
        funding_rate_8h=None,
    )
    batch = score_opportunities_v2([known_zero_funding, missing_funding], tick_ms=DEFAULT_TICK_MS, policy=policy)
    by_id = {r.candidate_id: r for r in batch.results}

    res_known = by_id["sol-counterexample-known-0"]
    res_missing = by_id["sol-counterexample-missing"]

    assert res_known.funding_settlement_count == 6
    assert res_missing.funding_settlement_count == 6
    assert res_known.rr_net_fee_slip_only is not None and res_known.rr_net_fee_slip_only > Decimal("1.0")
    assert res_known.rr_net_conservative is not None and res_known.rr_net_conservative < Decimal("1.0")
    assert res_known.admission_status == ADMISSION_STATUS_REJECTED
    assert res_known.admitted is False
    assert res_known.economically_verified is False
    assert REASON_NET_RR_BELOW_MINIMUM in res_known.hard_gate_reasons

    # Missing funding MUST also be REJECTED (cannot pass via fee/slip-only 1.045 ratio!).
    assert res_missing.rr_net_fee_slip_only == res_known.rr_net_fee_slip_only
    assert res_missing.rr_net_floor_upper_bound == res_known.rr_net_conservative
    assert res_missing.rr_net_floor_upper_bound is not None and res_missing.rr_net_floor_upper_bound < Decimal("1.0")
    assert res_missing.rr_net_conservative is None
    assert res_missing.sub_scores["u_rr"] is None
    assert res_missing.sub_scores["u_carry"] is None
    assert "funding_rate_8h" in res_missing.missing_features
    assert res_missing.admission_status == ADMISSION_STATUS_REJECTED
    assert res_missing.admitted is False
    assert res_missing.economically_verified is False
    assert res_missing.diagnostic_only is False
    assert res_missing.rank is None
    assert res_missing.diagnostic_rank is None
    assert REASON_NET_RR_BELOW_MINIMUM in res_missing.hard_gate_reasons
    assert REASON_FUNDING_MISSING_RR_UNVERIFIED in res_missing.hard_gate_reasons

    # Verify standalone floor-bound helper matches exact conservative floor R:R.
    assert compute_rr_floor_upper_bound(
        entry_price=Decimal("100"),
        stop_price=Decimal("98"),
        target_price=Decimal("102.5"),
        direction="LONG",
        settlement_count=6,
        policy=policy,
    ) == res_known.rr_net_conservative


def test_c_block_03_three_state_admission_separates_verified_from_incomplete_research_only() -> None:
    policy = OpportunityScoringPolicyV2(
        adverse_funding_floor_rate=Decimal("0.0001"),
        min_net_rr=Decimal("1.0"),
    )
    # Peer A: known funding, high target -> ECONOMICALLY_VERIFIED_ADMITTED.
    peer_verified = _make_candidate(
        candidate_id="peer-verified",
        symbol="BTCUSDT",
        target_price=Decimal("106"),
        funding_rate_8h=Decimal("0.0002"),
        return_168h=Decimal("0.15"),
        realized_vol_168h=Decimal("0.05"),
    )
    # Peer B: missing funding, high target (floor upper bound ~2.60 >= 1.0) -> INCOMPLETE_DATA_RESEARCH_ONLY.
    peer_incomplete = _make_candidate(
        candidate_id="peer-incomplete",
        symbol="ETHUSDT",
        target_price=Decimal("106"),
        funding_rate_8h=None,
        return_168h=Decimal("0.15"),
        realized_vol_168h=Decimal("0.05"),
    )
    batch = score_opportunities_v2([peer_verified, peer_incomplete], tick_ms=DEFAULT_TICK_MS, policy=policy)
    by_id = {r.candidate_id: r for r in batch.results}

    res_v = by_id["peer-verified"]
    res_i = by_id["peer-incomplete"]

    # Verified peer keeps full economic a_common and rank=1 (NOT degraded by incomplete peer).
    assert res_v.admission_status == ADMISSION_STATUS_ECONOMICALLY_VERIFIED
    assert res_v.admitted is True
    assert res_v.economically_verified is True
    assert res_v.diagnostic_only is False
    assert res_v.rank == 1
    assert "u_rr" in batch.a_common and "u_carry" in batch.a_common

    # Incomplete-funding peer is strictly diagnostic research-only (NEVER admitted or economically ranked).
    assert res_i.admission_status == ADMISSION_STATUS_INCOMPLETE_RESEARCH_ONLY
    assert res_i.admitted is False
    assert res_i.economically_verified is False
    assert res_i.diagnostic_only is True
    assert res_i.rank is None
    assert res_i.composite_score is None
    assert res_i.base_score is None
    assert res_i.sub_scores["u_rr"] is None
    assert res_i.sub_scores["u_carry"] is None
    assert "funding_rate_8h" in res_i.missing_features
    assert res_i.hard_gate_reasons == (REASON_FUNDING_MISSING_RR_UNVERIFIED,)
    assert res_i.rank_status == "INCOMPLETE_DATA_RESEARCH_ONLY_DIAGNOSTIC_RANKING"

    # Diagnostic cohort ranks both peers fairly on diagnostic_a_common (excluding u_rr, u_carry, zero imputation).
    assert "u_rr" not in batch.diagnostic_a_common
    assert "u_carry" not in batch.diagnostic_a_common
    assert set(batch.diagnostic_a_common) == {"u_regime", "u_geom", "u_rs"}
    assert sum(batch.diagnostic_effective_weights.values(), Decimal("0")) == Decimal("1")
    assert res_v.diagnostic_rank == 1
    assert res_i.diagnostic_rank == 2
    assert res_v.diagnostic_base_score == res_i.diagnostic_base_score

    # Strict mode rejects missing funding outright (no diagnostic ranking).
    strict_policy = OpportunityScoringPolicyV2(
        adverse_funding_floor_rate=Decimal("0.0001"),
        min_net_rr=Decimal("1.0"),
        reject_missing_funding_strict=True,
    )
    strict_res = score_opportunities_v2([peer_incomplete], tick_ms=DEFAULT_TICK_MS, policy=strict_policy).results[0]
    assert strict_res.admission_status == ADMISSION_STATUS_REJECTED
    assert strict_res.diagnostic_rank is None
    assert strict_res.diagnostic_composite_score is None

    # ConflictCandidateInputV2 refuses admitted=True on INCOMPLETE_DATA_RESEARCH_ONLY.
    with pytest.raises(StrategyContractError, match="UNVERIFIED_CANDIDATE_CANNOT_BE_ADMITTED"):
        ConflictCandidateInputV2(
            candidate_id="bad-unverified-conflict",
            symbol="ETHUSDT",
            strategy_id=SIMPLE_DONCHIAN_ATR_BASELINE_V1,
            direction="LONG",
            horizon_lane=HorizonLane.SWING_MEDIUM,
            composite_score=Decimal("0.80"),
            admitted=True,
            admission_status=ADMISSION_STATUS_INCOMPLETE_RESEARCH_ONLY,
        )


# ---------------------------------------------------------------------------
# 5. Exact Fixed UTC 8-Hour Funding Settlement Counting (No // 8h Truncation)
# ---------------------------------------------------------------------------


def test_exact_utc_8h_funding_settlement_counting_vs_naive_truncation() -> None:
    start_0755 = UTC_DAY_00Z_MS + 7 * HOUR_MS + 55 * MINUTE_MS
    end_0805 = start_0755 + 10 * MINUTE_MS
    assert count_utc_8h_funding_settlements(start_0755, end_0805) == 1
    assert list_utc_8h_funding_settlements(start_0755, end_0805) == (UTC_DAY_00Z_MS + 8 * HOUR_MS,)

    end_1655 = start_0755 + 9 * HOUR_MS
    assert count_utc_8h_funding_settlements(start_0755, end_1655) == 2
    assert list_utc_8h_funding_settlements(start_0755, end_1655) == (
        UTC_DAY_00Z_MS + 8 * HOUR_MS,
        UTC_DAY_00Z_MS + 16 * HOUR_MS,
    )

    start_0700 = UTC_DAY_00Z_MS + 7 * HOUR_MS
    assert count_utc_8h_funding_settlements(start_0700, start_0700 + 12 * HOUR_MS) == 2

    start_0005 = UTC_DAY_00Z_MS + 5 * MINUTE_MS
    assert count_utc_8h_funding_settlements(start_0005, start_0755) == 0
    assert list_utc_8h_funding_settlements(start_0005, start_0755) == ()

    assert count_utc_8h_funding_settlements(UTC_DAY_00Z_MS, UTC_DAY_00Z_MS + 8 * HOUR_MS) == 1
    assert (
        count_utc_8h_funding_settlements(
            UTC_DAY_00Z_MS,
            UTC_DAY_00Z_MS + 8 * HOUR_MS,
            include_start_boundary=True,
        )
        == 2
    )

    assert count_utc_8h_funding_settlements(UTC_DAY_00Z_MS, UTC_DAY_00Z_MS + 48 * HOUR_MS) == 6
    assert count_utc_8h_funding_settlements(UTC_DAY_00Z_MS, UTC_DAY_00Z_MS + 96 * HOUR_MS) == 12
    assert conservative_funding_settlement_ceiling(10 * MINUTE_MS) == 1
    assert conservative_funding_settlement_ceiling(FUNDING_SETTLEMENT_INTERVAL_MS) == 1
    assert conservative_funding_settlement_ceiling(FUNDING_SETTLEMENT_INTERVAL_MS + 1) == 2
    assert conservative_funding_settlement_ceiling(12 * HOUR_MS) == 2
    assert conservative_funding_settlement_ceiling(24 * HOUR_MS) == 3
    assert conservative_funding_settlement_ceiling(48 * HOUR_MS) == 6
    assert conservative_funding_settlement_ceiling(96 * HOUR_MS) == 12


def test_scoring_reflects_exact_utc_8h_boundary_crossing_not_duration_truncation() -> None:
    t_one_boundary = UTC_DAY_00Z_MS + 5 * MINUTE_MS
    t_two_boundaries = UTC_DAY_00Z_MS + 7 * HOUR_MS + 55 * MINUTE_MS
    cand_one = _make_candidate(
        candidate_id="hold-9h-one-boundary",
        source_published_ms=t_one_boundary,
        planned_entry_ms=t_one_boundary,
        planned_hold_ms=9 * HOUR_MS,
        expiry_ms=t_one_boundary + 4 * HOUR_MS,
        funding_rate_8h=Decimal("0.0010"),
    )
    cand_two = _make_candidate(
        candidate_id="hold-9h-two-boundaries",
        source_published_ms=t_two_boundaries,
        planned_entry_ms=t_two_boundaries,
        planned_hold_ms=9 * HOUR_MS,
        expiry_ms=t_two_boundaries + 4 * HOUR_MS,
        funding_rate_8h=Decimal("0.0010"),
    )
    res_one = score_opportunities_v2([cand_one], tick_ms=t_one_boundary).results[0]
    res_two = score_opportunities_v2([cand_two], tick_ms=t_two_boundaries).results[0]

    assert res_one.funding_settlement_count == 1
    assert res_two.funding_settlement_count == 2
    assert res_one.funding_settlement_method == "EXACT_UTC_8H_BOUNDARIES"
    assert res_two.adverse_funding_reserve_per_unit == Decimal("2") * res_one.adverse_funding_reserve_per_unit
    assert res_two.rr_net_conservative is not None and res_one.rr_net_conservative is not None
    assert res_two.rr_net_conservative < res_one.rr_net_conservative


# ---------------------------------------------------------------------------
# 6. Disjoint u_rr vs u_carry (Zero Double-Penalization of Adverse Funding)
# ---------------------------------------------------------------------------


def test_disjoint_u_rr_and_u_carry_never_double_penalize_adverse_funding() -> None:
    policy = OpportunityScoringPolicyV2()
    adverse_rates = (Decimal("0.0001"), Decimal("0.0005"), Decimal("0.0010"), Decimal("0.0015"))
    prev_rr = None
    for rate in adverse_rates:
        _, rr_net, u_rr, reserve, fav_bps, u_carry = compute_rr_and_carry(
            entry_price=Decimal("100"),
            stop_price=Decimal("98"),
            target_price=Decimal("106"),
            direction="LONG",
            settlement_count=6,
            funding_rate_8h=rate,
            policy=policy,
        )
        assert rr_net is not None and u_rr is not None and reserve is not None
        assert reserve > Decimal("0")
        assert fav_bps == Decimal("0")
        assert u_carry == Decimal("0")
        if prev_rr is not None:
            assert rr_net < prev_rr
        prev_rr = rr_net

    rr_fee_only, rr_neutral, u_rr_neutral, res_neutral, fav_neutral, u_carry_neutral = compute_rr_and_carry(
        entry_price=Decimal("100"),
        stop_price=Decimal("98"),
        target_price=Decimal("106"),
        direction="LONG",
        settlement_count=6,
        funding_rate_8h=Decimal("0"),
        policy=policy,
    )
    assert rr_neutral == rr_fee_only
    assert res_neutral == Decimal("0")
    assert fav_neutral == Decimal("0")
    assert u_carry_neutral == Decimal("0")

    favorable_rates = (Decimal("-0.0001"), Decimal("-0.0003"), Decimal("-0.0005"))
    prev_carry = Decimal("0")
    for rate in favorable_rates:
        _, rr_fav, u_rr_fav, res_fav, fav_bps, u_carry_fav = compute_rr_and_carry(
            entry_price=Decimal("100"),
            stop_price=Decimal("98"),
            target_price=Decimal("106"),
            direction="LONG",
            settlement_count=6,
            funding_rate_8h=rate,
            policy=policy,
        )
        assert res_fav == Decimal("0")
        assert rr_fav == rr_neutral
        assert u_rr_fav == u_rr_neutral
        assert fav_bps is not None and fav_bps > Decimal("0")
        assert u_carry_fav is not None and Decimal("0") < u_carry_fav <= Decimal("1")
        assert u_carry_fav > prev_carry
        prev_carry = u_carry_fav

    _, rr_short_adv, _, res_short_adv, fav_short_adv, carry_short_adv = compute_rr_and_carry(
        entry_price=Decimal("100"),
        stop_price=Decimal("102"),
        target_price=Decimal("94"),
        direction="SHORT",
        settlement_count=6,
        funding_rate_8h=Decimal("-0.0005"),
        policy=policy,
    )
    assert res_short_adv is not None and res_short_adv > Decimal("0")
    assert fav_short_adv == Decimal("0")
    assert carry_short_adv == Decimal("0")

    _, rr_short_fav, _, res_short_fav, fav_short_fav, carry_short_fav = compute_rr_and_carry(
        entry_price=Decimal("100"),
        stop_price=Decimal("102"),
        target_price=Decimal("94"),
        direction="SHORT",
        settlement_count=6,
        funding_rate_8h=Decimal("0.0005"),
        policy=policy,
    )
    assert res_short_fav == Decimal("0")
    assert rr_short_fav is not None and rr_short_adv is not None and rr_short_fav > rr_short_adv
    assert fav_short_fav == Decimal("30")
    assert carry_short_fav == Decimal("1")


# ---------------------------------------------------------------------------
# 7. Hard Gates vs Bounded [0, 1] Soft Scores & Fixed-R / Eligibility Authority
# ---------------------------------------------------------------------------


def test_hard_gates_reject_independently_without_scoring_or_ranking() -> None:
    tick_ms = DEFAULT_TICK_MS
    cases = [
        (
            "warmup-fail",
            _make_candidate(
                candidate_id="warmup-fail",
                regime_snapshot=_make_regime_fixture("INSUFFICIENT_WARMUP", cycle_ms=tick_ms),
            ),
            REASON_REGIME_WARMUP_NOT_OK,
        ),
        (
            "shock-fail",
            _make_candidate(
                candidate_id="shock-fail",
                regime_snapshot=_make_regime_fixture("SHOCK_DISLOCATION", cycle_ms=tick_ms),
            ),
            REASON_REGIME_SHOCK_ACTIVE,
        ),
        (
            "state-e-fail",
            _make_candidate(
                candidate_id="state-e-fail",
                regime_snapshot=_make_regime_fixture("TRANSITION_OR_DRIFTING_RANGE", cycle_ms=tick_ms),
            ),
            REASON_REGIME_STATE_NOT_ADMITTING,
        ),
        (
            "ineligible-strategy",
            _make_candidate(
                candidate_id="ineligible-strategy",
                strategy_id=PURE_RANGE_SWEEP_12H_24H_V1,
                regime_snapshot=_make_regime_fixture("ALIGNED_TREND", direction="UP", cycle_ms=tick_ms),
            ),
            REASON_STRATEGY_NOT_ELIGIBLE_FOR_REGIME,
        ),
        (
            "direction-mismatch",
            _make_candidate(
                candidate_id="direction-mismatch",
                direction="SHORT",
                entry_price=Decimal("100"),
                stop_price=Decimal("102"),
                target_price=Decimal("94"),
                regime_snapshot=_make_regime_fixture("ALIGNED_TREND", direction="UP", cycle_ms=tick_ms),
            ),
            REASON_REGIME_DIRECTION_MISMATCH,
        ),
        (
            "bad-geometry",
            _make_candidate(
                candidate_id="bad-geometry",
                entry_price=Decimal("100"),
                stop_price=Decimal("101"),
                target_price=Decimal("106"),
            ),
            REASON_INVALID_GEOMETRY_LEVELS,
        ),
        (
            "stale-source",
            _make_candidate(
                candidate_id="stale-source",
                source_published_ms=tick_ms - 400_000,
                regime_snapshot=_make_regime_fixture("ALIGNED_TREND", direction="UP", cycle_ms=tick_ms),
            ),
            REASON_SOURCE_STALE,
        ),
        (
            "expired-candidate",
            _make_candidate(
                candidate_id="expired-candidate",
                expiry_ms=tick_ms,
            ),
            REASON_CANDIDATE_EXPIRED,
        ),
        (
            "wide-spread",
            _make_candidate(
                candidate_id="wide-spread",
                spread_bps=Decimal("75"),
            ),
            REASON_SPREAD_EXCEEDS_LIMIT,
        ),
        (
            "low-net-rr",
            _make_candidate(
                candidate_id="low-net-rr",
                entry_price=Decimal("100"),
                stop_price=Decimal("98"),
                target_price=Decimal("101.8"),
            ),
            REASON_NET_RR_BELOW_MINIMUM,
        ),
    ]
    batch = score_opportunities_v2([cand for _, cand, _ in cases], tick_ms=tick_ms)
    by_id = {res.candidate_id: res for res in batch.results}
    for cid, _, expected_reason in cases:
        res = by_id[cid]
        assert res.admitted is False
        assert res.admission_status == ADMISSION_STATUS_REJECTED
        assert expected_reason in res.hard_gate_reasons
        assert res.composite_score is None
        assert res.rank is None
        assert res.diagnostic_rank is None
        assert res.fixed_r_authority_preserved is True
        assert res.sizing_override_allowed is False
        assert res.eligibility_override_allowed is False
        assert res.grants_production_eligibility is False
        assert res.scoring_role == SCORING_AUTHORITY_ROLE
        assert res.adverse_funding_double_penalized is False


def test_provisional_liquidity_heuristic_false_is_telemetry_only_never_veto() -> None:
    snap = _make_regime_fixture("ALIGNED_TREND", direction="UP", liquidity_heuristic_ok=False)
    cand = _make_candidate(candidate_id="heur-low-depth", regime_snapshot=snap)
    batch = score_opportunities_v2([cand], tick_ms=DEFAULT_TICK_MS)
    res = batch.results[0]
    assert res.admitted is True
    assert res.admission_status == ADMISSION_STATUS_ECONOMICALLY_VERIFIED
    assert res.hard_gate_reasons == (REASON_ADMITTED,)
    assert REASON_PROVISIONAL_TOP5_DEPTH_TELEMETRY_ONLY in res.telemetry_reasons
    assert res.rank == 1


# ---------------------------------------------------------------------------
# 8. Reproducible u_geom, Volatility-Adjusted Cross-Sectional u_rs & gamma_crowd
# ---------------------------------------------------------------------------


def test_reproducible_u_geom_atr_scale_bands() -> None:
    policy = OpportunityScoringPolicyV2()
    ideal = compute_u_geom(
        entry_price=Decimal("100"),
        stop_price=Decimal("98"),
        target_price=Decimal("106"),
        direction="LONG",
        atr_4h=Decimal("1.5"),
        policy=policy,
    )
    assert ideal == Decimal("1")

    noise = compute_u_geom(
        entry_price=Decimal("100"),
        stop_price=Decimal("99.85"),
        target_price=Decimal("100.45"),
        direction="LONG",
        atr_4h=Decimal("1.5"),
        policy=policy,
    )
    assert noise == Decimal("0")

    mid = compute_u_geom(
        entry_price=Decimal("100"),
        stop_price=Decimal("99.375"),
        target_price=Decimal("103"),
        direction="LONG",
        atr_4h=Decimal("1"),
        policy=policy,
    )
    assert mid == Decimal("0.75")


def test_vol_adjusted_rs_cross_sectional_percentile_and_ties() -> None:
    btc = _make_candidate(
        candidate_id="btc-strong-rs",
        symbol="BTCUSDT",
        return_168h=Decimal("0.10"),
        realized_vol_168h=Decimal("0.02"),
    )
    eth = _make_candidate(
        candidate_id="eth-mid-rs",
        symbol="ETHUSDT",
        return_168h=Decimal("0.10"),
        realized_vol_168h=Decimal("0.05"),
    )
    sol = _make_candidate(
        candidate_id="sol-tie-rs",
        symbol="SOLUSDT",
        return_168h=Decimal("0.04"),
        realized_vol_168h=Decimal("0.02"),
    )
    link = _make_candidate(
        candidate_id="link-weak-rs",
        symbol="LINKUSDT",
        return_168h=Decimal("-0.04"),
        realized_vol_168h=Decimal("0.04"),
    )
    batch = score_opportunities_v2([btc, eth, sol, link], tick_ms=DEFAULT_TICK_MS)
    by_id = {r.candidate_id: r for r in batch.results}

    assert by_id["btc-strong-rs"].rs_metric_name == RS_METRIC_NAME
    assert by_id["btc-strong-rs"].rs_normalization_mode == "CROSS_SECTIONAL_PERCENTILE_VOL_ADJUSTED_RS"
    assert by_id["btc-strong-rs"].vol_adjusted_rs_raw == Decimal("5")
    assert by_id["btc-strong-rs"].sub_scores["u_rs"] == Decimal("1")
    assert by_id["eth-mid-rs"].sub_scores["u_rs"] == Decimal("0.5")
    assert by_id["sol-tie-rs"].sub_scores["u_rs"] == Decimal("0.5")
    assert by_id["link-weak-rs"].sub_scores["u_rs"] == Decimal("0")

    single = score_opportunities_v2([btc], tick_ms=DEFAULT_TICK_MS).results[0]
    assert single.rs_normalization_mode == "SINGLE_PEER_BOUNDED_VOL_ADJUSTED_RS"
    assert single.sub_scores["u_rs"] == Decimal("1")


def test_gamma_crowd_is_same_direction_cluster_crowding_not_correlation() -> None:
    policy = OpportunityScoringPolicyV2()
    exposures = (
        ActiveExposureV2(symbol="BTCUSDT", direction="LONG", cluster="MAJORS"),
        ActiveExposureV2(symbol="ETHUSDT", direction="LONG", cluster="MAJORS"),
        ActiveExposureV2(symbol="SOLUSDT", direction="SHORT", cluster="MAJORS"),
        ActiveExposureV2(symbol="LINKUSDT", direction="LONG", cluster="ALT_DEFI"),
    )
    penalty_btc = compute_gamma_crowd(
        symbol="BTCUSDT",
        direction="LONG",
        candidate_cluster="MAJORS",
        active_exposures=exposures,
        cluster_map=None,
        policy=policy,
    )
    assert penalty_btc == Decimal("0.30")

    penalty_short = compute_gamma_crowd(
        symbol="BTCUSDT",
        direction="SHORT",
        candidate_cluster="MAJORS",
        active_exposures=exposures,
        cluster_map=None,
        policy=policy,
    )
    assert penalty_short == Decimal("0.10")

    cand = _make_candidate(candidate_id="btc-crowd-test", symbol="BTCUSDT", direction="LONG", cluster="MAJORS")
    unpenalized = score_opportunities_v2([cand], tick_ms=DEFAULT_TICK_MS, policy=policy).results[0]
    penalized = score_opportunities_v2(
        [cand],
        tick_ms=DEFAULT_TICK_MS,
        policy=policy,
        active_exposures=exposures,
    ).results[0]
    assert penalized.crowding_penalty_semantic == CROWDING_PENALTY_SEMANTIC
    assert penalized.carry_disjoint_semantic == CARRY_DISJOINT_SEMANTIC
    assert penalized.gamma_crowd == Decimal("0.30")
    assert penalized.base_score == unpenalized.base_score
    assert unpenalized.base_score is not None

    @exact
    def _expected_composite(base: Decimal, crowd: Decimal) -> Decimal:
        return max(Decimal("0"), base - crowd)

    assert penalized.composite_score == _expected_composite(unpenalized.base_score, Decimal("0.30"))


# ---------------------------------------------------------------------------
# 9. Common-Intersection Peer Ranking (A_common) & Zero Silent Zero-Imputation
# ---------------------------------------------------------------------------


def test_common_intersection_a_common_for_soft_features_and_zero_settlement_funding() -> None:
    # Both peers have known funding (economically verified), Peer B misses soft features return_168h & atr_4h.
    peer_a = _make_candidate(
        candidate_id="peer-a-complete",
        symbol="BTCUSDT",
        return_168h=Decimal("0.15"),
        realized_vol_168h=Decimal("0.05"),
        funding_rate_8h=Decimal("0.0002"),
        atr_4h=Decimal("1.5"),
    )
    peer_b = _make_candidate(
        candidate_id="peer-b-missing-soft",
        symbol="ETHUSDT",
        return_168h=None,
        realized_vol_168h=Decimal("0.05"),
        funding_rate_8h=Decimal("0.0002"),
        atr_4h=None,
    )
    batch = score_opportunities_v2([peer_a, peer_b], tick_ms=DEFAULT_TICK_MS)
    by_id = {r.candidate_id: r for r in batch.results}

    assert by_id["peer-b-missing-soft"].admitted is True
    assert by_id["peer-b-missing-soft"].sub_scores["u_rs"] is None
    assert by_id["peer-b-missing-soft"].sub_scores["u_geom"] is None
    assert "return_168h" in by_id["peer-b-missing-soft"].missing_features
    assert "atr_4h" in by_id["peer-b-missing-soft"].missing_features

    assert batch.a_common == ("u_regime", "u_rr", "u_carry")
    assert set(batch.excluded_from_a_common) == {"u_geom", "u_rs"}
    assert abs(sum(batch.effective_weights.values(), Decimal("0")) - Decimal("1")) <= Decimal("1e-25")
    assert by_id["peer-a-complete"].base_score == by_id["peer-b-missing-soft"].base_score
    assert by_id["peer-a-complete"].rank_status == "RANKED_A_COMMON_INTERSECTION"
    assert by_id["peer-b-missing-soft"].rank_status == "RANKED_A_COMMON_INTERSECTION"

    # Zero settlements + missing funding_rate_8h requires NO imputation (0 settlements occur -> economically verified).
    t_inside = UTC_DAY_00Z_MS + 1 * HOUR_MS
    peer_zero_settle = _make_candidate(
        candidate_id="peer-zero-settle",
        source_published_ms=t_inside,
        planned_entry_ms=t_inside,
        planned_hold_ms=4 * HOUR_MS,
        expiry_ms=t_inside + 2 * HOUR_MS,
        funding_rate_8h=None,
    )
    res_zero = score_opportunities_v2([peer_zero_settle], tick_ms=t_inside).results[0]
    assert res_zero.funding_settlement_count == 0
    assert res_zero.admission_status == ADMISSION_STATUS_ECONOMICALLY_VERIFIED
    assert res_zero.admitted is True
    assert res_zero.sub_scores["u_rr"] is not None
    assert res_zero.sub_scores["u_carry"] == Decimal("0")
    assert "funding_rate_8h" not in res_zero.missing_features


def test_permutation_invariance_of_opportunity_scoring_v2() -> None:
    c1 = _make_candidate(
        candidate_id="c1",
        symbol="BTCUSDT",
        target_price=Decimal("108"),
        return_168h=Decimal("0.12"),
        realized_vol_168h=Decimal("0.04"),
    )
    c2 = _make_candidate(
        candidate_id="c2",
        symbol="ETHUSDT",
        target_price=Decimal("105"),
        return_168h=Decimal("0.06"),
        realized_vol_168h=Decimal("0.04"),
    )
    c3 = _make_candidate(
        candidate_id="c3",
        symbol="SOLUSDT",
        funding_rate_8h=None,
    )
    c4 = _make_candidate(
        candidate_id="c4",
        symbol="LINKUSDT",
        regime_snapshot=_make_regime_fixture("SHOCK_DISLOCATION", symbol="LINKUSDT"),
    )
    b_forward = score_opportunities_v2([c1, c2, c3, c4], tick_ms=DEFAULT_TICK_MS)
    b_reverse = score_opportunities_v2([c4, c3, c2, c1], tick_ms=DEFAULT_TICK_MS)
    assert b_forward.batch_sha256 == b_reverse.batch_sha256
    assert b_forward.to_canonical_dict() == b_reverse.to_canonical_dict()


# ---------------------------------------------------------------------------
# 10. flow_var Omitted by Default Unless >= 336 Finalized 5m Bars Supplied
# ---------------------------------------------------------------------------


def test_flow_var_omitted_by_default_and_requires_336_finalized_5m_bars() -> None:
    cand_336 = _make_candidate(
        candidate_id="flow-336",
        flow_var_z=Decimal("-2.5"),
        finalized_5m_bar_count=FLOW_VAR_MIN_FINALIZED_5M_BARS,
    )
    res_default = score_opportunities_v2([cand_336], tick_ms=DEFAULT_TICK_MS).results[0]
    assert res_default.sub_scores["u_flow_var"] is None
    assert "u_flow_var" not in res_default.a_common
    assert REASON_FLOW_VAR_OMITTED_BY_DEFAULT in res_default.telemetry_reasons

    opt_in_policy = OpportunityScoringPolicyV2(
        include_flow_var=True,
        weights={
            "u_regime": Decimal("0.20"),
            "u_rr": Decimal("0.25"),
            "u_geom": Decimal("0.20"),
            "u_rs": Decimal("0.15"),
            "u_carry": Decimal("0.10"),
            "u_flow_var": Decimal("0.10"),
        },
    )
    cand_plan_a_64 = _make_candidate(
        candidate_id="flow-plan-a-64",
        flow_var_z=Decimal("-2.5"),
        finalized_5m_bar_count=64,
    )
    batch_64 = score_opportunities_v2([cand_plan_a_64], tick_ms=DEFAULT_TICK_MS, policy=opt_in_policy)
    res_64 = batch_64.results[0]
    assert res_64.sub_scores["u_flow_var"] is None
    assert "u_flow_var" not in batch_64.a_common
    assert "u_flow_var" in batch_64.excluded_from_a_common
    assert "flow_var_5m_336bars" in res_64.missing_features
    assert REASON_FLOW_VAR_OMITTED_LT_336_5M_BARS in res_64.telemetry_reasons

    batch_336 = score_opportunities_v2([cand_336], tick_ms=DEFAULT_TICK_MS, policy=opt_in_policy)
    res_336 = batch_336.results[0]
    assert res_336.sub_scores["u_flow_var"] == Decimal("0.75")
    assert "u_flow_var" in batch_336.a_common


# ---------------------------------------------------------------------------
# 11. Versioned Candidate Specifications & V2 <0.70 vs V3 <0.65 Distinction
# ---------------------------------------------------------------------------


def test_versioned_candidate_descriptors_immutability_and_semantics() -> None:
    descriptors = list_candidate_descriptors_v2()
    assert tuple(d.strategy_id for d in descriptors) == CANDIDATE_IDS_V2
    assert len(CANDIDATE_POOL_V2) == 4

    for desc in descriptors:
        assert desc.compatibility_semantic == COMPATIBILITY_SEMANTIC_TAG
        assert desc.default_production_allocation_unchanged is True
        assert desc.governance_ceiling == "SHADOW_ONLY"
        assert desc.regime_compatibility_v3["TRANSITION_OR_DRIFTING_RANGE"] == Decimal("0")
        assert desc.regime_compatibility_v3["SHOCK_DISLOCATION"] == Decimal("0")
        assert desc.funding_reserve_spec.disjoint_from_u_carry is True
        assert len(desc.descriptor_sha256) == 64
        with pytest.raises(FrozenInstanceError):
            desc.version = "99"  # type: ignore[misc]
        with pytest.raises(TypeError):
            desc.regime_compatibility_v3["PURE_RANGE"] = Decimal("1")  # type: ignore[index]

    donchian = get_candidate_descriptor_v2(SIMPLE_DONCHIAN_ATR_BASELINE_V1)
    assert donchian == SIMPLE_DONCHIAN_ATR_BASELINE_DESCRIPTOR
    assert donchian.default_planned_hold_hours == 96
    assert donchian.funding_reserve_spec.conservative_settlement_ceiling == 12
    assert donchian.funding_reserve_spec.adverse_funding_floor_rate == Decimal("0.00010")

    rh1 = get_candidate_descriptor_v2(RH1_SWING_SHORT_48H_V1)
    assert rh1 == RH1_SWING_SHORT_48H_DESCRIPTOR
    assert rh1.default_planned_hold_hours == 48
    assert rh1.funding_reserve_spec.conservative_settlement_ceiling == 6
    assert rh1.regime_compatibility_v3["TREND_PULLBACK_CONTINUATION"] == Decimal("1")

    sweep = get_candidate_descriptor_v2(PURE_RANGE_SWEEP_12H_24H_V1)
    assert sweep == PURE_RANGE_SWEEP_12H_24H_DESCRIPTOR
    assert sweep.supported_hold_hours == (12, 24)
    assert sweep.compatible_v3_states == ("PURE_RANGE",)
    assert SWEEP_RECLAIM_SHADOW_V1 in sweep.distinct_from_strategy_ids
    assert sweep.funding_reserve_spec.settlement_count_for_interval(override_hold_hours=12) == (
        2,
        "CONSERVATIVE_CEILING_8H_UTC",
    )
    assert sweep.funding_reserve_spec.settlement_count_for_interval(override_hold_hours=24) == (
        3,
        "CONSERVATIVE_CEILING_8H_UTC",
    )

    squeeze = get_candidate_descriptor_v2(PRICE_ONLY_SQUEEZE_48H_V1)
    assert squeeze == PRICE_ONLY_SQUEEZE_48H_DESCRIPTOR
    assert squeeze.requires_oi is False
    assert SQUEEZE_OI_SHADOW_V1 in squeeze.distinct_from_strategy_ids
    assert squeeze.strategy_id != SQUEEZE_OI_SHADOW_V1
    assert squeeze.compatible_v3_states == ("VOLATILITY_COMPRESSION_SQUEEZE",)
    assert squeeze.compression_threshold_v3 == V3_COMPRESSION_THRESHOLD == Decimal("0.65")
    assert squeeze.compression_threshold_v2_reference == V2_VOLATILITY_LOW_THRESHOLD == Decimal("0.70")
    assert squeeze.compression_semantics_note == COMPRESSION_SEMANTICS_V3

    assert classify_compression_v2_v3_distinction(Decimal("0.64")) == "COMPRESSED_BOTH_V2_AND_V3"
    assert (
        classify_compression_v2_v3_distinction(Decimal("0.67"))
        == "V2_LOW_ONLY_GAP_0_65_TO_0_70_NOT_V3_COMPRESSED"
    )
    assert classify_compression_v2_v3_distinction(Decimal("0.70")) == "NOT_COMPRESSED_V2_OR_V3"

    with pytest.raises(StrategyContractError, match="INVALID_COMPATIBILITY_SEMANTIC"):
        StrategyCandidateDescriptorV2(
            strategy_id="TEST_FAKE_CANDIDATE_V1",
            version="1",
            family="TEST",
            horizon_lane=HorizonLane.SWING_SHORT,
            planned_hold_hours_min=24,
            planned_hold_hours_max=48,
            default_planned_hold_hours=48,
            supported_hold_hours=(48,),
            signal_frame="4h",
            setup_frames=("4h",),
            requires_oi=False,
            requires_funding=True,
            distinct_from_strategy_ids=(),
            regime_compatibility_v3={
                "ALIGNED_TREND": Decimal("1"),
                "TREND_PULLBACK_CONTINUATION": Decimal("0"),
                "PURE_RANGE": Decimal("0"),
                "VOLATILITY_COMPRESSION_SQUEEZE": Decimal("0"),
                "TRANSITION_OR_DRIFTING_RANGE": Decimal("0"),
                "SHOCK_DISLOCATION": Decimal("0"),
            },
            funding_reserve_spec=FundingReserveSpecV2(planned_hold_hours=48),
            priority_rank_default=10,
            description="Invalid semantic test.",
            compatibility_semantic="CALIBRATED_WIN_PROBABILITY",
        )


def test_compatible_candidates_for_regime_v3_and_manifest() -> None:
    assert compatible_candidates_for_regime_v3(_make_regime_fixture("INSUFFICIENT_WARMUP")) == ()
    assert compatible_candidates_for_regime_v3(_make_regime_fixture("SHOCK_DISLOCATION")) == ()
    assert compatible_candidates_for_regime_v3(_make_regime_fixture("TRANSITION_OR_DRIFTING_RANGE")) == ()

    state_b_matches = compatible_candidates_for_regime_v3(
        _make_regime_fixture("TREND_PULLBACK_CONTINUATION", direction="UP")
    )
    assert tuple(desc.strategy_id for desc, _ in state_b_matches) == (
        RESEARCH_CANDIDATE_ADMISSION_MATRIX_V2["TREND_PULLBACK_CONTINUATION"]
    )

    state_c_matches = compatible_candidates_for_regime_v3(_make_regime_fixture("PURE_RANGE", direction="NEUTRAL"))
    assert tuple(desc.strategy_id for desc, _ in state_c_matches) == (
        RESEARCH_CANDIDATE_ADMISSION_MATRIX_V2["PURE_RANGE"]
    )

    state_d_matches = compatible_candidates_for_regime_v3(
        _make_regime_fixture("VOLATILITY_COMPRESSION_SQUEEZE", direction="NEUTRAL")
    )
    assert tuple(desc.strategy_id for desc, _ in state_d_matches) == (
        RESEARCH_CANDIDATE_ADMISSION_MATRIX_V2["VOLATILITY_COMPRESSION_SQUEEZE"]
    )

    manifest = candidate_pool_manifest_v2()
    assert manifest["candidate_count"] == 4
    assert manifest["compatibility_semantic"] == COMPATIBILITY_SEMANTIC_TAG
    assert manifest["default_production_allocation_unchanged"] is True
    assert len(manifest["manifest_sha256"]) == 64
    json.dumps(manifest, sort_keys=True)


# ---------------------------------------------------------------------------
# 12. Opt-In Deterministic Portfolio Conflict Specifications & Invariants
# ---------------------------------------------------------------------------


def test_portfolio_conflict_spec_opt_in_disabled_by_default_preserves_allocation() -> None:
    c_long = ConflictCandidateInputV2(
        candidate_id="btc-long-donchian",
        symbol="BTCUSDT",
        strategy_id=SIMPLE_DONCHIAN_ATR_BASELINE_V1,
        direction="LONG",
        horizon_lane=HorizonLane.SWING_MEDIUM,
        composite_score=Decimal("0.82"),
        planned_entry_ms=UTC_DAY_00Z_MS + 7 * HOUR_MS,
    )
    c_short = ConflictCandidateInputV2(
        candidate_id="btc-short-sweep",
        symbol="BTCUSDT",
        strategy_id=PURE_RANGE_SWEEP_12H_24H_V1,
        direction="SHORT",
        horizon_lane=HorizonLane.INTRADAY,
        composite_score=Decimal("0.75"),
        planned_entry_ms=UTC_DAY_00Z_MS + 7 * HOUR_MS,
        planned_hold_hours=12,
    )
    default_policy = PortfolioConflictPolicyV2()
    assert default_policy.enabled is False
    res = resolve_portfolio_conflicts_v2([c_long, c_short], policy=default_policy)
    assert res.policy_enabled is False
    assert res.allocation_changed is False
    assert res.allocation_mode == "OPT_IN_DISABLED_NO_ALLOCATION_CHANGE"
    assert res.default_production_allocation_unchanged is True
    assert res.fixed_r_authority_preserved is True
    assert res.selected_candidate_ids == ()
    assert res.suppressed_candidate_ids == ()
    assert all(d.disposition == DISPOSITION_UNCHANGED_OPT_IN_DISABLED for d in res.decisions)
    flag_codes = {f.code for f in res.conflict_flags}
    assert CONFLICT_OPPOSING_DIRECTION in flag_codes
    assert CONFLICT_SAME_SYMBOL_MULTI_CANDIDATE in flag_codes

    by_id = {d.candidate_id: d for d in res.decisions}
    assert by_id["btc-short-sweep"].funding_settlement_count == 2
    assert by_id["btc-short-sweep"].funding_settlement_method == "EXACT_UTC_8H_BOUNDARIES"
    assert by_id["btc-long-donchian"].funding_settlement_count == 12


def test_portfolio_conflict_spec_opt_in_exclusivity_tie_break_and_opposing_exposure() -> None:
    policy = PortfolioConflictPolicyV2(enabled=True)
    btc_rh1 = ConflictCandidateInputV2(
        candidate_id="btc-rh1",
        symbol="BTCUSDT",
        strategy_id=RH1_SWING_SHORT_48H_V1,
        direction="LONG",
        horizon_lane=HorizonLane.SWING_SHORT,
        composite_score=Decimal("0.80"),
    )
    btc_donchian = ConflictCandidateInputV2(
        candidate_id="btc-donchian",
        symbol="BTCUSDT",
        strategy_id=SIMPLE_DONCHIAN_ATR_BASELINE_V1,
        direction="LONG",
        horizon_lane=HorizonLane.SWING_MEDIUM,
        composite_score=Decimal("0.80"),
    )
    eth_short_opposing = ConflictCandidateInputV2(
        candidate_id="eth-short-opposing",
        symbol="ETHUSDT",
        strategy_id=PURE_RANGE_SWEEP_12H_24H_V1,
        direction="SHORT",
        horizon_lane=HorizonLane.INTRADAY,
        composite_score=Decimal("0.92"),
    )
    eth_long_aligned = ConflictCandidateInputV2(
        candidate_id="eth-long-aligned",
        symbol="ETHUSDT",
        strategy_id=PRICE_ONLY_SQUEEZE_48H_V1,
        direction="LONG",
        horizon_lane=HorizonLane.SWING_SHORT,
        composite_score=Decimal("0.70"),
    )
    exposures = (ActiveExposureV2(symbol="ETHUSDT", direction="LONG"),)

    res_a = resolve_portfolio_conflicts_v2(
        [btc_rh1, btc_donchian, eth_short_opposing, eth_long_aligned],
        policy=policy,
        active_exposures=exposures,
    )
    res_b = resolve_portfolio_conflicts_v2(
        [eth_long_aligned, eth_short_opposing, btc_donchian, btc_rh1],
        policy=policy,
        active_exposures=exposures,
    )
    assert res_a.resolution_sha256 == res_b.resolution_sha256
    assert res_a.to_canonical_dict() == res_b.to_canonical_dict()

    assert res_a.allocation_mode == "OPT_IN_CONFLICT_SPEC_APPLIED"
    assert res_a.selected_candidate_ids == ("btc-donchian", "eth-long-aligned")
    assert set(res_a.suppressed_candidate_ids) == {"btc-rh1", "eth-short-opposing"}
    by_id = {d.candidate_id: d for d in res_a.decisions}
    assert by_id["btc-donchian"].disposition == DISPOSITION_SELECTED
    assert by_id["btc-rh1"].disposition == DISPOSITION_SUPPRESSED_SAME_SYMBOL_EXCLUSIVITY
    assert by_id["eth-short-opposing"].disposition == DISPOSITION_SUPPRESSED_OPPOSING_EXISTING_POSITION
    assert CONFLICT_OPPOSING_EXISTING_POSITION in by_id["eth-short-opposing"].conflict_flags
    assert by_id["eth-long-aligned"].disposition == DISPOSITION_SELECTED
    assert by_id["eth-short-opposing"].funding_settlement_count == 2
    assert by_id["eth-short-opposing"].funding_settlement_method == "CONSERVATIVE_CEILING_8H_UTC"


def test_empty_a_common_fails_closed_without_zero_imputation() -> None:
    policy = OpportunityScoringPolicyV2(
        weights={
            "u_regime": Decimal("0"),
            "u_rr": Decimal("0"),
            "u_geom": Decimal("0.5"),
            "u_rs": Decimal("0.5"),
            "u_carry": Decimal("0"),
            "u_flow_var": Decimal("0"),
        }
    )
    peer_a = _make_candidate(
        candidate_id="empty-acommon-a",
        symbol="BTCUSDT",
        atr_4h=Decimal("1.5"),
        return_168h=None,
    )
    peer_b = _make_candidate(
        candidate_id="empty-acommon-b",
        symbol="ETHUSDT",
        atr_4h=None,
        return_168h=Decimal("0.10"),
        realized_vol_168h=Decimal("0.05"),
    )
    batch = score_opportunities_v2([peer_a, peer_b], tick_ms=DEFAULT_TICK_MS, policy=policy)
    assert batch.a_common == ()
    assert set(batch.excluded_from_a_common) == {"u_geom", "u_rs"}
    assert dict(batch.effective_weights) == {}
    for res in batch.results:
        assert res.admitted is True
        assert res.base_score is None
        assert res.composite_score is None
        assert res.rank is None
        assert res.rank_status == "UNRANKABLE_EMPTY_A_COMMON"
        assert "EMPTY_COMMON_FEATURE_INTERSECTION" in res.telemetry_reasons


def test_score_result_contract_rejects_tampered_invariants() -> None:
    valid = score_opportunities_v2([_make_candidate()], tick_ms=DEFAULT_TICK_MS).results[0]

    with pytest.raises(StrategyContractError, match="INCONSISTENT_REJECTED_FLAGS"):
        replace(valid, admission_status=ADMISSION_STATUS_REJECTED, hard_gate_reasons=(REASON_SOURCE_STALE,))
    with pytest.raises(StrategyContractError, match="REJECTED_CANDIDATE_MUST_NOT_BE_SCORED_OR_RANKED"):
        replace(
            valid,
            admission_status=ADMISSION_STATUS_REJECTED,
            admitted=False,
            economically_verified=False,
            diagnostic_only=False,
            hard_gate_reasons=(REASON_SOURCE_STALE,),
        )
    with pytest.raises(StrategyContractError, match="DOUBLE_PENALIZED_FUNDING_FORBIDDEN"):
        replace(valid, adverse_funding_double_penalized=True)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="FIXED_R_AUTHORITY_VIOLATION"):
        replace(valid, fixed_r_authority_preserved=False)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="SIZING_OVERRIDE_FORBIDDEN"):
        replace(valid, sizing_override_allowed=True)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="ELIGIBILITY_OVERRIDE_FORBIDDEN"):
        replace(valid, eligibility_override_allowed=True)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="PRODUCTION_ELIGIBILITY_GRANT_FORBIDDEN"):
        replace(valid, grants_production_eligibility=True)  # type: ignore[arg-type]
