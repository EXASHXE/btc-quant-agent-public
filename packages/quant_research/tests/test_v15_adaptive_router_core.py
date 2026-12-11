"""Deterministic offline tests for Adaptive Router V3-Core (PKG-V15-ADAPTIVE-ROUTER-CORE-20261205).

Zero empirical data access, zero network calls, strictly synthetic causal bars.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import FrozenInstanceError, dataclass, replace
from decimal import Decimal
from pathlib import Path

import pytest
from quant_research.strategy_lab.regime_router import (
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TREND_PULLBACK_SHADOW_V1,
)
from quant_research.strategy_lab.regime_router_v2 import (
    SWING_MEDIUM_TREND_V1,
    SWING_SHORT_TREND_V1,
    Direction,
    Liquidity,
    RegimeRouterV2,
    Structure,
    Volatility,
)
from quant_research.strategy_lab.regime_router_v3 import (
    COMPRESSION_SEMANTICS,
    COMPRESSION_VOL_RATIO_MAX,
    MEMBERSHIP_SCORES_SEMANTIC,
    PRIMARY_STATES_V3,
    PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL,
    REASON_BYPASSED_NO_HISTORICAL_L2,
    REASON_DRIFTING_RANGE,
    REASON_HIGH_VOL_EXCLUSION,
    REASON_INSUFFICIENT_1D_WARMUP_LT_64,
    REASON_INSUFFICIENT_4H_WARMUP_LT_64,
    REASON_LOCAL_BREAKOUT_IN_MACRO_RANGE,
    REASON_OPPOSING_TREND,
    REASON_PROVISIONAL_DEPTH_HEURISTIC,
    REASON_SHOCK_1D_ACTIVE,
    REASON_SHOCK_1D_COOLDOWN,
    REASON_SHOCK_1D_COOLDOWN_AFTERSHOCK,
    REASON_SHOCK_4H_ACTIVE,
    REASON_SHOCK_4H_COOLDOWN,
    REASON_SHOCK_4H_COOLDOWN_AFTERSHOCK,
    REASON_UNCONFIRMED_TRANSITION,
    REASON_V3_COMPRESSION_COIL,
    REASON_V3_COMPRESSION_RELEASE,
    SCHEMA_VERSION,
    SHOCK_FINITE_WINDOW_BARS,
    WARMUP_V3,
    LiquidityModeV3,
    RegimeRouterV3,
    RegimeSnapshotV3,
    RegimeStateV3,
    VolStateV3,
    _compute_single_pass_steps,
    compare_v2_v3,
)

from quant_core.market_context.primitives import atr14_series, ema
from quant_core.rolling_cache import RETENTION_OPENS
from quant_core.strategy_contracts import (
    FRAME_WIDTH_MS,
    StrategyContractError,
    StrategyEvaluationInput,
    canonical_sha256,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
ROUTER_V3_PATH = REPO_ROOT / "packages/quant_research/src/quant_research/strategy_lab/regime_router_v3.py"
STDLIB_TOP_LEVEL = frozenset(sys.stdlib_module_names) | frozenset({"__future__"})

SYMBOL = "BTCUSDT"
TICK = 1_735_689_600_000  # 2025-01-01T00:00:00Z (aligned to both 1D and 4H)
DAY_MS = FRAME_WIDTH_MS["1d"]
H4_MS = FRAME_WIDTH_MS["4h"]
SHA = "a" * 64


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
    volume: Decimal | str = "50",
    available_ms: int | None = None,
    finalized: bool = True,
    symbol: str = SYMBOL,
) -> _SynthBar:
    width = FRAME_WIDTH_MS[frame]
    return _SynthBar(
        symbol=symbol,
        frame=frame,
        open_ms=close_ms - width,
        close_ms=close_ms,
        available_ms=close_ms if available_ms is None else available_ms,
        open=Decimal(opened),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=Decimal(volume),
        finalized=finalized,
    )


def _book(
    cycle_ms: int,
    *,
    bid: str = "99.99",
    ask: str = "100.01",
    qty: str = "20",  # ~$2,000 per side (> $1,000 provisional floor)
    ask_qty: str | None = None,
) -> dict:
    aq = qty if ask_qty is None else ask_qty
    times = {"source_event_ms": cycle_ms - 2, "received_venue_upper_ms": cycle_ms - 1}
    return {
        "quote": {
            **times,
            "values": {"bidPrice": bid, "askPrice": ask, "bidQty": qty, "askQty": aq},
        },
        "depth": {
            **times,
            "values": {
                "bids": ((bid, qty),),
                "asks": ((ask, aq),),
                "event_ms": cycle_ms - 1,
            },
        },
    }


def _series_trend(
    frame: str,
    *,
    count: int = WARMUP_V3,
    direction: int = 1,
    step: Decimal = Decimal("0.50"),
    half_range: Decimal = Decimal("1.00"),
    tail_half_range: Decimal | None = None,
    tail_start: int = 44,
    end_ms: int = TICK,
) -> tuple[_SynthBar, ...]:
    """Monotonic directional series: ER=1.0, strong EMA10-EMA20 spread and displacement."""
    width = FRAME_WIDTH_MS[frame]
    aligned_end = end_ms // width * width
    rows: list[_SynthBar] = []
    for i in range(count):
        close = Decimal("100") + Decimal(direction) * Decimal(i) * step
        opened = close - Decimal(direction) * (step / Decimal("2"))
        hr = tail_half_range if (tail_half_range is not None and i >= tail_start) else half_range
        high = max(opened, close) + hr
        low = min(opened, close) - hr
        close_ms = aligned_end - (count - 1 - i) * width
        rows.append(_make_bar(frame, close_ms, opened=opened, high=high, low=low, close=close))
    return tuple(rows)


def _series_pure_range(
    frame: str,
    *,
    count: int = WARMUP_V3,
    base: Decimal = Decimal("100"),
    half_range: Decimal = Decimal("1.00"),
    tail_half_range: Decimal | None = None,
    tail_start: int = 44,
    end_ms: int = TICK,
) -> tuple[_SynthBar, ...]:
    """Oscillating zero-drift series: NEUTRAL direction and RANGE structure."""
    width = FRAME_WIDTH_MS[frame]
    aligned_end = end_ms // width * width
    rows: list[_SynthBar] = []
    for i in range(count):
        offset = Decimal("0.05") if i % 2 == 0 else Decimal("-0.05")
        close = base + offset
        opened = base - offset
        hr = tail_half_range if (tail_half_range is not None and i >= tail_start) else half_range
        high = max(opened, close) + hr
        low = min(opened, close) - hr
        close_ms = aligned_end - (count - 1 - i) * width
        rows.append(_make_bar(frame, close_ms, opened=opened, high=high, low=low, close=close))
    return tuple(rows)


def _series_drifting_range(
    frame: str,
    *,
    count: int = WARMUP_V3,
    direction: int = 1,
    end_ms: int = TICK,
) -> tuple[_SynthBar, ...]:
    """Directional sawtooth: EMA spread > 0.10*ATR and displacement > 0.50*ATR,
    but zigzag path keeps Kaufman ER strictly < 0.55 -> (Direction.UP/DOWN, Structure.RANGE).
    """
    width = FRAME_WIDTH_MS[frame]
    aligned_end = end_ms // width * width
    # Repeating (+2.0, -1.0) per 2 bars -> net +3.0 over 6 bars, path = 9.0 -> ER = 1/3 < 0.55!
    # Meanwhile average close rises by +0.5/bar so EMA10 - EMA20 > 2.5 >> 0.10*ATR and disp = 3.0 >> 0.50*ATR.
    closes: list[Decimal] = [Decimal("100")]
    for i in range(1, count):
        delta = Decimal("2.0") if i % 2 == 1 else Decimal("-1.0")
        closes.append(closes[-1] + Decimal(direction) * delta)
    rows: list[_SynthBar] = []
    for i, close in enumerate(closes):
        opened = closes[i - 1] if i > 0 else close
        high = max(opened, close) + Decimal("0.30")
        low = min(opened, close) - Decimal("0.30")
        close_ms = aligned_end - (count - 1 - i) * width
        rows.append(_make_bar(frame, close_ms, opened=opened, high=high, low=low, close=close))
    return tuple(rows)


def _eval_input(
    bars_1d: tuple[_SynthBar, ...],
    bars_4h: tuple[_SynthBar, ...],
    *,
    cycle_ms: int = TICK,
    bar_cutoff_ms: int | None = None,
    context: dict | None = None,
) -> StrategyEvaluationInput:
    return StrategyEvaluationInput(
        generation_id=SHA,
        cycle_ms=cycle_ms,
        bar_cutoff_ms=cycle_ms if bar_cutoff_ms is None else bar_cutoff_ms,
        symbol=SYMBOL,
        evidence_lane="SYNTHETIC_QA_ONLY",
        source_origin="FIXTURE",
        source_publication_sha256=SHA,
        bars={"1d": bars_1d, "4h": bars_4h},
        funding=(),
        oi=(),
        context=_book(cycle_ms) if context is None else context,
    )


def test_purity_zero_third_party_zero_io_and_no_allow_high_vol_swing():
    """Enforce pure-stdlib + quant_core only, zero I/O/clock, zero float, no allow_high_vol_swing."""
    source = ROUTER_V3_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(ROUTER_V3_PATH))

    forbidden_stdlib = {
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
    }
    imported_top: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_top.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and (node.level == 0 and node.module):
            imported_top.add(node.module.split(".")[0])
        assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), (
            f"Binary float literal forbidden in regime_router_v3.py: {node.value!r}"
        )

    assert imported_top <= (STDLIB_TOP_LEVEL | {"quant_core"}), f"Non-stdlib top-level imports: {imported_top - STDLIB_TOP_LEVEL}"
    assert not (imported_top & forbidden_stdlib), f"Forbidden I/O/clock imports: {imported_top & forbidden_stdlib}"

    router = RegimeRouterV3()
    assert not hasattr(RegimeRouterV3, "allow_high_vol_swing")
    assert not hasattr(router, "allow_high_vol_swing")
    with pytest.raises(TypeError):
        RegimeRouterV3(allow_high_vol_swing=True)  # type: ignore[call-arg]


def test_frozen_regime_snapshot_v3_contract_and_immutability():
    """Verify M-03 frozen RegimeSnapshotV3 fields, immutability, and float-free canonical dict."""
    inputs = _eval_input(_series_trend("1d", direction=1), _series_trend("4h", direction=1))
    snap = RegimeRouterV3().route(inputs)

    assert isinstance(snap, RegimeSnapshotV3)
    assert snap.schema_version == SCHEMA_VERSION == "QUANT_REGIME_ROUTER_V3_CORE"
    assert snap.state == RegimeStateV3.ALIGNED_TREND
    assert snap.state_code == "A"
    assert snap.warmup_ok is True
    assert isinstance(snap.reason_codes, tuple) and snap.reason_codes
    assert isinstance(snap.er_1d, Decimal) and Decimal(0) <= snap.er_1d <= Decimal(1)
    assert isinstance(snap.er_4h, Decimal) and Decimal(0) <= snap.er_4h <= Decimal(1)
    assert isinstance(snap.vol_ratio_4h, Decimal) and snap.vol_ratio_4h > 0
    assert snap.shock_active is False
    assert snap.liquidity_heuristic_ok is True
    assert snap.membership_scores_semantic == MEMBERSHIP_SCORES_SEMANTIC
    assert snap.compression_semantics == COMPRESSION_SEMANTICS
    assert set(snap.membership_scores.keys()) == {s.value for s in PRIMARY_STATES_V3}

    with pytest.raises(FrozenInstanceError):
        snap.warmup_ok = False  # type: ignore[misc]
    with pytest.raises(TypeError):
        snap.membership_scores["ALIGNED_TREND"] = Decimal("0.5")  # type: ignore[index]

    canonical = snap.to_canonical_dict()
    assert canonical["schema_version"] == "QUANT_REGIME_ROUTER_V3_CORE"
    digest_1 = canonical_sha256(canonical)
    digest_2 = canonical_sha256(RegimeRouterV3().route(inputs).to_canonical_dict())
    assert digest_1 == digest_2

    # Reject binary float in contract construction.
    with pytest.raises(StrategyContractError, match="INVALID_DECIMAL"):
        RegimeSnapshotV3(
            state=RegimeStateV3.PURE_RANGE,
            reason_codes=("TEST",),
            warmup_ok=True,
            er_1d=0.5,  # type: ignore[arg-type]
            er_4h=Decimal("0.1"),
            vol_ratio_4h=Decimal("1.0"),
            shock_active=False,
            liquidity_heuristic_ok=True,
            membership_scores=snap.membership_scores,
        )


def test_m02_fail_closed_live_cache_warmup_guard():
    """rolling_cache.py retains 1d=64 (==WARMUP_V3); sub-64 1D caches still fail closed cleanly."""
    assert RETENTION_OPENS["1d"] == 64 == WARMUP_V3
    assert RETENTION_OPENS["4h"] == 90 >= WARMUP_V3

    bars_1d_live_cache = _series_trend("1d", count=RETENTION_OPENS["1d"], direction=1)
    bars_4h_live_cache = _series_trend("4h", count=RETENTION_OPENS["4h"], direction=1)
    snap_live = RegimeRouterV3().route(_eval_input(bars_1d_live_cache, bars_4h_live_cache))
    assert snap_live.warmup_ok is True
    assert snap_live.state != RegimeStateV3.INSUFFICIENT_WARMUP

    bars_1d_legacy_short = _series_trend("1d", count=45, direction=1)
    snap = RegimeRouterV3().route(_eval_input(bars_1d_legacy_short, bars_4h_live_cache))

    assert snap.warmup_ok is False
    assert snap.state == RegimeStateV3.INSUFFICIENT_WARMUP
    assert snap.state == "INSUFFICIENT_WARMUP"
    assert snap.state_code == "INSUFFICIENT_WARMUP"
    assert REASON_INSUFFICIENT_1D_WARMUP_LT_64 in snap.reason_codes
    assert REASON_INSUFFICIENT_4H_WARMUP_LT_64 not in snap.reason_codes
    assert snap.er_1d is None and snap.er_4h is None and snap.vol_ratio_4h is None
    assert snap.shock_active is False
    assert snap.eligible_strategy_ids == ()
    assert all(score == Decimal(0) for score in snap.membership_scores.values())

    # Exact 63-bar off-by-one boundaries on 1D and 4H.
    snap_63_1d = RegimeRouterV3().route(
        _eval_input(_series_trend("1d", count=63), _series_trend("4h", count=64))
    )
    assert snap_63_1d.state == RegimeStateV3.INSUFFICIENT_WARMUP
    assert REASON_INSUFFICIENT_1D_WARMUP_LT_64 in snap_63_1d.reason_codes

    snap_63_4h = RegimeRouterV3().route(
        _eval_input(_series_trend("1d", count=64), _series_trend("4h", count=63))
    )
    assert snap_63_4h.state == RegimeStateV3.INSUFFICIENT_WARMUP
    assert REASON_INSUFFICIENT_4H_WARMUP_LT_64 in snap_63_4h.reason_codes

    snap_both_short = RegimeRouterV3().route(
        _eval_input(_series_trend("1d", count=30), _series_trend("4h", count=30))
    )
    assert snap_both_short.state == RegimeStateV3.INSUFFICIENT_WARMUP
    assert REASON_INSUFFICIENT_1D_WARMUP_LT_64 in snap_both_short.reason_codes
    assert REASON_INSUFFICIENT_4H_WARMUP_LT_64 in snap_both_short.reason_codes


def test_single_pass_64_bar_causal_prefix_parity():
    """Single-pass indicators over bars[0..63] match prefix-truncated causal math bit-for-bit."""
    bars = _series_drifting_range("4h", count=WARMUP_V3, direction=1)
    steps = _compute_single_pass_steps(bars, "4h")
    assert len(steps) == 9
    assert tuple(s.bar_index for s in steps) == tuple(range(55, 64))

    for step in steps:
        b = step.bar_index
        prefix = bars[: b + 1]
        closes = tuple(row.close for row in prefix)
        atr_p = atr14_series(prefix)
        fast_p = ema(closes, 10)
        slow_p = ema(closes, 20)

        assert step.a_prev == atr_p[-2]
        assert step.a_typ == sum(atr_p[b - 55 : b - 23], Decimal(0)) / Decimal(32)
        assert step.vol_ratio == sum(atr_p[-4:], Decimal(0)) / (Decimal(4) * step.a_typ)
        assert step.ema_spread == (fast_p[-1] - slow_p[-1]) / atr_p[-2]
        assert step.slow_slope == (slow_p[-1] - slow_p[-4]) / atr_p[-2]
        assert step.displacement == (closes[-1] - closes[-7]) / atr_p[-2]

    # Mutating bar 63 must not alter any step b < 63 (strict zero lookahead).
    mutated = (*bars[:-1], replace(bars[-1], high=Decimal("500"), close=Decimal("490")))
    mutated_steps = _compute_single_pass_steps(mutated, "4h")
    assert mutated_steps[:-1] == steps[:-1]


@pytest.mark.parametrize(("direction_sign", "expected_dir"), ((1, Direction.UP), (-1, Direction.DOWN)))
def test_state_a_aligned_trend_up_and_down(direction_sign: int, expected_dir: Direction):
    inputs = _eval_input(
        _series_trend("1d", direction=direction_sign),
        _series_trend("4h", direction=direction_sign),
    )
    snap = RegimeRouterV3().route(inputs)
    assert snap.state == RegimeStateV3.ALIGNED_TREND
    assert snap.state_code == "A"
    assert snap.direction == expected_dir
    assert snap.vol_state_4h == VolStateV3.NORMAL
    assert snap.eligible_strategy_ids == (
        TREND_PULLBACK_SHADOW_V1,
        SWING_SHORT_TREND_V1,
        SWING_MEDIUM_TREND_V1,
    )
    assert "B2_TREND_SETUP_V1" not in snap.eligible_strategy_ids
    assert snap.selected_membership_score > Decimal("0.5")


@pytest.mark.parametrize(("direction_sign", "expected_dir"), ((1, Direction.UP), (-1, Direction.DOWN)))
def test_state_b_trend_pullback_continuation_requires_neutral_4h_range(
    direction_sign: int, expected_dir: Direction
):
    """State B admits macro 1D trend + strictly NEUTRAL 4H range; zero SWEEP_RECLAIM leak."""
    inputs = _eval_input(
        _series_trend("1d", direction=direction_sign),
        _series_pure_range("4h"),
    )
    snap = RegimeRouterV3().route(inputs)
    assert snap.state == RegimeStateV3.TREND_PULLBACK_CONTINUATION
    assert snap.state_code == "B"
    assert snap.direction == expected_dir
    assert snap.direction_1d == expected_dir
    assert snap.direction_4h == Direction.NEUTRAL
    assert snap.structure_1d == Structure.TREND
    assert snap.structure_4h == Structure.RANGE
    assert snap.eligible_strategy_ids == (
        TREND_PULLBACK_SHADOW_V1,
        SWING_SHORT_TREND_V1,
        SWING_MEDIUM_TREND_V1,
    )
    assert SWEEP_RECLAIM_SHADOW_V1 not in snap.eligible_strategy_ids
    assert snap.selected_membership_score >= Decimal("0.20")


def test_state_b_vs_drifting_range_state_e_overlap_resolved():
    """Sol Amendment #2: (1D TREND/UP, 4H RANGE/UP) maps deterministically to State E (DRIFTING_RANGE), never B."""
    bars_1d_up = _series_trend("1d", direction=1)
    bars_4h_drift_up = _series_drifting_range("4h", direction=1)

    snap_4h_drift = RegimeRouterV3().route(_eval_input(bars_1d_up, bars_4h_drift_up))
    assert snap_4h_drift.direction_1d == Direction.UP
    assert snap_4h_drift.structure_1d == Structure.TREND
    assert snap_4h_drift.direction_4h == Direction.UP
    assert snap_4h_drift.structure_4h == Structure.RANGE
    assert snap_4h_drift.er_4h is not None and snap_4h_drift.er_4h < Decimal("0.55")
    assert snap_4h_drift.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE
    assert snap_4h_drift.state_code == "E"
    assert REASON_DRIFTING_RANGE in snap_4h_drift.reason_codes
    assert snap_4h_drift.eligible_strategy_ids == ()
    assert snap_4h_drift.selected_membership_score == Decimal(0)

    # Also verify macro drifting range (1D RANGE/UP, 4H RANGE/NEUTRAL) maps to E, never C.
    bars_1d_drift_up = _series_drifting_range("1d", direction=1)
    bars_4h_pure = _series_pure_range("4h")
    snap_1d_drift = RegimeRouterV3().route(_eval_input(bars_1d_drift_up, bars_4h_pure))
    assert snap_1d_drift.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE
    assert REASON_DRIFTING_RANGE in snap_1d_drift.reason_codes
    assert snap_1d_drift.eligible_strategy_ids == ()


def test_state_c_strict_a3_pure_range():
    """State C requires both 1D and 4H confirmed (NEUTRAL, RANGE) and NORMAL volatility."""
    inputs = _eval_input(_series_pure_range("1d"), _series_pure_range("4h"))
    snap = RegimeRouterV3().route(inputs)
    assert snap.state == RegimeStateV3.PURE_RANGE
    assert snap.state_code == "C"
    assert snap.direction == Direction.NEUTRAL
    assert snap.eligible_strategy_ids == (SWEEP_RECLAIM_SHADOW_V1,)
    assert snap.selected_membership_score > Decimal("0.5")


def test_state_d_unified_compression_lt_065_vs_v2_070_and_release_bar():
    """Verify V3-Core compression <0.65 (distinct from V2 <0.70) and 1-bar release preservation."""
    bars_1d = _series_pure_range("1d")

    # 1) Gap band: vol_ratio_4h strictly between 0.65 and 0.70 -> V2 LOW, V3 NORMAL.
    bars_4h_gap = _series_pure_range(
        "4h", half_range=Decimal("1.00"), tail_half_range=Decimal("0.25"), tail_start=54
    )
    inputs_gap = _eval_input(bars_1d, bars_4h_gap)
    v2_gap = RegimeRouterV2().route(inputs_gap)
    v3_gap = RegimeRouterV3().route(inputs_gap)
    assert v3_gap.vol_ratio_4h is not None
    assert COMPRESSION_VOL_RATIO_MAX <= v3_gap.vol_ratio_4h < Decimal("0.70")
    assert v2_gap.state.volatility == Volatility.LOW
    assert v3_gap.vol_state_4h == VolStateV3.NORMAL
    assert v3_gap.state == RegimeStateV3.PURE_RANGE
    comp_gap = compare_v2_v3(inputs_gap)
    assert "COMPRESSION_THRESHOLD_GAP_0_65_VS_0_70" in comp_gap.divergence_codes

    # 2) Unified compression coil: vol_ratio_4h < 0.65 for 2 closes, no box break -> State D.
    bars_4h_coil = _series_pure_range(
        "4h", half_range=Decimal("1.00"), tail_half_range=Decimal("0.40"), tail_start=44
    )
    snap_coil = RegimeRouterV3().route(_eval_input(bars_1d, bars_4h_coil))
    assert snap_coil.vol_ratio_4h is not None and snap_coil.vol_ratio_4h < COMPRESSION_VOL_RATIO_MAX
    assert snap_coil.state == RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE
    assert snap_coil.state_code == "D"
    assert snap_coil.vol_state_4h == VolStateV3.LOW_COMP
    assert snap_coil.compression_active is True
    assert snap_coil.comp_release_bar is False
    assert REASON_V3_COMPRESSION_COIL in snap_coil.reason_codes
    assert snap_coil.eligible_strategy_ids == (SQUEEZE_OI_SHADOW_V1,)
    assert snap_coil.selected_membership_score >= Decimal("0.20")

    # 3) 1-bar post-compression release: b=62 was LOW_COMP, b=63 breaks 4-bar box without shock.
    last = bars_4h_coil[-1]
    release_bar = replace(
        last,
        open=Decimal("100.10"),
        high=Decimal("101.20"),
        low=Decimal("100.05"),
        close=Decimal("101.10"),
    )
    bars_4h_release = (*bars_4h_coil[:-1], release_bar)
    snap_rel = RegimeRouterV3().route(_eval_input(bars_1d, bars_4h_release))
    assert snap_rel.state == RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE
    assert snap_rel.vol_state_4h == VolStateV3.RELEASE
    assert snap_rel.comp_release_bar is True
    assert snap_rel.compression_active is False
    assert REASON_V3_COMPRESSION_RELEASE in snap_rel.reason_codes
    assert snap_rel.eligible_strategy_ids == (SQUEEZE_OI_SHADOW_V1,)

    # 4) Next bar after release does NOT stay in RELEASE (strictly 1-bar release).
    next_tick = TICK + H4_MS
    next_bar = _make_bar(
        "4h",
        next_tick,
        opened="101.10",
        high="101.30",
        low="100.90",
        close="101.15",
    )
    bars_4h_after = (*bars_4h_release[1:], next_bar)
    snap_after = RegimeRouterV3().route(_eval_input(bars_1d, bars_4h_after, cycle_ms=next_tick))
    assert snap_after.comp_release_bar is False

    # 5) Opposing 1D/4H trends during compression map to E (OPPOSING_TREND), never D.
    bars_4h_comp_down = _series_trend(
        "4h", direction=-1, step=Decimal("0.40"), half_range=Decimal("1.00"),
        tail_half_range=Decimal("0.10"), tail_start=44,
    )
    snap_opp_comp = RegimeRouterV3().route(_eval_input(_series_trend("1d", direction=1), bars_4h_comp_down))
    assert snap_opp_comp.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE
    assert REASON_OPPOSING_TREND in snap_opp_comp.reason_codes


def test_state_e_opposing_local_breakout_high_vol_and_unconfirmed():
    """Verify all State E diagnostic sub-reasons and permanent HIGH vol exclusion."""
    router = RegimeRouterV3()

    # Opposing trend: 1D UP vs 4H DOWN.
    snap_opp = router.route(_eval_input(_series_trend("1d", direction=1), _series_trend("4h", direction=-1)))
    assert snap_opp.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE
    assert REASON_OPPOSING_TREND in snap_opp.reason_codes
    assert snap_opp.eligible_strategy_ids == ()

    # Local breakout in macro range: 1D PURE_RANGE, 4H TREND UP.
    snap_loc = router.route(_eval_input(_series_pure_range("1d"), _series_trend("4h", direction=1)))
    assert snap_loc.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE
    assert REASON_LOCAL_BREAKOUT_IN_MACRO_RANGE in snap_loc.reason_codes
    assert snap_loc.eligible_strategy_ids == ()

    # High volatility exclusion (2-bar > 1.50) even during aligned 1D/4H trend.
    bars_4h_high = _series_trend(
        "4h", direction=1, half_range=Decimal("1.00"), tail_half_range=Decimal("2.20"), tail_start=44
    )
    snap_high = router.route(_eval_input(_series_trend("1d", direction=1), bars_4h_high))
    assert snap_high.vol_state_4h == VolStateV3.HIGH
    assert snap_high.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE
    assert REASON_HIGH_VOL_EXCLUSION in snap_high.reason_codes
    assert snap_high.eligible_strategy_ids == ()

    # Immediate high volatility exclusion (> 2.00) without triggering shock (K <= 3.0).
    bars_4h_gt2 = _series_trend(
        "4h", direction=1, half_range=Decimal("1.00"), tail_half_range=Decimal("3.20"), tail_start=50
    )
    snap_gt2 = router.route(_eval_input(_series_trend("1d", direction=1), bars_4h_gt2))
    assert snap_gt2.vol_ratio_4h is not None and snap_gt2.vol_ratio_4h > Decimal("2.00")
    assert snap_gt2.vol_state_4h == VolStateV3.HIGH
    assert snap_gt2.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE
    assert REASON_HIGH_VOL_EXCLUSION in snap_gt2.reason_codes

    # Unconfirmed transition: 1-bar flip on 4H (b=62 was TREND UP, b=63 drops below ER 0.55).
    bars_4h_up = _series_trend("4h", direction=1, step=Decimal("0.50"), half_range=Decimal("1.00"))
    # Reverse b=63 close sharply (without shock) so raw_structure flips on b=63 only.
    b63 = bars_4h_up[-1]
    b62 = bars_4h_up[-2]
    flipped_63 = replace(b63, open=b62.close, high=b62.close + Decimal("0.5"),
                         low=b62.close - Decimal("2.2"), close=b62.close - Decimal("2.0"))
    snap_unconf = router.route(_eval_input(_series_trend("1d", direction=1), (*bars_4h_up[:-1], flipped_63)))
    assert snap_unconf.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE
    assert REASON_UNCONFIRMED_TRANSITION in snap_unconf.reason_codes


def test_explicit_4h_shock_entry_cooldown_aftershock_and_clearance():
    """Verify 4H shock entry (K>3.0 and G>2.5), bar-1 cooldown, aftershock extension, and bar-2 clearance."""
    router = RegimeRouterV3()
    bars_1d = _series_pure_range("1d")
    clean_4h = _series_pure_range("4h", half_range=Decimal("1.00"))
    # Baseline ATR ~ 2.0; high spike of +8.0 gives K ~ 4.0 > 3.0.
    shock_bar = replace(clean_4h[-1], high=Decimal("108.0"))
    shocked_t0 = (*clean_4h[:-1], shock_bar)

    # t=0: Active 4H shock -> State F.
    s0 = router.route(_eval_input(bars_1d, shocked_t0, cycle_ms=TICK))
    assert s0.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s0.state_code == "F"
    assert s0.shock_active is True
    assert s0.shock_4h_active is True
    assert s0.shock_1d_active is False
    assert REASON_SHOCK_4H_ACTIVE in s0.reason_codes
    assert s0.eligible_strategy_ids == ()

    # t+1 (1 calm bar after shock): remains State F under SHOCK_4H_COOLDOWN.
    t1 = TICK + H4_MS
    calm_1 = _make_bar("4h", t1, opened="100", high="101", low="99", close="100")
    s1 = router.route(_eval_input(bars_1d, (*shocked_t0[1:], calm_1), cycle_ms=t1))
    assert s1.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s1.shock_active is True and s1.shock_4h_active is True
    assert REASON_SHOCK_4H_COOLDOWN in s1.reason_codes

    # t+2 (2 calm bars after shock, K<=2.2 and G<=1.8): 4H cooldown CLEARS cleanly!
    t2 = TICK + 2 * H4_MS
    calm_2 = _make_bar("4h", t2, opened="100", high="101", low="99", close="100")
    s2 = router.route(_eval_input(bars_1d, (*shocked_t0[2:], calm_1, calm_2), cycle_ms=t2))
    assert s2.shock_active is False and s2.shock_4h_active is False
    assert s2.state == RegimeStateV3.PURE_RANGE

    # t+2 with aftershock on b=63 (K > 2.2, e.g. range 5.6 / ATR ~2.3 -> ~2.43 > 2.2, < 3.0):
    # stays in State F under SHOCK_4H_COOLDOWN_AFTERSHOCK!
    aftershock_2 = _make_bar("4h", t2, opened="100", high="105.6", low="99.8", close="100")
    s2_after = router.route(_eval_input(bars_1d, (*shocked_t0[2:], calm_1, aftershock_2), cycle_ms=t2))
    assert s2_after.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s2_after.shock_active is True and s2_after.shock_4h_active is True
    assert REASON_SHOCK_4H_COOLDOWN_AFTERSHOCK in s2_after.reason_codes

    # Gap shock (G > 2.5): close jumps +6.0 (> 2.5 * ATR ~2.0) even with tight high-low.
    gap_bar = replace(clean_4h[-1], open=Decimal("106.0"), high=Decimal("106.1"),
                      low=Decimal("105.9"), close=Decimal("106.0"))
    s_gap = router.route(_eval_input(bars_1d, (*clean_4h[:-1], gap_bar), cycle_ms=TICK))
    assert s_gap.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s_gap.shock_4h_active is True
    assert REASON_SHOCK_4H_ACTIVE in s_gap.reason_codes


def test_explicit_1d_shock_entry_cooldown_aftershock_and_clearance():
    """Sol Amendment #3: Explicit 1D shock entry, 2-bar calm cooldown, aftershock extension, and clearance (while 4H is calm)."""
    router = RegimeRouterV3()
    clean_1d = _series_pure_range("1d", half_range=Decimal("1.00"))
    shock_1d = (*clean_1d[:-1], replace(clean_1d[-1], high=Decimal("108.0")))

    # d=0: 1D shock active, 4H completely calm -> State F with SHOCK_1D_ACTIVE.
    s0 = router.route(_eval_input(shock_1d, _series_pure_range("4h", end_ms=TICK), cycle_ms=TICK))
    assert s0.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s0.shock_active is True
    assert s0.shock_1d_active is True
    assert s0.shock_4h_active is False
    assert REASON_SHOCK_1D_ACTIVE in s0.reason_codes

    # d+1: 1 calm 1D bar later -> remains State F under SHOCK_1D_COOLDOWN (blocks even 4H compression!).
    t1 = TICK + DAY_MS
    calm_1d_1 = _make_bar("1d", t1, opened="100", high="101", low="99", close="100")
    bars_4h_coil_t1 = _series_pure_range(
        "4h", half_range=Decimal("1.00"), tail_half_range=Decimal("0.30"), tail_start=44, end_ms=t1
    )
    s1 = router.route(_eval_input((*shock_1d[1:], calm_1d_1), bars_4h_coil_t1, cycle_ms=t1))
    assert s1.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s1.shock_active is True and s1.shock_1d_active is True and s1.shock_4h_active is False
    assert REASON_SHOCK_1D_COOLDOWN in s1.reason_codes
    assert s1.eligible_strategy_ids == ()

    # d+2: 2 calm 1D bars later -> 1D cooldown CLEARS cleanly!
    t2 = TICK + 2 * DAY_MS
    calm_1d_2 = _make_bar("1d", t2, opened="100", high="101", low="99", close="100")
    s2 = router.route(
        _eval_input((*shock_1d[2:], calm_1d_1, calm_1d_2), _series_pure_range("4h", end_ms=t2), cycle_ms=t2)
    )
    assert s2.shock_active is False and s2.shock_1d_active is False
    assert s2.state == RegimeStateV3.PURE_RANGE

    # d+2 with 1D aftershock (K > 2.2, < 3.0) -> remains State F under SHOCK_1D_COOLDOWN_AFTERSHOCK.
    aftershock_1d_2 = _make_bar("1d", t2, opened="100", high="105.6", low="99.8", close="100")
    s2_after = router.route(
        _eval_input(
            (*shock_1d[2:], calm_1d_1, aftershock_1d_2),
            _series_pure_range("4h", end_ms=t2),
            cycle_ms=t2,
        )
    )
    assert s2_after.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s2_after.shock_active is True and s2_after.shock_1d_active is True
    assert REASON_SHOCK_1D_COOLDOWN_AFTERSHOCK in s2_after.reason_codes


def test_no_undefined_hysteresis_stateless_v3_core():
    """Sol Amendment #1: V3-Core has zero retention hysteresis; dropping ER into (0.40, 0.55) exits TREND."""
    # Construct a 4H series that was trending cleanly (ER=1.0), then loses ER to ~0.48 (<0.55, >0.40)
    # on the last two bars (b=62, b=63). V3-Full hysteresis (0.40) would retain TREND,
    # but stateless V3-Core (0.55) MUST NOT retain TREND!
    base_1d = _series_trend("1d", direction=1)
    bars_4h = list(_series_trend("4h", direction=1, step=Decimal("0.50"), half_range=Decimal("1.00")))
    # At b=61 close is 130.5. Make b=62 dip -0.75 and b=63 bounce +0.25 so over 6 bars:
    # b=62: closes[56..62] = 128.0, 128.5, 129.0, 129.5, 130.0, 130.5, 129.75 -> disp=1.75, path=3.25 -> ER=0.538 < 0.55
    # b=63: closes[57..63] = 128.5, 129.0, 129.5, 130.0, 130.5, 129.75, 130.00 -> disp=1.50, path=3.00 -> ER=0.500 < 0.55
    b62 = bars_4h[62]
    b63 = bars_4h[63]
    bars_4h[62] = replace(b62, open=Decimal("130.50"), high=Decimal("131.00"),
                          low=Decimal("129.00"), close=Decimal("129.75"))
    bars_4h[63] = replace(b63, open=Decimal("129.75"), high=Decimal("131.00"),
                          low=Decimal("129.00"), close=Decimal("130.00"))
    snap = RegimeRouterV3().route(_eval_input(base_1d, tuple(bars_4h)))
    assert snap.er_4h is not None and Decimal("0.40") < snap.er_4h < Decimal("0.55")
    assert snap.structure_4h == Structure.RANGE
    assert snap.state != RegimeStateV3.ALIGNED_TREND


def test_provisional_top5_depth_heuristic_is_telemetry_only_never_hard_veto():
    """Sol Amendment #4: max($1,000, 2*ref_notional) flags PROVISIONAL_UNVERIFIED_HEURISTIC but never vetoes."""
    bars_1d = _series_trend("1d", direction=1)
    bars_4h = _series_trend("4h", direction=1)

    # Depth = $500 per side (>= $100 hard floor, < $1,000 provisional floor).
    ctx_500 = _book(TICK, bid="99.99", ask="100.01", qty="5")
    snap_500 = RegimeRouterV3(ref_notional_usdt=Decimal("500")).route(
        _eval_input(bars_1d, bars_4h, context=ctx_500)
    )
    assert snap_500.state == RegimeStateV3.ALIGNED_TREND  # NOT vetoed to F!
    assert snap_500.liquidity_status == Liquidity.NORMAL.value
    assert snap_500.liquidity_heuristic_ok is False
    assert snap_500.liquidity_heuristic_label == PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL
    assert REASON_PROVISIONAL_DEPTH_HEURISTIC in snap_500.reason_codes
    assert snap_500.eligible_strategy_ids == (
        TREND_PULLBACK_SHADOW_V1,
        SWING_SHORT_TREND_V1,
        SWING_MEDIUM_TREND_V1,
    )

    # Scaling with ref_notional_usdt = $1,000 -> threshold = max($1,000, $2,000) = $2,000.
    ctx_1500 = _book(TICK, bid="99.99", ask="100.01", qty="15")
    snap_1500 = RegimeRouterV3(ref_notional_usdt=Decimal("1000")).route(
        _eval_input(bars_1d, bars_4h, context=ctx_1500)
    )
    assert snap_1500.state == RegimeStateV3.ALIGNED_TREND
    assert snap_1500.liquidity_heuristic_ok is False
    assert REASON_PROVISIONAL_DEPTH_HEURISTIC in snap_1500.reason_codes

    ctx_2500 = _book(TICK, bid="99.99", ask="100.01", qty="25")
    snap_2500 = RegimeRouterV3(ref_notional_usdt=Decimal("1000")).route(
        _eval_input(bars_1d, bars_4h, context=ctx_2500)
    )
    assert snap_2500.state == RegimeStateV3.ALIGNED_TREND
    assert snap_2500.liquidity_heuristic_ok is True
    assert REASON_PROVISIONAL_DEPTH_HEURISTIC not in snap_2500.reason_codes

    # Hard live L2 stress (wide spread > 15 bps) still fails closed to State F.
    ctx_wide = _book(TICK, bid="99.80", ask="100.20", qty="25")
    snap_wide = RegimeRouterV3().route(_eval_input(bars_1d, bars_4h, context=ctx_wide))
    assert snap_wide.state == RegimeStateV3.SHOCK_DISLOCATION
    assert snap_wide.liquidity_status == Liquidity.STRESS.value
    assert snap_wide.eligible_strategy_ids == ()

    # Missing L2 in LIVE_L2_STRICT fails closed to UNKNOWN.
    snap_missing = RegimeRouterV3().route(_eval_input(bars_1d, bars_4h, context={}))
    assert snap_missing.state == RegimeStateV3.UNKNOWN
    assert snap_missing.liquidity_heuristic_ok is None
    assert snap_missing.eligible_strategy_ids == ()

    # STAGE2A_HISTORICAL_NO_L2 bypasses missing L2 cleanly and stamps qualification=False.
    snap_hist = RegimeRouterV3(liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2).route(
        _eval_input(bars_1d, bars_4h, context={})
    )
    assert snap_hist.state == RegimeStateV3.ALIGNED_TREND
    assert snap_hist.liquidity_status == REASON_BYPASSED_NO_HISTORICAL_L2
    assert snap_hist.liquidity_heuristic_ok is None
    assert snap_hist.observed_cost_scientific_qualification is False
    assert REASON_BYPASSED_NO_HISTORICAL_L2 in snap_hist.reason_codes


def test_membership_scores_are_deterministic_and_non_probabilistic():
    """Membership scores are exact Decimal in [0, 1], NOT calibrated posteriors summing to 1."""
    inputs = _eval_input(_series_trend("1d", direction=1), _series_trend("4h", direction=1))
    snap = RegimeRouterV3().route(inputs)
    assert snap.membership_scores_semantic == (
        "NON_PROBABILISTIC_DETERMINISTIC_MEMBERSHIP_NOT_CALIBRATED_POSTERIOR"
    )
    assert snap.membership_scores[RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE.value] == Decimal(0)
    assert snap.membership_scores[RegimeStateV3.SHOCK_DISLOCATION.value] == Decimal(0)
    total = sum(snap.membership_scores.values(), Decimal(0))
    # Strong aligned trend scores > 0.5 on both A and B simultaneously -> sum != 1.
    assert total != Decimal(1)
    assert all(isinstance(v, Decimal) and Decimal(0) <= v <= Decimal(1) for v in snap.membership_scores.values())


@pytest.mark.parametrize("failure", ("stale_cutoff", "forming", "future", "gap", "zero_atr"))
def test_fail_closed_unknown_on_contract_and_degenerate_inputs(failure: str):
    bars_1d = _series_pure_range("1d")
    bars_4h = _series_pure_range("4h")
    cycle_ms = TICK
    bar_cutoff_ms = TICK

    if failure == "stale_cutoff":
        bar_cutoff_ms = TICK - FRAME_WIDTH_MS["15m"]
    elif failure == "forming":
        bars_4h = (*bars_4h[:-1], replace(bars_4h[-1], finalized=False))
    elif failure == "future":
        bars_4h = (*bars_4h[:-1], replace(bars_4h[-1], available_ms=TICK + 1))
    elif failure == "gap":
        bars_4h = (*bars_4h[:2], *bars_4h[1:])
    elif failure == "zero_atr":
        bars_4h = tuple(
            replace(b, open=Decimal("100"), high=Decimal("100"), low=Decimal("100"), close=Decimal("100"))
            for b in bars_4h
        )

    snap = RegimeRouterV3().route(
        _eval_input(bars_1d, bars_4h, cycle_ms=cycle_ms, bar_cutoff_ms=bar_cutoff_ms)
    )
    assert snap.state == RegimeStateV3.UNKNOWN
    assert snap.eligible_strategy_ids == ()
    assert all(v == Decimal(0) for v in snap.membership_scores.values())


def test_compare_v2_v3_side_by_side_shadow_telemetry():
    """Verify pure side-by-side compare_v2_v3 reports parity and structural divergences cleanly."""
    # 1) Agreement on aligned trend.
    aligned = _eval_input(_series_trend("1d", direction=1), _series_trend("4h", direction=1))
    cmp_aligned = compare_v2_v3(aligned)
    assert cmp_aligned.admission_parity is True
    assert cmp_aligned.v2_only_strategy_ids == ()
    assert cmp_aligned.v3_only_strategy_ids == ()
    assert cmp_aligned.divergence_codes == ("AGREEMENT",)
    assert cmp_aligned.to_canonical_dict()["admission_parity"] is True

    # 2) State B (RH-1 pullback continuation): V3 admits trend/swing; V2 folds to RANGE/SWEEP.
    pullback = _eval_input(_series_trend("1d", direction=1), _series_pure_range("4h"))
    cmp_pb = compare_v2_v3(pullback)
    assert cmp_pb.admission_parity is False
    assert SWEEP_RECLAIM_SHADOW_V1 in cmp_pb.v2_only_strategy_ids
    assert SWING_SHORT_TREND_V1 in cmp_pb.v3_only_strategy_ids
    assert "V3_RH1_PULLBACK_CONTINUATION" in cmp_pb.divergence_codes

    # 3) Drifting range leak: V2 leaks SWEEP_RECLAIM; V3 maps to State E (DRIFTING_RANGE).
    drift = _eval_input(_series_drifting_range("1d", direction=1), _series_pure_range("4h"))
    cmp_drift = compare_v2_v3(drift)
    assert cmp_drift.admission_parity is False
    assert cmp_drift.v2_only_strategy_ids == (SWEEP_RECLAIM_SHADOW_V1,)
    assert cmp_drift.v3_eligible_strategy_ids == ()
    assert "V2_DRIFTING_RANGE_SWEEP_LEAK" in cmp_drift.divergence_codes

    # 4) Live cache 45-bar 1D input: both fail closed, V3 tags V3_INSUFFICIENT_WARMUP.
    short_1d = _eval_input(_series_trend("1d", count=45), _series_trend("4h", count=90))
    cmp_short = compare_v2_v3(short_1d)
    assert cmp_short.admission_parity is True
    assert cmp_short.v3_snapshot.state == RegimeStateV3.INSUFFICIENT_WARMUP
    assert "V3_INSUFFICIENT_WARMUP" in cmp_short.divergence_codes


def test_router_v3_constructor_validation_and_exhaustive_state_set():
    """Verify strict contract validation on constructor inputs and exhaustive 6+2 state coverage."""
    with pytest.raises(StrategyContractError, match="INVALID_DECIMAL"):
        RegimeRouterV3(ref_notional_usdt=100.0)  # type: ignore[arg-type]
    with pytest.raises(StrategyContractError, match="NEGATIVE_REF_NOTIONAL"):
        RegimeRouterV3(ref_notional_usdt=Decimal("-1"))
    with pytest.raises(StrategyContractError, match="INVALID_LIQUIDITY_MODE"):
        RegimeRouterV3(liquidity_mode="LIVE_L2_STRICT")  # type: ignore[arg-type]

    router = RegimeRouterV3()
    bars_1d_up = _series_trend("1d", direction=1)
    bars_4h_up = _series_trend("4h", direction=1)
    bars_1d_flat = _series_pure_range("1d")
    bars_4h_flat = _series_pure_range("4h")
    bars_4h_coil = _series_pure_range(
        "4h", half_range=Decimal("1.00"), tail_half_range=Decimal("0.40"), tail_start=44
    )
    bars_4h_shock = (*bars_4h_flat[:-1], replace(bars_4h_flat[-1], high=Decimal("108.0")))

    scenarios = {
        RegimeStateV3.ALIGNED_TREND: _eval_input(bars_1d_up, bars_4h_up),
        RegimeStateV3.TREND_PULLBACK_CONTINUATION: _eval_input(bars_1d_up, bars_4h_flat),
        RegimeStateV3.PURE_RANGE: _eval_input(bars_1d_flat, bars_4h_flat),
        RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE: _eval_input(bars_1d_flat, bars_4h_coil),
        RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE: _eval_input(
            bars_1d_up, _series_drifting_range("4h", direction=1)
        ),
        RegimeStateV3.SHOCK_DISLOCATION: _eval_input(bars_1d_flat, bars_4h_shock),
        RegimeStateV3.INSUFFICIENT_WARMUP: _eval_input(
            _series_trend("1d", count=45), _series_trend("4h", count=90)
        ),
        RegimeStateV3.UNKNOWN: _eval_input(bars_1d_flat, bars_4h_flat, context={}),
    }
    assert set(scenarios.keys()) == set(RegimeStateV3)
    observed = {expected: router.route(inp).state for expected, inp in scenarios.items()}
    assert observed == {state: state for state in RegimeStateV3}


def test_b_block_01_snapshot_cross_field_invariants_reject_contradictory_replace():
    """B-BLOCK-01: RegimeSnapshotV3.__post_init__ rejects contradictory dataclasses.replace mutations."""
    router = RegimeRouterV3()
    valid_a = router.route(
        _eval_input(_series_trend("1d", direction=1), _series_trend("4h", direction=1))
    )
    valid_d = router.route(
        _eval_input(
            _series_pure_range("1d"),
            _series_pure_range(
                "4h", half_range=Decimal("1.00"), tail_half_range=Decimal("0.40"), tail_start=44
            ),
        )
    )
    valid_warmup = router.route(
        _eval_input(_series_trend("1d", count=45), _series_trend("4h", count=90))
    )
    valid_unknown_l2 = router.route(
        _eval_input(_series_pure_range("1d"), _series_pure_range("4h"), context={})
    )
    valid_stage2a = RegimeRouterV3(liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2).route(
        _eval_input(_series_trend("1d", direction=1), _series_trend("4h", direction=1), context={})
    )

    # 1) Counterexample 1 from Sol QA: warmup_ok=False with admitted primary state A / non-empty strategies.
    with pytest.raises(ValueError, match="WARMUP_FALSE_WITH_PRIMARY_STATE"):
        replace(valid_a, warmup_ok=False)
    with pytest.raises(ValueError, match="INCONSISTENT_ELIGIBLE_STRATEGIES_FOR_STATE"):
        replace(valid_warmup, eligible_strategy_ids=(SWING_SHORT_TREND_V1,))
    with pytest.raises(ValueError, match="INCONSISTENT_WARMUP_OK_FOR_INSUFFICIENT_WARMUP"):
        replace(valid_warmup, warmup_ok=True)
    with pytest.raises(ValueError, match="WARMUP_FALSE_WITH_POPULATED_METRICS"):
        replace(valid_unknown_l2, warmup_ok=False)

    # 2) Counterexample 2 from Sol QA: selected_membership_score inconsistent with membership_scores[state].
    assert valid_a.selected_membership_score > Decimal("0")
    with pytest.raises(ValueError, match="INCONSISTENT_SELECTED_MEMBERSHIP_SCORE"):
        replace(valid_a, selected_membership_score=Decimal("0"))
    with pytest.raises(ValueError, match="NONZERO_MEMBERSHIP_SCORE_FOR_FAIL_CLOSED_STATE"):
        replace(
            valid_warmup,
            membership_scores={**valid_warmup.membership_scores, RegimeStateV3.ALIGNED_TREND.value: Decimal("0.5")},
        )
    with pytest.raises(ValueError, match="NONZERO_STATE_E_MEMBERSHIP_SCORE"):
        replace(
            valid_a,
            membership_scores={
                **valid_a.membership_scores,
                RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE.value: Decimal("0.1"),
            },
        )

    # 3) Counterexample 3 from Sol QA: probabilistic / tampered canonical semantic labels.
    with pytest.raises(ValueError, match="INVALID_MEMBERSHIP_SCORES_SEMANTIC"):
        replace(valid_a, membership_scores_semantic="CALIBRATED_POSTERIOR")
    with pytest.raises(ValueError, match="INVALID_LIQUIDITY_HEURISTIC_LABEL"):
        replace(valid_a, liquidity_heuristic_label="VERIFIED_HARD_VETO")
    with pytest.raises(ValueError, match="INVALID_COMPRESSION_SEMANTICS"):
        replace(valid_a, compression_semantics="V2_LOW_LT_0_70")

    # 4) State / admission matrix mismatch (including B2 injection or empty admitted strategies).
    with pytest.raises(ValueError, match="INCONSISTENT_ELIGIBLE_STRATEGIES_FOR_STATE"):
        replace(valid_a, eligible_strategy_ids=())
    with pytest.raises(ValueError, match="INCONSISTENT_ELIGIBLE_STRATEGIES_FOR_STATE"):
        replace(valid_a, eligible_strategy_ids=("B2_TREND_SETUP_V1",))

    # 5) Shock and volatility flag cross-field invariants.
    with pytest.raises(ValueError, match="INCONSISTENT_SHOCK_FLAGS"):
        replace(valid_a, shock_active=True)
    with pytest.raises(ValueError, match="ACTIVE_SHOCK_REQUIRES_STATE_F"):
        replace(valid_a, shock_active=True, shock_4h_active=True)
    with pytest.raises(ValueError, match="INCONSISTENT_COMPRESSION_ACTIVE_FLAG"):
        replace(valid_a, compression_active=True)
    with pytest.raises(ValueError, match="INCONSISTENT_COMP_RELEASE_BAR_FLAG"):
        replace(valid_d, comp_release_bar=True)
    with pytest.raises(ValueError, match="NORMAL_VOL_REQUIRED_FOR_STATE"):
        replace(valid_a, vol_state_4h=VolStateV3.HIGH)
    with pytest.raises(ValueError, match="STAGE2A_FORBIDS_OBSERVED_COST_QUALIFICATION"):
        replace(valid_stage2a, observed_cost_scientific_qualification=True)
    with pytest.raises(ValueError, match="STAGE2A_REQUIRES_NONE_LIQUIDITY_HEURISTIC"):
        replace(valid_stage2a, liquidity_heuristic_ok=True)


@pytest.mark.parametrize(("frame", "step_ms"), (("4h", H4_MS), ("1d", DAY_MS)))
def test_b_obs_01_finite_3bar_shock_calm_aftershock_calm_window(frame: str, step_ms: int):
    """B-OBS-01: Pin bounded 3-bar finite shock window (b=61..63) on shock -> calm -> aftershock -> calm.

    Verifies for BOTH 1D and 4H (zero undefined/unbounded hysteresis):
    - t=0 (shock at b=63): State F (SHOCK_<F>_ACTIVE)
    - t+1 (calm at b=63, shock at b=62): State F (SHOCK_<F>_COOLDOWN)
    - t+2 (aftershock at b=63, shock at b=61): State F (SHOCK_<F>_COOLDOWN_AFTERSHOCK)
    - t+3 (calm at b=63, aftershock at b=62, original shock aged out past b=61):
      shock_active clears deterministically without unbounded reset (exits State F).
    """
    assert SHOCK_FINITE_WINDOW_BARS == 3
    router = RegimeRouterV3()
    other_frame = "1d" if frame == "4h" else "4h"
    active_code = REASON_SHOCK_4H_ACTIVE if frame == "4h" else REASON_SHOCK_1D_ACTIVE
    cooldown_code = REASON_SHOCK_4H_COOLDOWN if frame == "4h" else REASON_SHOCK_1D_COOLDOWN
    aftershock_code = (
        REASON_SHOCK_4H_COOLDOWN_AFTERSHOCK if frame == "4h" else REASON_SHOCK_1D_COOLDOWN_AFTERSHOCK
    )

    clean = _series_pure_range(frame, half_range=Decimal("1.00"), end_ms=TICK)
    shock_t0 = (*clean[:-1], replace(clean[-1], high=Decimal("108.0")))

    def _route_at(series: tuple[_SynthBar, ...], tick_ms: int) -> RegimeSnapshotV3:
        other = _series_pure_range(other_frame, half_range=Decimal("1.00"), end_ms=tick_ms)
        if frame == "4h":
            return router.route(_eval_input(other, series, cycle_ms=tick_ms))
        return router.route(_eval_input(series, other, cycle_ms=tick_ms))

    # t=0: shock
    s0 = _route_at(shock_t0, TICK)
    assert s0.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s0.shock_active is True
    assert active_code in s0.reason_codes

    # t+1: calm
    t1 = TICK + step_ms
    calm_1 = _make_bar(frame, t1, opened="100", high="101", low="99", close="100")
    s1 = _route_at((*shock_t0[1:], calm_1), t1)
    assert s1.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s1.shock_active is True
    assert cooldown_code in s1.reason_codes

    # t+2: sub-shock aftershock (K > 2.2, <= 3.0) while original shock is at b=61
    t2 = TICK + 2 * step_ms
    aftershock_2 = _make_bar(frame, t2, opened="100", high="105.6", low="99.8", close="100")
    s2 = _route_at((*shock_t0[2:], calm_1, aftershock_2), t2)
    assert s2.state == RegimeStateV3.SHOCK_DISLOCATION
    assert s2.shock_active is True
    assert aftershock_code in s2.reason_codes

    # t+3: calm (only 1 calm close after the sub-shock aftershock; original shock aged out past b=61)
    t3 = TICK + 3 * step_ms
    calm_3 = _make_bar(frame, t3, opened="100", high="101", low="99", close="100")
    s3 = _route_at((*shock_t0[3:], calm_1, aftershock_2, calm_3), t3)
    assert s3.shock_active is False
    assert (s3.shock_4h_active if frame == "4h" else s3.shock_1d_active) is False
    assert s3.state == RegimeStateV3.PURE_RANGE


def test_b_obs_02_compression_d_precedes_drifting_range_e():
    """B-OBS-02: Verify Rule 2 Compression D precedes Rule 6 Drifting Range E when non-opposing."""
    bars_1d_drift_up = _series_drifting_range("1d", direction=1)
    bars_4h_coil = _series_pure_range(
        "4h", half_range=Decimal("1.00"), tail_half_range=Decimal("0.40"), tail_start=44
    )
    snap = RegimeRouterV3().route(_eval_input(bars_1d_drift_up, bars_4h_coil))
    assert snap.structure_1d == Structure.RANGE and snap.direction_1d == Direction.UP
    assert snap.vol_state_4h == VolStateV3.LOW_COMP
    assert snap.state == RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE
    assert snap.state_code == "D"
    assert REASON_V3_COMPRESSION_COIL in snap.reason_codes


def test_b_r2_f01_state_a_to_d_constituent_frame_and_direction_invariants():
    """B-R2-F01: Bind aggregate state & direction to constituent 1D/4H direction/structure for A-D."""
    router = RegimeRouterV3()
    valid_a_up = router.route(
        _eval_input(_series_trend("1d", direction=1), _series_trend("4h", direction=1))
    )
    valid_b_up = router.route(
        _eval_input(_series_trend("1d", direction=1), _series_pure_range("4h"))
    )
    valid_c = router.route(
        _eval_input(_series_pure_range("1d"), _series_pure_range("4h"))
    )
    valid_d_neutral = router.route(
        _eval_input(
            _series_pure_range("1d"),
            _series_pure_range(
                "4h", half_range=Decimal("1.00"), tail_half_range=Decimal("0.40"), tail_start=44
            ),
        )
    )
    valid_d_up = router.route(
        _eval_input(
            _series_trend("1d", direction=1),
            _series_pure_range(
                "4h", half_range=Decimal("1.00"), tail_half_range=Decimal("0.40"), tail_start=44
            ),
        )
    )

    # State A (ALIGNED_TREND UP) Sol probes + structure/direction mismatches:
    with pytest.raises(ValueError, match="STATE_A_REQUIRES_ALIGNED_FRAME_DIRECTIONS"):
        replace(valid_a_up, direction_4h=Direction.DOWN)
    with pytest.raises(ValueError, match="STATE_A_REQUIRES_TREND_STRUCTURES"):
        replace(valid_a_up, structure_4h=Structure.RANGE)
    with pytest.raises(ValueError, match="STATE_A_REQUIRES_TREND_STRUCTURES"):
        replace(valid_a_up, structure_1d=Structure.RANGE)
    with pytest.raises(ValueError, match="STATE_A_DIRECTION_MISMATCH"):
        replace(valid_a_up, direction=Direction.DOWN)
    with pytest.raises(ValueError, match="STATE_A_REQUIRES_ALIGNED_FRAME_DIRECTIONS"):
        replace(valid_a_up, direction_1d=Direction.NEUTRAL, direction_4h=Direction.NEUTRAL)

    # State B (TREND_PULLBACK_CONTINUATION UP) contradictions:
    with pytest.raises(ValueError, match="STATE_B_REQUIRES_NEUTRAL_4H_RANGE"):
        replace(valid_b_up, direction_4h=Direction.UP)
    with pytest.raises(ValueError, match="STATE_B_REQUIRES_NEUTRAL_4H_RANGE"):
        replace(valid_b_up, structure_4h=Structure.TREND)
    with pytest.raises(ValueError, match="STATE_B_REQUIRES_DIRECTIONAL_1D_TREND"):
        replace(valid_b_up, structure_1d=Structure.RANGE)
    with pytest.raises(ValueError, match="STATE_B_REQUIRES_DIRECTIONAL_1D_TREND"):
        replace(valid_b_up, direction_1d=Direction.NEUTRAL)
    with pytest.raises(ValueError, match="STATE_B_DIRECTION_MISMATCH"):
        replace(valid_b_up, direction=Direction.DOWN)

    # State C (PURE_RANGE) contradictions:
    with pytest.raises(ValueError, match="STATE_C_REQUIRES_NEUTRAL_RANGES_BOTH_FRAMES"):
        replace(valid_c, direction_1d=Direction.UP)
    with pytest.raises(ValueError, match="STATE_C_REQUIRES_NEUTRAL_RANGES_BOTH_FRAMES"):
        replace(valid_c, direction_4h=Direction.DOWN)
    with pytest.raises(ValueError, match="STATE_C_REQUIRES_NEUTRAL_RANGES_BOTH_FRAMES"):
        replace(valid_c, structure_1d=Structure.TREND)
    with pytest.raises(ValueError, match="STATE_C_REQUIRES_NEUTRAL_RANGES_BOTH_FRAMES"):
        replace(valid_c, structure_4h=Structure.TREND)
    with pytest.raises(ValueError, match="PURE_RANGE_REQUIRES_NEUTRAL_DIRECTION"):
        replace(valid_c, direction=Direction.UP)

    # State D (VOLATILITY_COMPRESSION_SQUEEZE) contradictions & valid direction selection:
    assert valid_d_neutral.direction == Direction.NEUTRAL
    assert valid_d_up.direction == Direction.UP
    with pytest.raises(ValueError, match="STATE_D_FORBIDS_OPPOSING_DIRECTIONS"):
        replace(valid_d_up, direction_1d=Direction.UP, direction_4h=Direction.DOWN)
    with pytest.raises(ValueError, match="STATE_D_DIRECTION_MISMATCH"):
        replace(valid_d_neutral, direction=Direction.UP)
    with pytest.raises(ValueError, match="STATE_D_DIRECTION_MISMATCH"):
        replace(valid_d_up, direction=Direction.DOWN)
    with pytest.raises(ValueError, match="STATE_D_DIRECTION_MISMATCH"):
        replace(valid_d_neutral, direction_4h=Direction.DOWN)
    # Valid State D with 1D NEUTRAL and 4H DOWN selects aggregate direction DOWN.
    valid_d_4h_down = replace(
        valid_d_neutral, direction_1d=Direction.NEUTRAL, direction_4h=Direction.DOWN, direction=Direction.DOWN
    )
    assert valid_d_4h_down.direction == Direction.DOWN

    # Legitimate E, F, UNKNOWN, and INSUFFICIENT_WARMUP remain preserved.
    valid_e = router.route(
        _eval_input(_series_trend("1d", direction=1), _series_trend("4h", direction=-1))
    )
    bars_4h_flat = _series_pure_range("4h")
    valid_f = router.route(
        _eval_input(
            _series_pure_range("1d"),
            (*bars_4h_flat[:-1], replace(bars_4h_flat[-1], high=Decimal("108.0"))),
        )
    )
    assert valid_e.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE
    assert valid_f.state == RegimeStateV3.SHOCK_DISLOCATION
