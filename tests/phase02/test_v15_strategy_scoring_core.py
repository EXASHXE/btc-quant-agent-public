"""Deterministic offline tests for Wave 1 Track C (OpportunityScoreV2 & Candidate Pool V2).

Covers:
- Pure-stdlib / zero-I/O / zero-float / zero-Track-B-direct-import AST purity.
- Structural RegimeSnapshotV3Protocol consumption & M-03 cross-field coherence.
- Hard gates vs bounded [0, 1] soft sub-score separation.
- Exact UTC 8-hour funding settlement counting (no // 8h truncation).
- Disjoint u_rr vs u_carry (zero double-penalization of adverse funding).
- Reproducible u_geom and volatility-adjusted cross-sectional u_rs.
- gamma_crowd crowding penalty (explicitly not measured correlation).
- Common-intersection peer ranking (A_common) with zero silent zero-imputation.
- flow_var omission by default unless >= 336 finalized 5m bars supplied.
- Fixed-R risk authority and strategy eligibility preservation.
- Versioned candidate descriptors (Donchian 96h, RH1 48h, PURE_RANGE 12h/24h,
  Price-only Squeeze 48h distinct from Squeeze-OI and V2 <0.70 vs V3 <0.65).
- Opt-in deterministic portfolio conflict specification helpers.
"""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError, dataclass, replace
from decimal import Decimal
from enum import StrEnum
import json
from pathlib import Path
import sys
from types import MappingProxyType
from typing import Mapping

import pytest

from quant_core.market_context.contracts import exact
from quant_core.opportunity_scoring_v2 import (
    CARRY_DISJOINT_SEMANTIC,
    COMPRESSION_SEMANTICS_V3,
    CROWDING_PENALTY_SEMANTIC,
    FLOW_VAR_MIN_FINALIZED_5M_BARS,
    FUNDING_SETTLEMENT_INTERVAL_MS,
    MEMBERSHIP_SCORES_SEMANTIC,
    REASON_ADMITTED,
    REASON_CANDIDATE_EXPIRED,
    REASON_FLOW_VAR_OMITTED_BY_DEFAULT,
    REASON_FLOW_VAR_OMITTED_LT_336_5M_BARS,
    REASON_INVALID_GEOMETRY_LEVELS,
    REASON_NET_RR_BELOW_MINIMUM,
    REASON_PROVISIONAL_TOP5_DEPTH_TELEMETRY_ONLY,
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
    RS_METRIC_NAME,
    SCORING_AUTHORITY_ROLE,
    ActiveExposureV2,
    OpportunityCandidateV2,
    OpportunityScoringPolicyV2,
    RegimeSnapshotV3Protocol,
    RegimeSnapshotV3View,
    compute_gamma_crowd,
    compute_rr_and_carry,
    compute_u_geom,
    conservative_funding_settlement_ceiling,
    count_utc_8h_funding_settlements,
    list_utc_8h_funding_settlements,
    score_opportunities_v2,
    validate_regime_snapshot_v3,
)
from quant_core.regime_router import SQUEEZE_OI_SHADOW_V1, SWEEP_RECLAIM_SHADOW_V1
from quant_core.strategy_candidates_v2 import (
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
from quant_core.strategy_contracts import HOUR_MS, MINUTE_MS, HorizonLane, StrategyContractError

REPO_ROOT = Path(__file__).resolve().parents[2]
QUANT_CORE_DIR = REPO_ROOT / "packages/quant_core/src/quant_core"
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

# 2026-12-05T00:00:00Z exact UTC epoch ms (divisible by 8h = 28_800_000 ms).
UTC_DAY_00Z_MS = 1_796_428_800_000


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


@dataclass(frozen=True, slots=True)
class _DuckTypedRegimeSnapshotV3:
    """Coherent duck-typed Track B RegimeSnapshotV3 fixture (no Track B import)."""

    schema_version: str
    state: _ExternalStateEnum
    state_code: str
    direction: _ExternalDirectionEnum
    reason_codes: tuple[str, ...]
    warmup_ok: bool
    er_1d: Decimal | None
    er_4h: Decimal | None
    vol_ratio_4h: Decimal | None
    shock_active: bool
    liquidity_heuristic_ok: bool | None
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
    direction: str = "UP",
    selected_score: Decimal = Decimal("0.80"),
    eligible_strategy_ids: tuple[str, ...] | None = None,
    liquidity_heuristic_ok: bool | None = True,
    vol_ratio_4h: Decimal | None = Decimal("1.05"),
) -> _DuckTypedRegimeSnapshotV3:
    state_enum = _ExternalStateEnum(state)
    dir_enum = _ExternalDirectionEnum(direction)
    state_code = REGIME_V3_STATE_CODES[state]

    if state in ("INSUFFICIENT_WARMUP", "UNKNOWN"):
        return _DuckTypedRegimeSnapshotV3(
            schema_version=REGIME_V3_EXPECTED_SCHEMA,
            state=state_enum,
            state_code=state_code,
            direction=_ExternalDirectionEnum.UNKNOWN,
            reason_codes=("INSUFFICIENT_1D_WARMUP_LT_64",) if state == "INSUFFICIENT_WARMUP" else ("UNKNOWN",),
            warmup_ok=False,
            er_1d=None,
            er_4h=None,
            vol_ratio_4h=None,
            shock_active=False,
            liquidity_heuristic_ok=liquidity_heuristic_ok,
            membership_scores=_zero_membership(),
            selected_membership_score=Decimal("0"),
            eligible_strategy_ids=(),
        )

    if state == "SHOCK_DISLOCATION":
        return _DuckTypedRegimeSnapshotV3(
            schema_version=REGIME_V3_EXPECTED_SCHEMA,
            state=state_enum,
            state_code=state_code,
            direction=_ExternalDirectionEnum.UNKNOWN,
            reason_codes=("SHOCK_4H_ACTIVE",),
            warmup_ok=True,
            er_1d=Decimal("0.40"),
            er_4h=Decimal("0.35"),
            vol_ratio_4h=Decimal("2.40"),
            shock_active=True,
            liquidity_heuristic_ok=liquidity_heuristic_ok,
            membership_scores=_zero_membership(),
            selected_membership_score=Decimal("0"),
            eligible_strategy_ids=(),
        )

    if state == "TRANSITION_OR_DRIFTING_RANGE":
        scores = {s: Decimal("0") for s in REGIME_V3_PRIMARY_STATES}
        scores["PURE_RANGE"] = Decimal("0.20")
        return _DuckTypedRegimeSnapshotV3(
            schema_version=REGIME_V3_EXPECTED_SCHEMA,
            state=state_enum,
            state_code=state_code,
            direction=dir_enum,
            reason_codes=("DRIFTING_RANGE",),
            warmup_ok=True,
            er_1d=Decimal("0.30"),
            er_4h=Decimal("0.42"),
            vol_ratio_4h=vol_ratio_4h or Decimal("1.00"),
            shock_active=False,
            liquidity_heuristic_ok=liquidity_heuristic_ok,
            membership_scores=MappingProxyType(scores),
            selected_membership_score=Decimal("0"),
            eligible_strategy_ids=(),
        )

    default_eligible = {
        "ALIGNED_TREND": (SIMPLE_DONCHIAN_ATR_BASELINE_V1, RH1_SWING_SHORT_48H_V1),
        "TREND_PULLBACK_CONTINUATION": (RH1_SWING_SHORT_48H_V1, SIMPLE_DONCHIAN_ATR_BASELINE_V1),
        "PURE_RANGE": (PURE_RANGE_SWEEP_12H_24H_V1,),
        "VOLATILITY_COMPRESSION_SQUEEZE": (PRICE_ONLY_SQUEEZE_48H_V1,),
    }[state]
    scores = {s: Decimal("0") for s in REGIME_V3_PRIMARY_STATES}
    scores[state] = selected_score
    actual_vol = Decimal("0.58") if state == "VOLATILITY_COMPRESSION_SQUEEZE" else (vol_ratio_4h or Decimal("1.05"))
    return _DuckTypedRegimeSnapshotV3(
        schema_version=REGIME_V3_EXPECTED_SCHEMA,
        state=state_enum,
        state_code=state_code,
        direction=dir_enum,
        reason_codes=(f"STATE_{state_code}",),
        warmup_ok=True,
        er_1d=Decimal("0.72"),
        er_4h=Decimal("0.68"),
        vol_ratio_4h=actual_vol,
        shock_active=False,
        liquidity_heuristic_ok=liquidity_heuristic_ok,
        membership_scores=MappingProxyType(scores),
        selected_membership_score=selected_score,
        eligible_strategy_ids=default_eligible if eligible_strategy_ids is None else eligible_strategy_ids,
    )


def _make_candidate(
    *,
    candidate_id: str = "cand-btc-1",
    symbol: str = "BTCUSDT",
    strategy_id: str = SIMPLE_DONCHIAN_ATR_BASELINE_V1,
    direction: str = "LONG",
    horizon_lane: HorizonLane = HorizonLane.SWING_MEDIUM,
    regime_snapshot: RegimeSnapshotV3Protocol | None = None,
    source_published_ms: int = UTC_DAY_00Z_MS + 60_000,
    entry_price: Decimal = Decimal("100"),
    stop_price: Decimal = Decimal("98"),
    target_price: Decimal = Decimal("106"),
    planned_hold_ms: int = 48 * HOUR_MS,
    planned_entry_ms: int | None = UTC_DAY_00Z_MS + 60_000,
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
        if isinstance(node, ast.Constant) and isinstance(node.value, float):
            raise AssertionError(f"Binary float literal {node.value!r} forbidden in {filename}:{node.lineno}")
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
# 2. Frozen RegimeSnapshotV3 Structural Protocol & M-03 Cross-Field Coherence
# ---------------------------------------------------------------------------


def test_regime_snapshot_v3_structural_protocol_accepts_coherent_duck_typed_fixtures() -> None:
    for state, direction in (
        ("ALIGNED_TREND", "UP"),
        ("TREND_PULLBACK_CONTINUATION", "DOWN"),
        ("PURE_RANGE", "NEUTRAL"),
        ("VOLATILITY_COMPRESSION_SQUEEZE", "NEUTRAL"),
        ("TRANSITION_OR_DRIFTING_RANGE", "UP"),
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
        # Canonical dict is strictly JSON-serializable without floats.
        encoded = json.dumps(view.to_canonical_dict(), sort_keys=True)
        assert state in encoded


def test_regime_snapshot_v3_fail_closed_rejects_contradictory_m03_states() -> None:
    valid_a = _make_regime_fixture("ALIGNED_TREND", direction="UP")

    # B-BLOCK-01 counterexample 1: warmup_ok=False with primary state / eligible strategies.
    bad_warmup = replace(valid_a, warmup_ok=False)
    with pytest.raises(StrategyContractError, match="WARMUP_FALSE_WITH_PRIMARY_STATE"):
        validate_regime_snapshot_v3(bad_warmup)

    # B-BLOCK-01 counterexample 2: INSUFFICIENT_WARMUP with nonempty eligible_strategy_ids.
    bad_insufficient = replace(
        _make_regime_fixture("INSUFFICIENT_WARMUP"),
        eligible_strategy_ids=(SIMPLE_DONCHIAN_ATR_BASELINE_V1,),
    )
    with pytest.raises(StrategyContractError, match="WARMUP_FALSE_WITH_ELIGIBLE_STRATEGIES"):
        validate_regime_snapshot_v3(bad_insufficient)

    # B-BLOCK-01 counterexample 3: selected_membership_score disagrees with membership_scores[state].
    bad_selected = replace(valid_a, selected_membership_score=Decimal("0.10"))
    with pytest.raises(StrategyContractError, match="INCONSISTENT_SELECTED_MEMBERSHIP_SCORE"):
        validate_regime_snapshot_v3(bad_selected)

    # B-BLOCK-01 counterexample 4: membership_scores_semantic forged as calibrated posterior.
    bad_semantic = replace(valid_a, membership_scores_semantic="CALIBRATED_POSTERIOR")
    with pytest.raises(StrategyContractError, match="INVALID_MEMBERSHIP_SCORES_SEMANTIC"):
        validate_regime_snapshot_v3(bad_semantic)

    # Counterexample 5: shock_active=True on non-shock state.
    bad_shock = replace(valid_a, shock_active=True)
    with pytest.raises(StrategyContractError, match="SHOCK_ACTIVE_WITH_NON_SHOCK_STATE"):
        validate_regime_snapshot_v3(bad_shock)

    # Counterexample 6: nonzero membership score for State E or F.
    bad_scores = dict(valid_a.membership_scores)
    bad_scores["SHOCK_DISLOCATION"] = Decimal("0.25")
    with pytest.raises(StrategyContractError, match="NONZERO_STATE_F_MEMBERSHIP_SCORE"):
        validate_regime_snapshot_v3(replace(valid_a, membership_scores=MappingProxyType(bad_scores)))

    # Counterexample 7: admitting state with empty eligible_strategy_ids.
    with pytest.raises(StrategyContractError, match="ADMITTING_STATE_MISSING_ELIGIBLE_STRATEGIES"):
        validate_regime_snapshot_v3(replace(valid_a, eligible_strategy_ids=()))

    # Counterexample 8: state_code mismatch.
    with pytest.raises(StrategyContractError, match="INVALID_REGIME_V3_STATE_CODE"):
        validate_regime_snapshot_v3(replace(valid_a, state_code="B"))


# ---------------------------------------------------------------------------
# 3. Exact Fixed UTC 8-Hour Funding Settlement Counting (No // 8h Truncation)
# ---------------------------------------------------------------------------


def test_exact_utc_8h_funding_settlement_counting_vs_naive_truncation() -> None:
    # 07:55Z -> 08:05Z (10m hold): crosses 08:00Z => 1 settlement (naive 10m // 8h == 0).
    start_0755 = UTC_DAY_00Z_MS + 7 * HOUR_MS + 55 * MINUTE_MS
    end_0805 = start_0755 + 10 * MINUTE_MS
    assert count_utc_8h_funding_settlements(start_0755, end_0805) == 1
    assert list_utc_8h_funding_settlements(start_0755, end_0805) == (UTC_DAY_00Z_MS + 8 * HOUR_MS,)

    # 07:55Z -> 16:55Z (9h hold): crosses 08:00Z and 16:00Z => 2 settlements (naive 9h // 8h == 1).
    end_1655 = start_0755 + 9 * HOUR_MS
    assert count_utc_8h_funding_settlements(start_0755, end_1655) == 2
    assert list_utc_8h_funding_settlements(start_0755, end_1655) == (
        UTC_DAY_00Z_MS + 8 * HOUR_MS,
        UTC_DAY_00Z_MS + 16 * HOUR_MS,
    )

    # 07:00Z -> 19:00Z (12h hold): crosses 08:00Z and 16:00Z => 2 settlements (naive 12h // 8h == 1).
    start_0700 = UTC_DAY_00Z_MS + 7 * HOUR_MS
    assert count_utc_8h_funding_settlements(start_0700, start_0700 + 12 * HOUR_MS) == 2

    # 00:05Z -> 07:55Z (7h50m strictly between 00Z and 08Z): 0 settlements.
    start_0005 = UTC_DAY_00Z_MS + 5 * MINUTE_MS
    assert count_utc_8h_funding_settlements(start_0005, start_0755) == 0
    assert list_utc_8h_funding_settlements(start_0005, start_0755) == ()

    # Exact boundary start 00:00Z -> 08:00Z: half-open (start, end] = 1; inclusive [start, end] = 2.
    assert count_utc_8h_funding_settlements(UTC_DAY_00Z_MS, UTC_DAY_00Z_MS + 8 * HOUR_MS) == 1
    assert (
        count_utc_8h_funding_settlements(
            UTC_DAY_00Z_MS,
            UTC_DAY_00Z_MS + 8 * HOUR_MS,
            include_start_boundary=True,
        )
        == 2
    )

    # Multi-day exact counts & conservative unanchored ceiling.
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
    # Identical 9h hold & adverse funding: 00:05Z crosses 1 boundary, 07:55Z crosses 2 boundaries.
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
# 4. Disjoint u_rr vs u_carry (Zero Double-Penalization of Adverse Funding)
# ---------------------------------------------------------------------------


def test_disjoint_u_rr_and_u_carry_never_double_penalize_adverse_funding() -> None:
    policy = OpportunityScoringPolicyV2()
    # LONG: positive funding_rate_8h is ADVERSE; negative is FAVORABLE.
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
        # u_carry MUST be identically 0 across all adverse rates (zero double-penalization).
        assert fav_bps == Decimal("0")
        assert u_carry == Decimal("0")
        if prev_rr is not None:
            assert rr_net < prev_rr
        prev_rr = rr_net

    # Neutral funding: zero adverse reserve, zero carry bonus.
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

    # Favorable funding for LONG (negative funding_rate_8h): u_rr invariant, u_carry increases.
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

    # SHORT symmetry: positive funding_rate_8h is FAVORABLE; negative is ADVERSE.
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
# 5. Hard Gates vs Bounded [0, 1] Soft Scores & Fixed-R / Eligibility Authority
# ---------------------------------------------------------------------------


def test_hard_gates_reject_independently_without_scoring_or_ranking() -> None:
    tick_ms = UTC_DAY_00Z_MS + 60_000
    cases = [
        (
            "warmup-fail",
            _make_candidate(
                candidate_id="warmup-fail",
                regime_snapshot=_make_regime_fixture("INSUFFICIENT_WARMUP"),
            ),
            REASON_REGIME_WARMUP_NOT_OK,
        ),
        (
            "shock-fail",
            _make_candidate(
                candidate_id="shock-fail",
                regime_snapshot=_make_regime_fixture("SHOCK_DISLOCATION"),
            ),
            REASON_REGIME_SHOCK_ACTIVE,
        ),
        (
            "state-e-fail",
            _make_candidate(
                candidate_id="state-e-fail",
                regime_snapshot=_make_regime_fixture("TRANSITION_OR_DRIFTING_RANGE", direction="UP"),
            ),
            REASON_REGIME_STATE_NOT_ADMITTING,
        ),
        (
            "ineligible-strategy",
            _make_candidate(
                candidate_id="ineligible-strategy",
                strategy_id=PURE_RANGE_SWEEP_12H_24H_V1,
                regime_snapshot=_make_regime_fixture("ALIGNED_TREND", direction="UP"),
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
                regime_snapshot=_make_regime_fixture("ALIGNED_TREND", direction="UP"),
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
        assert expected_reason in res.hard_gate_reasons
        assert res.composite_score is None
        assert res.rank is None
        assert res.fixed_r_authority_preserved is True
        assert res.sizing_override_allowed is False
        assert res.eligibility_override_allowed is False
        assert res.scoring_role == SCORING_AUTHORITY_ROLE
        assert res.adverse_funding_double_penalized is False


def test_provisional_liquidity_heuristic_false_is_telemetry_only_never_veto() -> None:
    tick_ms = UTC_DAY_00Z_MS + 60_000
    snap = _make_regime_fixture("ALIGNED_TREND", direction="UP", liquidity_heuristic_ok=False)
    cand = _make_candidate(candidate_id="heur-low-depth", regime_snapshot=snap)
    batch = score_opportunities_v2([cand], tick_ms=tick_ms)
    res = batch.results[0]
    assert res.admitted is True
    assert res.hard_gate_reasons == (REASON_ADMITTED,)
    assert REASON_PROVISIONAL_TOP5_DEPTH_TELEMETRY_ONLY in res.telemetry_reasons
    assert res.rank == 1


# ---------------------------------------------------------------------------
# 6. Reproducible u_geom, Volatility-Adjusted Cross-Sectional u_rs & gamma_crowd
# ---------------------------------------------------------------------------


def test_reproducible_u_geom_atr_scale_bands() -> None:
    policy = OpportunityScoringPolicyV2()
    # stop = 2.0 (1.333 ATR -> ideal 1.0), target = 6.0 (4.0 ATR -> ideal 1.0) => u_geom == 1.0
    ideal = compute_u_geom(
        entry_price=Decimal("100"),
        stop_price=Decimal("98"),
        target_price=Decimal("106"),
        direction="LONG",
        atr_4h=Decimal("1.5"),
        policy=policy,
    )
    assert ideal == Decimal("1")

    # Noise-tight stop (0.1 ATR -> g_stop=0) + micro-target (0.3 ATR -> g_target=0) => u_geom == 0
    noise = compute_u_geom(
        entry_price=Decimal("100"),
        stop_price=Decimal("99.85"),
        target_price=Decimal("100.45"),
        direction="LONG",
        atr_4h=Decimal("1.5"),
        policy=policy,
    )
    assert noise == Decimal("0")

    # Midpoint check: stop_atr = 0.625 => (0.625 - 0.25) / (1.0 - 0.25) = 0.5; target_atr = 3.0 => 1.0 -> avg 0.75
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
    tick_ms = UTC_DAY_00Z_MS + 60_000
    # Same raw 168h return (0.10), different realized vol: low-vol BTC has higher vol_adjusted_rs than ETH.
    btc = _make_candidate(
        candidate_id="btc-strong-rs",
        symbol="BTCUSDT",
        return_168h=Decimal("0.10"),
        realized_vol_168h=Decimal("0.02"),  # vol_adjusted_rs = +5.0
    )
    eth = _make_candidate(
        candidate_id="eth-mid-rs",
        symbol="ETHUSDT",
        return_168h=Decimal("0.10"),
        realized_vol_168h=Decimal("0.05"),  # vol_adjusted_rs = +2.0
    )
    sol = _make_candidate(
        candidate_id="sol-tie-rs",
        symbol="SOLUSDT",
        return_168h=Decimal("0.04"),
        realized_vol_168h=Decimal("0.02"),  # vol_adjusted_rs = +2.0 (ties ETH)
    )
    link = _make_candidate(
        candidate_id="link-weak-rs",
        symbol="LINKUSDT",
        return_168h=Decimal("-0.04"),
        realized_vol_168h=Decimal("0.04"),  # vol_adjusted_rs = -1.0
    )
    batch = score_opportunities_v2([btc, eth, sol, link], tick_ms=tick_ms)
    by_id = {r.candidate_id: r for r in batch.results}

    assert by_id["btc-strong-rs"].rs_metric_name == RS_METRIC_NAME
    assert by_id["btc-strong-rs"].rs_normalization_mode == "CROSS_SECTIONAL_PERCENTILE_VOL_ADJUSTED_RS"
    assert by_id["btc-strong-rs"].vol_adjusted_rs_raw == Decimal("5")
    assert by_id["btc-strong-rs"].sub_scores["u_rs"] == Decimal("1")
    # Midrank for tied pair at positions 1 and 2 out of 4 (denom=3): (1 + 0.5) / 3 = 0.5
    assert by_id["eth-mid-rs"].sub_scores["u_rs"] == Decimal("0.5")
    assert by_id["sol-tie-rs"].sub_scores["u_rs"] == Decimal("0.5")
    assert by_id["link-weak-rs"].sub_scores["u_rs"] == Decimal("0")

    # Single-peer tick uses explicit bounded single-peer mode.
    single = score_opportunities_v2([btc], tick_ms=tick_ms).results[0]
    assert single.rs_normalization_mode == "SINGLE_PEER_BOUNDED_VOL_ADJUSTED_RS"
    assert single.sub_scores["u_rs"] == Decimal("1")


def test_gamma_crowd_is_same_direction_cluster_crowding_not_correlation() -> None:
    policy = OpportunityScoringPolicyV2()
    exposures = (
        ActiveExposureV2(symbol="BTCUSDT", direction="LONG", cluster="MAJORS"),
        ActiveExposureV2(symbol="ETHUSDT", direction="LONG", cluster="MAJORS"),
        ActiveExposureV2(symbol="SOLUSDT", direction="SHORT", cluster="MAJORS"),  # opposite direction -> 0
        ActiveExposureV2(symbol="LINKUSDT", direction="LONG", cluster="ALT_DEFI"),  # different cluster -> 0
    )
    # BTC LONG: 1 same-symbol (+0.20) + 1 other same-cluster (+0.10) = 0.30
    penalty_btc = compute_gamma_crowd(
        symbol="BTCUSDT",
        direction="LONG",
        candidate_cluster="MAJORS",
        active_exposures=exposures,
        cluster_map=None,
        policy=policy,
    )
    assert penalty_btc == Decimal("0.30")

    # BTC SHORT: opposes BTC/ETH LONG, matches SOL SHORT in MAJORS (+0.10)
    penalty_short = compute_gamma_crowd(
        symbol="BTCUSDT",
        direction="SHORT",
        candidate_cluster="MAJORS",
        active_exposures=exposures,
        cluster_map=None,
        policy=policy,
    )
    assert penalty_short == Decimal("0.10")

    tick_ms = UTC_DAY_00Z_MS + 60_000
    cand = _make_candidate(candidate_id="btc-crowd-test", symbol="BTCUSDT", direction="LONG", cluster="MAJORS")
    unpenalized = score_opportunities_v2([cand], tick_ms=tick_ms, policy=policy).results[0]
    penalized = score_opportunities_v2(
        [cand],
        tick_ms=tick_ms,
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
# 7. Common-Intersection Peer Ranking (A_common) & Zero Silent Zero-Imputation
# ---------------------------------------------------------------------------


def test_common_intersection_a_common_and_zero_silent_zero_imputation() -> None:
    tick_ms = UTC_DAY_00Z_MS + 60_000
    # Peer A has full features; Peer B is missing return_168h AND funding_rate_8h.
    peer_a = _make_candidate(
        candidate_id="peer-a-complete",
        symbol="BTCUSDT",
        return_168h=Decimal("0.15"),
        realized_vol_168h=Decimal("0.05"),
        funding_rate_8h=Decimal("0.0005"),  # adverse funding
        atr_4h=Decimal("1.5"),
    )
    peer_b = _make_candidate(
        candidate_id="peer-b-missing",
        symbol="ETHUSDT",
        return_168h=None,
        realized_vol_168h=Decimal("0.05"),
        funding_rate_8h=None,  # missing funding with 6 settlements -> MUST NOT impute 0!
        atr_4h=Decimal("1.5"),
    )
    batch = score_opportunities_v2([peer_a, peer_b], tick_ms=tick_ms)
    by_id = {r.candidate_id: r for r in batch.results}

    # Peer B must report None (never 0) for u_rs, u_rr, u_carry and explicit missing_features.
    assert by_id["peer-b-missing"].sub_scores["u_rs"] is None
    assert by_id["peer-b-missing"].sub_scores["u_rr"] is None
    assert by_id["peer-b-missing"].sub_scores["u_carry"] is None
    assert "return_168h" in by_id["peer-b-missing"].missing_features
    assert "funding_rate_8h" in by_id["peer-b-missing"].missing_features

    # Batch A_common must intersect to ("u_regime", "u_geom") and renormalize weights to 1.
    assert batch.a_common == ("u_regime", "u_geom")
    assert set(batch.excluded_from_a_common) == {"u_rr", "u_rs", "u_carry"}
    assert sum(batch.effective_weights.values(), Decimal("0")) == Decimal("1")
    # Peer A and Peer B have identical u_regime (0.80) and u_geom (1.0) => identical base_score on A_common.
    assert by_id["peer-a-complete"].base_score == by_id["peer-b-missing"].base_score
    assert by_id["peer-a-complete"].rank_status == "RANKED_A_COMMON_INTERSECTION"
    assert by_id["peer-b-missing"].rank_status == "RANKED_A_COMMON_INTERSECTION"

    # Zero settlements + missing funding_rate_8h requires NO imputation (0 settlements occur).
    t_inside = UTC_DAY_00Z_MS + 1 * HOUR_MS
    peer_zero_settle = _make_candidate(
        candidate_id="peer-zero-settle",
        source_published_ms=t_inside,
        planned_entry_ms=t_inside,
        planned_hold_ms=4 * HOUR_MS,  # 01:00Z -> 05:00Z (0 boundaries)
        expiry_ms=t_inside + 2 * HOUR_MS,
        funding_rate_8h=None,
    )
    res_zero = score_opportunities_v2([peer_zero_settle], tick_ms=t_inside).results[0]
    assert res_zero.funding_settlement_count == 0
    assert res_zero.sub_scores["u_rr"] is not None
    assert res_zero.sub_scores["u_carry"] == Decimal("0")
    assert "funding_rate_8h" not in res_zero.missing_features


def test_permutation_invariance_of_opportunity_scoring_v2() -> None:
    tick_ms = UTC_DAY_00Z_MS + 60_000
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
        regime_snapshot=_make_regime_fixture("SHOCK_DISLOCATION"),
    )
    b_forward = score_opportunities_v2([c1, c2, c3], tick_ms=tick_ms)
    b_reverse = score_opportunities_v2([c3, c2, c1], tick_ms=tick_ms)
    assert b_forward.batch_sha256 == b_reverse.batch_sha256
    assert b_forward.to_canonical_dict() == b_reverse.to_canonical_dict()


# ---------------------------------------------------------------------------
# 8. flow_var Omitted by Default Unless >= 336 Finalized 5m Bars Supplied
# ---------------------------------------------------------------------------


def test_flow_var_omitted_by_default_and_requires_336_finalized_5m_bars() -> None:
    tick_ms = UTC_DAY_00Z_MS + 60_000
    # Default policy omits flow_var even when >= 336 bars and flow_var_z are provided.
    cand_336 = _make_candidate(
        candidate_id="flow-336",
        flow_var_z=Decimal("-2.5"),
        finalized_5m_bar_count=FLOW_VAR_MIN_FINALIZED_5M_BARS,
    )
    res_default = score_opportunities_v2([cand_336], tick_ms=tick_ms).results[0]
    assert res_default.sub_scores["u_flow_var"] is None
    assert "u_flow_var" not in res_default.a_common
    assert REASON_FLOW_VAR_OMITTED_BY_DEFAULT in res_default.telemetry_reasons

    # Opt-in policy with Plan A's 64-bar 5m input MUST omit flow_var (never zero-impute).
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
    batch_64 = score_opportunities_v2([cand_plan_a_64], tick_ms=tick_ms, policy=opt_in_policy)
    res_64 = batch_64.results[0]
    assert res_64.sub_scores["u_flow_var"] is None
    assert "u_flow_var" not in batch_64.a_common
    assert "u_flow_var" in batch_64.excluded_from_a_common
    assert "flow_var_5m_336bars" in res_64.missing_features
    assert REASON_FLOW_VAR_OMITTED_LT_336_5M_BARS in res_64.telemetry_reasons

    # Opt-in policy with >= 336 finalized 5m bars activates u_flow_var deterministically.
    batch_336 = score_opportunities_v2([cand_336], tick_ms=tick_ms, policy=opt_in_policy)
    res_336 = batch_336.results[0]
    assert res_336.sub_scores["u_flow_var"] == Decimal("0.75")  # (5 - (-2.5)) / 10 = 0.75
    assert "u_flow_var" in batch_336.a_common


# ---------------------------------------------------------------------------
# 9. Versioned Candidate Specifications & V2 <0.70 vs V3 <0.65 Distinction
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
        # Immutability checks.
        with pytest.raises(FrozenInstanceError):
            desc.version = "99"  # type: ignore[misc]
        with pytest.raises(TypeError):
            desc.regime_compatibility_v3["PURE_RANGE"] = Decimal("1")  # type: ignore[index]

    # Donchian 96h baseline.
    donchian = get_candidate_descriptor_v2(SIMPLE_DONCHIAN_ATR_BASELINE_V1)
    assert donchian == SIMPLE_DONCHIAN_ATR_BASELINE_DESCRIPTOR
    assert donchian.default_planned_hold_hours == 96
    assert donchian.funding_reserve_spec.conservative_settlement_ceiling == 12
    assert donchian.funding_reserve_spec.adverse_funding_floor_rate == Decimal("0.00010")

    # RH1 Swing Short 48h.
    rh1 = get_candidate_descriptor_v2(RH1_SWING_SHORT_48H_V1)
    assert rh1 == RH1_SWING_SHORT_48H_DESCRIPTOR
    assert rh1.default_planned_hold_hours == 48
    assert rh1.funding_reserve_spec.conservative_settlement_ceiling == 6
    assert rh1.regime_compatibility_v3["TREND_PULLBACK_CONTINUATION"] == Decimal("1")

    # PURE_RANGE Sweep 12h/24h.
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

    # Price-only Squeeze 48h: distinct from Squeeze-OI and preserves V2 <0.70 vs V3 <0.65.
    squeeze = get_candidate_descriptor_v2(PRICE_ONLY_SQUEEZE_48H_V1)
    assert squeeze == PRICE_ONLY_SQUEEZE_48H_DESCRIPTOR
    assert squeeze.requires_oi is False
    assert SQUEEZE_OI_SHADOW_V1 in squeeze.distinct_from_strategy_ids
    assert squeeze.strategy_id != SQUEEZE_OI_SHADOW_V1
    assert squeeze.compatible_v3_states == ("VOLATILITY_COMPRESSION_SQUEEZE",)
    assert squeeze.compression_threshold_v3 == V3_COMPRESSION_THRESHOLD == Decimal("0.65")
    assert squeeze.compression_threshold_v2_reference == V2_VOLATILITY_LOW_THRESHOLD == Decimal("0.70")
    assert squeeze.compression_semantics_note == COMPRESSION_SEMANTICS_V3

    # V2 <0.70 vs V3 <0.65 gap classification helper.
    assert classify_compression_v2_v3_distinction(Decimal("0.64")) == "COMPRESSED_BOTH_V2_AND_V3"
    assert (
        classify_compression_v2_v3_distinction(Decimal("0.67"))
        == "V2_LOW_ONLY_GAP_0_65_TO_0_70_NOT_V3_COMPRESSED"
    )
    assert classify_compression_v2_v3_distinction(Decimal("0.70")) == "NOT_COMPRESSED_V2_OR_V3"

    # Reject forging calibrated win probability semantic on descriptor.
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
    assert (
        compatible_candidates_for_regime_v3(_make_regime_fixture("TRANSITION_OR_DRIFTING_RANGE", direction="UP"))
        == ()
    )

    state_b_matches = compatible_candidates_for_regime_v3(
        _make_regime_fixture("TREND_PULLBACK_CONTINUATION", direction="UP")
    )
    assert [desc.strategy_id for desc, _ in state_b_matches] == [
        RH1_SWING_SHORT_48H_V1,
        SIMPLE_DONCHIAN_ATR_BASELINE_V1,
    ]

    state_c_matches = compatible_candidates_for_regime_v3(_make_regime_fixture("PURE_RANGE", direction="NEUTRAL"))
    assert [desc.strategy_id for desc, _ in state_c_matches] == [PURE_RANGE_SWEEP_12H_24H_V1]

    state_d_matches = compatible_candidates_for_regime_v3(
        _make_regime_fixture("VOLATILITY_COMPRESSION_SQUEEZE", direction="NEUTRAL")
    )
    assert [desc.strategy_id for desc, _ in state_d_matches] == [
        PRICE_ONLY_SQUEEZE_48H_V1,
        SIMPLE_DONCHIAN_ATR_BASELINE_V1,
    ]

    manifest = candidate_pool_manifest_v2()
    assert manifest["candidate_count"] == 4
    assert manifest["compatibility_semantic"] == COMPATIBILITY_SEMANTIC_TAG
    assert manifest["default_production_allocation_unchanged"] is True
    assert len(manifest["manifest_sha256"]) == 64
    json.dumps(manifest, sort_keys=True)


# ---------------------------------------------------------------------------
# 10. Opt-In Deterministic Portfolio Conflict Specifications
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
    # Default policy has enabled=False: zero allocation changes, read-only conflict flags reported.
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

    # Verify exact UTC 8h funding reserve counts attached to decisions (07:00Z + 12h = 2 boundaries).
    by_id = {d.candidate_id: d for d in res.decisions}
    assert by_id["btc-short-sweep"].funding_settlement_count == 2
    assert by_id["btc-short-sweep"].funding_settlement_method == "EXACT_UTC_8H_BOUNDARIES"
    assert by_id["btc-long-donchian"].funding_settlement_count == 12


def test_portfolio_conflict_spec_opt_in_exclusivity_tie_break_and_opposing_exposure() -> None:
    policy = PortfolioConflictPolicyV2(enabled=True)
    # Exact tie on composite_score for BTCUSDT: priority_tie_break_order picks DONCHIAN over RH1.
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
    # ETHUSDT has an active LONG exposure; higher-scored SHORT opposes it and is suppressed,
    # allowing aligned lower-scored LONG to be selected.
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
    # Strictly permutation-invariant.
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
    # Unanchored candidates use conservative ceiling schedule (never // 8h truncation).
    assert by_id["eth-short-opposing"].funding_settlement_count == 2
    assert by_id["eth-short-opposing"].funding_settlement_method == "CONSERVATIVE_CEILING_8H_UTC"


def test_empty_a_common_fails_closed_without_zero_imputation() -> None:
    tick_ms = UTC_DAY_00Z_MS + 60_000
    # Policy weights only u_geom and u_rs; Peer A misses u_rs, Peer B misses u_geom => A_common is empty.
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
    batch = score_opportunities_v2([peer_a, peer_b], tick_ms=tick_ms, policy=policy)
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
    tick_ms = UTC_DAY_00Z_MS + 60_000
    valid = score_opportunities_v2([_make_candidate()], tick_ms=tick_ms).results[0]

    with pytest.raises(StrategyContractError, match="REJECTED_CANDIDATE_MUST_NOT_BE_SCORED_OR_RANKED"):
        replace(valid, admitted=False, hard_gate_reasons=(REASON_SOURCE_STALE,))
    with pytest.raises(StrategyContractError, match="DOUBLE_PENALIZED_FUNDING_FORBIDDEN"):
        replace(valid, adverse_funding_double_penalized=True)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="FIXED_R_AUTHORITY_VIOLATION"):
        replace(valid, fixed_r_authority_preserved=False)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="SIZING_OVERRIDE_FORBIDDEN"):
        replace(valid, sizing_override_allowed=True)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="ELIGIBILITY_OVERRIDE_FORBIDDEN"):
        replace(valid, eligibility_override_allowed=True)  # type: ignore[arg-type]
