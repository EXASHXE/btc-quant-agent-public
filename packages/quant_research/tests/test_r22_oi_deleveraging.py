"""Synthetic full-lifecycle and adversarial tests for R22 S2-D OI Deleveraging."""

from __future__ import annotations

import math
from dataclasses import replace
from decimal import Decimal

import pandas as pd
import pytest
from quant_research._common import DAY, HOUR, MINUTE, ZERO, ResearchError
from quant_research.r22 import oi_preflight
from quant_research.r22.market import DEV_CUTOFF_MS, LookaheadError, project_memory_stream
from quant_research.r22.oi_deleveraging import (
    BAR_MS,
    CORE3_SPECS,
    DEFAULT_POLICY_CONFIG,
    Bar5m,
    DevCalendar,
    PolicyConfig,
    build_causal_states,
    detect_policy_signals,
    is_oi_contraction_shock,
    oi_samples_from_stream,
    rebuild_oi_samples,
)
from quant_research.r22.oi_lifecycle import (
    EvalPath,
    ExtraPrint,
    FundingEvent,
    InMemoryTapeSource,
    SyntheticMarketTape,
    evaluate_oi_deleveraging,
    run_paired_comparison,
)

# Anchor synthetic fixtures safely inside the authorized DEV window (2024-01-10 UTC).
BASE_MS = 1_704_844_800_000  # 2024-01-10T00:00:00Z


def _quantize(val: float, tick: Decimal) -> Decimal:
    return (Decimal(f"{val:.8f}") / tick).to_integral_value() * tick


def _build_synthetic_tape(
    *,
    symbol: str = "ETHUSDT",
    n_5m_bars: int = 420,  # 35 hours (24h warmup + 11h active)
    base_price: float = 2000.0,
    base_oi: float = 1_000_000.0,
    volume_per_bar: Decimal = Decimal("5000"),
    shocks: dict[int, tuple[float, float, float]] | None = None,
    post_drift: dict[int, float] | None = None,
    missing_oi_indices: set[int] | None = None,
    stale_oi_range: tuple[int, int] | None = None,
    missing_spot_indices: set[int] | None = None,
    missing_mark_indices: set[int] | None = None,
    missing_perp_indices: set[int] | None = None,
    mark_low_override: dict[int, Decimal] | None = None,
    perp_low_override: dict[int, Decimal] | None = None,
    perp_high_override: dict[int, Decimal] | None = None,
    funding_events: tuple[FundingEvent, ...] = (),
    capacity_override: dict[int, Decimal] | None = None,
    extra_prints: tuple[ExtraPrint, ...] = (),
) -> tuple[SyntheticMarketTape, DevCalendar]:
    """Generate a deterministic 5m synthetic tape with oscillating baseline + injected shocks.

    ``shocks`` maps a 5m bar index ``idx`` (shock end ``u``) to
    ``(oi_drop_log, perp_ret_log, spot_ret_log)`` applied across the 3 bars
    ending at ``idx`` (indices ``idx-2, idx-1, idx``).
    """
    spec = CORE3_SPECS[symbol]
    tick = spec.raw_tick
    shocks = shocks or {}
    post_drift = post_drift or {}
    missing_oi_indices = missing_oi_indices or set()
    missing_spot_indices = missing_spot_indices or set()
    missing_mark_indices = missing_mark_indices or set()
    missing_perp_indices = missing_perp_indices or set()
    mark_low_override = mark_low_override or {}
    perp_low_override = perp_low_override or {}
    perp_high_override = perp_high_override or {}

    # Build per-bar log returns for perp, spot, and OI.
    perp_r = [0.0] * n_5m_bars
    spot_r = [0.0] * n_5m_bars
    oi_r = [0.0] * n_5m_bars

    for i in range(n_5m_bars):
        # Gentle deterministic micro-variation so trailing baseline has realistic non-zero scale.
        phase = math.sin(i * 0.7)
        perp_r[i] = 0.0004 * phase
        spot_r[i] = 0.0004 * phase
        oi_r[i] = 0.0006 * math.cos(i * 0.5)

    for end_idx, (oi_drop, p_ret, s_ret) in shocks.items():
        for k in (end_idx - 2, end_idx - 1, end_idx):
            assert 0 <= k < n_5m_bars
            oi_r[k] = oi_drop / 3.0
            perp_r[k] = p_ret / 3.0
            spot_r[k] = s_ret / 3.0

    for idx, r_val in post_drift.items():
        perp_r[idx] = r_val
        spot_r[idx] = r_val

    perp_bars: list[Bar5m] = []
    spot_bars: list[Bar5m] = []
    mark_bars: list[Bar5m] = []
    oi_raw: list[tuple[int, float, int]] = []

    p_val = base_price
    s_val = base_price
    o_val = base_oi
    frozen_oi: float | None = None

    for i in range(n_5m_bars):
        open_ms = BASE_MS + i * BAR_MS
        close_ms = open_ms + BAR_MS

        prev_p = _quantize(p_val, tick)
        prev_s = _quantize(s_val, tick)

        p_val *= math.exp(perp_r[i])
        s_val *= math.exp(spot_r[i])
        if stale_oi_range is not None and stale_oi_range[0] <= i <= stale_oi_range[1]:
            if frozen_oi is None:
                frozen_oi = o_val
            o_val = frozen_oi
        else:
            o_val *= math.exp(oi_r[i])

        p_close = _quantize(p_val, tick)
        s_close = _quantize(s_val, tick)

        p_high = max(prev_p, p_close)
        p_low = min(prev_p, p_close)
        if i in perp_low_override:
            p_low = min(p_low, perp_low_override[i])
        if i in perp_high_override:
            p_high = max(p_high, perp_high_override[i])

        s_high = max(prev_s, s_close)
        s_low = min(prev_s, s_close)

        m_low = mark_low_override.get(i, p_low)

        if i not in missing_perp_indices:
            perp_bars.append(
                Bar5m(
                    open_ms=open_ms,
                    close_ms=close_ms,
                    available_ms=close_ms,
                    open=prev_p,
                    high=p_high,
                    low=p_low,
                    close=p_close,
                    volume=volume_per_bar,
                )
            )
        if i not in missing_spot_indices:
            spot_bars.append(
                Bar5m(
                    open_ms=open_ms,
                    close_ms=close_ms,
                    available_ms=close_ms,
                    open=prev_s,
                    high=s_high,
                    low=s_low,
                    close=s_close,
                    volume=volume_per_bar,
                )
            )
        if i not in missing_mark_indices:
            mark_bars.append(
                Bar5m(
                    open_ms=open_ms,
                    close_ms=close_ms,
                    available_ms=close_ms,
                    open=prev_p,
                    high=p_high,
                    low=min(m_low, prev_p, p_close),
                    close=p_close,
                    volume=ZERO,
                )
            )
        if i not in missing_oi_indices:
            # Stored conservative +5m lag in DATA-03 semantics.
            oi_raw.append((close_ms, o_val, close_ms + BAR_MS))

    active_start_ms = BASE_MS + 300 * BAR_MS  # 25h after warmup start (100x 15m bars)
    terminal_bar_ms = BASE_MS + (n_5m_bars - 1) * BAR_MS
    end_ms = terminal_bar_ms + BAR_MS

    cal = DevCalendar(
        warmup_start_ms=BASE_MS,
        active_start_ms=active_start_ms,
        end_ms=end_ms,
        terminal_bar_ms=terminal_bar_ms,
    )
    tape = SyntheticMarketTape(
        symbol=symbol,
        perp_bars=tuple(perp_bars),
        spot_bars=tuple(spot_bars),
        mark_bars=tuple(mark_bars),
        oi_raw=tuple(oi_raw),
        funding_events=funding_events,
        capacity_override=capacity_override or {},
        extra_prints=extra_prints,
    )
    return tape, cal


def test_four_quadrants_long_short_continuation_reversion_and_flat() -> None:
    """Verify long/short continuation, long/short reversion, neutral flat, and independent side filters."""
    # With +5m OI lag, a 15m decision at t_k = BASE_MS + (k+1)*BAR_MS observes shock ending at u = t_k - 5m
    # i.e. bar index k - 1 (close_ms = BASE_MS + k * BAR_MS).
    # Choose decision bar close at index 314 (close_ms = BASE_MS + 315*5m, exact 15m multiple) => shock ends at bar 313!
    shock_idx = 313

    cases = [
        # (perp_ret, spot_ret, expected_regime, expected_side)
        (-0.020, -0.019, "SPOT_CONFIRMED", -1),  # down-shock confirmed => SHORT continuation
        (+0.020, +0.019, "SPOT_CONFIRMED", +1),  # up-shock confirmed => LONG continuation
        (-0.020, -0.003, "SPOT_UNCONFIRMED", +1),  # down-shock unconfirmed => LONG reversion
        (+0.020, +0.003, "SPOT_UNCONFIRMED", -1),  # up-shock unconfirmed => SHORT reversion
        (-0.020, -0.012, "NEUTRAL", 0),  # intermediate ratio 0.60 => FLAT
    ]

    for p_ret, s_ret, exp_regime, exp_side in cases:
        tape, cal = _build_synthetic_tape(shocks={shock_idx: (-0.030, p_ret, s_ret)})
        src = InMemoryTapeSource({"ETHUSDT": tape})
        path = EvalPath(oi_lag_ms=5 * MINUTE, cost_regime="BASE")
        res = evaluate_oi_deleveraging(src, "ETHUSDT", path, cal)

        assert res.reconciliation_error == ZERO
        if exp_side == 0:
            assert res.distinct_episodes == 0
            assert res.submitted_episodes == 0
            neutral_sigs = [s for s in res.signals if s.disposition == "FLAT_NEUTRAL_CONFIRMATION"]
            assert len(neutral_sigs) >= 1
            assert neutral_sigs[0].state.spot_regime == "NEUTRAL"
        else:
            assert res.distinct_episodes == 1
            assert res.submitted_episodes == 1
            assert res.filled_episodes == 1
            ep = res.episodes[0]
            assert ep.side == exp_side
            assert ep.spot_regime == exp_regime
            assert ep.exit_status == "TIME_EXITED"
            assert ep.planned_risk > ZERO
            assert ep.filled_risk > ZERO
            assert ep.fees > ZERO

    # Independent side filtering: long-only rejects short continuation.
    tape_short, cal = _build_synthetic_tape(shocks={shock_idx: (-0.030, -0.020, -0.019)})
    src = InMemoryTapeSource({"ETHUSDT": tape_short})
    res_long_only = evaluate_oi_deleveraging(
        src,
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal,
        config=PolicyConfig(allowed_sides=(1,)),
    )
    assert res_long_only.distinct_episodes == 0
    assert any(s.disposition == "FLAT_SIDE_FILTERED" for s in res_long_only.signals)


def test_paired_same_information_controls_and_price_dislocation_sweep() -> None:
    """Verify price-displacement-only, OI-shock-only, cash controls, and spot confirmation sweep."""
    # Case A: Perp displacement + spot dislocation WITHOUT OI contraction.
    tape_no_oi, cal = _build_synthetic_tape(shocks={313: (0.0, -0.020, -0.002)})
    paired_a = run_paired_comparison(
        InMemoryTapeSource({"ETHUSDT": tape_no_oi}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal,
    )
    assert paired_a.candidate.distinct_episodes == 0
    assert paired_a.oi_shock_revert.distinct_episodes == 0
    assert paired_a.oi_shock_continue.distinct_episodes == 0
    assert paired_a.price_displacement_only.distinct_episodes == 1
    assert paired_a.price_displacement_only.episodes[0].side == 1
    assert paired_a.cash.final_nav == paired_a.cash.initial_cash
    assert paired_a.cash.total_fees == ZERO

    # Case B: OI contraction + perp down-shock + spot confirmation => candidate shorts,
    # OI-shock-revert longs, OI-shock-continue shorts, cash flat.
    tape_conf, cal = _build_synthetic_tape(shocks={313: (-0.030, -0.020, -0.019)})
    paired_b = run_paired_comparison(
        InMemoryTapeSource({"ETHUSDT": tape_conf}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal,
    )
    assert paired_b.candidate.episodes[0].side == -1
    assert paired_b.oi_shock_revert.episodes[0].side == 1
    assert paired_b.oi_shock_continue.episodes[0].side == -1
    assert paired_b.price_displacement_only.episodes[0].side == -1
    assert paired_b.cash.submitted_episodes == 0

    # Sweep spot return from 0% (pure dislocation) to 100% (full confirmation) on identical perp/OI shock.
    regimes = []
    dislocations = []
    for ratio in (0.0, 0.30, 0.60, 0.85, 1.0):
        tape_sw, cal_sw = _build_synthetic_tape(shocks={313: (-0.030, -0.020, -0.020 * ratio)})
        res_sw = evaluate_oi_deleveraging(
            InMemoryTapeSource({"ETHUSDT": tape_sw}),
            "ETHUSDT",
            EvalPath(oi_lag_ms=5 * MINUTE),
            cal_sw,
        )
        t_dec = BASE_MS + 315 * BAR_MS
        st = next(s for s in res_sw.states if s.decision_ms == t_dec)
        regimes.append(st.spot_regime)
        assert st.dislocation_bps is not None
        dislocations.append(st.dislocation_bps)

    assert regimes == [
        "SPOT_UNCONFIRMED",
        "SPOT_UNCONFIRMED",
        "NEUTRAL",
        "SPOT_CONFIRMED",
        "SPOT_CONFIRMED",
    ]
    # Dislocation strictly decreases as spot confirmation increases.
    assert all(dislocations[i] > dislocations[i + 1] for i in range(len(dislocations) - 1))


def test_delayed_oi_availability_5m_10m_15m_and_prefix_invariance() -> None:
    """Verify +5/+10/+15m lag reconstruction shifts decision clock cleanly and preserves prefix invariance."""
    # Shock ends at bar 313 (create_time_ms = BASE_MS + 314*5m).
    # Under +5m lag: available at BASE_MS + 315*5m (exact 15m decision clock t0).
    # Under +10m lag: available at BASE_MS + 316*5m -> NOT visible at t0!
    # Under +15m lag: available at BASE_MS + 317*5m -> NOT visible at t0!
    # Put a shock at bar 312 (create_time_ms = BASE_MS + 313*5m): visible at t0 under +10m (313+2=315)!
    # Put a shock at bar 311 (create_time_ms = BASE_MS + 312*5m): visible at t0 under +15m (312+3=315)!
    t0 = BASE_MS + 315 * BAR_MS
    tape, cal = _build_synthetic_tape(
        shocks={313: (-0.030, -0.020, -0.002)},
        post_drift={314: 0.015, 315: 0.010},  # rebound happens during release lag!
    )
    src = InMemoryTapeSource({"ETHUSDT": tape})

    res_5m = evaluate_oi_deleveraging(src, "ETHUSDT", EvalPath(oi_lag_ms=5 * MINUTE), cal)
    res_10m = evaluate_oi_deleveraging(src, "ETHUSDT", EvalPath(oi_lag_ms=10 * MINUTE), cal)
    res_15m = evaluate_oi_deleveraging(src, "ETHUSDT", EvalPath(oi_lag_ms=15 * MINUTE), cal)

    # Under +5m lag, shock at u = t0 - 5m is observed at t0 and has positive lag_drift_perp.
    st_5m = next(s for s in res_5m.states if s.decision_ms == t0)
    assert st_5m.shock_end_ms == t0 - 5 * MINUTE
    assert st_5m.oi_available_ms == t0
    assert st_5m.delta_oi_log is not None and st_5m.delta_oi_log < -0.025
    assert st_5m.lag_drift_perp is not None and st_5m.lag_drift_perp > 0.010
    assert res_5m.episodes[0].origin_ms == t0

    # Under +5m, +10m, +15m, shock bars (311, 312, 313) become visible progressively:
    # +5m sees all 3 bars (~ -0.030), +10m sees first 2 bars (~ -0.020), +15m sees only bar 311 (~ -0.010).
    st_10m = next(s for s in res_10m.states if s.decision_ms == t0)
    st_15m = next(s for s in res_15m.states if s.decision_ms == t0)
    assert st_10m.shock_end_ms == t0 - 10 * MINUTE
    assert st_15m.shock_end_ms == t0 - 15 * MINUTE
    assert st_10m.oi_available_ms == t0
    assert st_15m.oi_available_ms == t0
    assert st_5m.delta_oi_log is not None
    assert st_10m.delta_oi_log is not None
    assert st_15m.delta_oi_log is not None
    assert st_5m.delta_oi_log < st_10m.delta_oi_log < st_15m.delta_oi_log

    # Furthermore, a single-bar OI drop placed strictly at bar 313 is 100% invisible at t0 under +10m and +15m!
    tape_impulse, cal_imp = _build_synthetic_tape(post_drift={})
    oi_mut = list(tape_impulse.oi_raw)
    ct_313, val_313, av_313 = oi_mut[313]
    oi_mut[313] = (ct_313, val_313 * 0.96, av_313)
    tape_imp2 = SyntheticMarketTape(
        symbol=tape_impulse.symbol,
        perp_bars=tape_impulse.perp_bars,
        spot_bars=tape_impulse.spot_bars,
        mark_bars=tape_impulse.mark_bars,
        oi_raw=tuple(oi_mut),
    )
    src_imp = InMemoryTapeSource({"ETHUSDT": tape_imp2})
    r5_imp = evaluate_oi_deleveraging(src_imp, "ETHUSDT", EvalPath(oi_lag_ms=5 * MINUTE), cal_imp)
    r10_imp = evaluate_oi_deleveraging(src_imp, "ETHUSDT", EvalPath(oi_lag_ms=10 * MINUTE), cal_imp)
    r15_imp = evaluate_oi_deleveraging(src_imp, "ETHUSDT", EvalPath(oi_lag_ms=15 * MINUTE), cal_imp)
    s5_imp = next(s for s in r5_imp.states if s.decision_ms == t0)
    s10_imp = next(s for s in r10_imp.states if s.decision_ms == t0)
    s15_imp = next(s for s in r15_imp.states if s.decision_ms == t0)
    assert s5_imp.delta_oi_log is not None and s5_imp.delta_oi_log < -0.035
    assert s10_imp.delta_oi_log is not None and abs(s10_imp.delta_oi_log) < 0.005
    assert s15_imp.delta_oi_log is not None and abs(s15_imp.delta_oi_log) < 0.005

    # Prefix invariance: truncating tape to any earlier cutoff yields bit-identical states up to cutoff.
    sliced_tape = src.get_tape("ETHUSDT", cal.warmup_start_ms, cal.end_ms)
    full_oi = rebuild_oi_samples(sliced_tape.oi_raw, lag_ms=5 * MINUTE, cutoff_ms=cal.end_ms)
    dec_times = tuple(s.decision_ms for s in res_5m.states)
    mid_idx = len(dec_times) // 2
    mid_ms = dec_times[mid_idx]
    pref_states = build_causal_states(
        symbol="ETHUSDT",
        perp_bars=tuple(b for b in sliced_tape.perp_bars if b.available_ms <= mid_ms),
        spot_bars=tuple(b for b in sliced_tape.spot_bars if b.available_ms <= mid_ms),
        mark_bars=tuple(b for b in sliced_tape.mark_bars if b.available_ms <= mid_ms),
        oi_samples=tuple(x for x in full_oi if x.available_ms <= mid_ms),
        oi_lag_ms=5 * MINUTE,
        decision_times_ms=dec_times[: mid_idx + 1],
    )
    assert pref_states == res_5m.states[: mid_idx + 1]

    # Reject forbidden OI ratio/value columns cleanly.
    bad_df = pd.DataFrame(
        {
            "create_time_ms": [BASE_MS, BASE_MS + BAR_MS],
            "available_ms": [BASE_MS + BAR_MS, BASE_MS + 2 * BAR_MS],
            "sum_open_interest": [100.0, 99.0],
            "count_toptrader_long_short_ratio": [1.2, 1.1],
        }
    )
    bad_stream = project_memory_stream(
        bad_df,
        instrument="ETHUSDT",
        dataset="oi_metrics",
        frame="5m",
        start_ms=BASE_MS,
        end_ms=BASE_MS + 4 * BAR_MS,
    )
    with pytest.raises(ResearchError, match="Forbidden OI value/ratio"):
        oi_samples_from_stream(bad_stream, lag_ms=5 * MINUTE)


def test_missing_oi_125bar_gap_stale_oi_and_spot_halt() -> None:
    """Verify 125-bar OI gap, stale flat-line OI, and 16-bar spot halt block spurious triggers."""
    # 1) 125-bar OI gap (mirroring 2024-02-16) followed immediately by a jump shock.
    gap_indices = set(range(180, 305))  # 125 missing 5m OI bars
    tape_gap, cal_gap = _build_synthetic_tape(
        n_5m_bars=480,
        missing_oi_indices=gap_indices,
        shocks={
            308: (-0.040, -0.025, -0.002)
        },  # right after gap resumes => blocked by post-gap warmup!
    )
    res_gap = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_gap}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_gap,
    )
    statuses = {s.status for s in res_gap.states}
    assert "MISSING_OI" in statuses
    assert "POST_GAP_WARMUP" in statuses
    assert res_gap.distinct_episodes == 0

    # 2) Stale flat-line OI for 8 consecutive 5m bars followed by abrupt unfreeze drop.
    tape_stale, cal_stale = _build_synthetic_tape(
        stale_oi_range=(303, 310),
        shocks={313: (-0.040, -0.025, -0.002)},
    )
    res_stale = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_stale}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_stale,
    )
    assert any(s.status == "STALE_OI" for s in res_stale.states)
    assert res_stale.distinct_episodes == 0

    # 3) 16-bar 5m spot halt (mirroring 2023-03-24) with shock during halt and immediate post-halt bar.
    halt_indices = set(range(305, 321))  # 16 missing 5m spot bars
    tape_halt, cal_halt = _build_synthetic_tape(
        missing_spot_indices=halt_indices,
        shocks={313: (-0.040, -0.025, 0.0), 322: (-0.040, -0.025, -0.002)},
    )
    res_halt = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_halt}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_halt,
    )
    halt_statuses = {s.status for s in res_halt.states}
    assert "MISSING_SPOT" in halt_statuses
    assert "POST_GAP_WARMUP" in halt_statuses
    assert res_halt.distinct_episodes == 0


def test_event_deduplication_and_overlapping_occupancy_displacement() -> None:
    """Verify refractory cooldown de-duplication and account-level occupancy displacement."""
    # 1) Multi-bar cascade: 3 consecutive 15m shocks at bars 313, 316, 319 -> 1 episode, 2 suppressed.
    tape_cascade, cal = _build_synthetic_tape(
        shocks={
            313: (-0.030, -0.020, -0.002),
            316: (-0.030, -0.020, -0.002),
            319: (-0.030, -0.020, -0.002),
        }
    )
    res_dedup = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_cascade}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal,
    )
    assert res_dedup.distinct_episodes == 1
    assert res_dedup.submitted_episodes == 1
    assert res_dedup.suppressed_cooldown_count == 2
    assert res_dedup.episodes[0].suppressed_children == 2

    # 2) Short cooldown (30m) < hold horizon (2h): second distinct UP-shock arrives while LONG episode 1
    # is still open (in-the-money, not stopped out) -> recorded as displaced_occupied_count == 1.
    tape_overlap, cal_ov = _build_synthetic_tape(
        shocks={
            313: (-0.030, -0.020, -0.002),  # LONG reversion
            325: (-0.030, +0.020, +0.019),  # 1 hour later, favorable move so episode 1 stays open!
        }
    )
    res_ov = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_overlap}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_ov,
        config=PolicyConfig(cooldown_ms=30 * MINUTE),
    )
    assert res_ov.distinct_episodes == 2
    assert res_ov.submitted_episodes == 1
    assert res_ov.displaced_occupied_count == 1
    assert res_ov.reconciliation_error == ZERO


def test_funding_ambiguity_two_paths_and_sol_cadence_off_grid() -> None:
    """Verify PROTECTIVE_FIRST vs FUNDING_FIRST collision divergence and SOL 0.001 tick / 2h cadence."""
    # 1) Exact trade/funding collision when stop triggers on a LONG reversion position.
    shock_idx = (
        313  # decision at t0 = BASE_MS + 315*5m, fills at bar 315 (close_ms = BASE_MS + 316*5m)
    )
    stop_bar_idx = 318  # close_ms = BASE_MS + 319*5m
    stop_bar_close_ms = BASE_MS + (stop_bar_idx + 1) * BAR_MS

    tape_amb, cal_amb = _build_synthetic_tape(
        shocks={shock_idx: (-0.030, -0.020, -0.002)},
        post_drift={stop_bar_idx: -0.040},  # plunges through protective stop!
        funding_events=(
            FundingEvent(
                time_ms=stop_bar_close_ms, rate=Decimal("0.01")
            ),  # 1% coupon on exact stop bar!
        ),
    )
    src_amb = InMemoryTapeSource({"ETHUSDT": tape_amb})
    res_prot = evaluate_oi_deleveraging(
        src_amb,
        "ETHUSDT",
        EvalPath(
            oi_lag_ms=5 * MINUTE,
            funding_ordering="PROTECTIVE_FIRST",
            include_intrabar_mark_stress=False,
        ),
        cal_amb,
    )
    res_fund = evaluate_oi_deleveraging(
        src_amb,
        "ETHUSDT",
        EvalPath(
            oi_lag_ms=5 * MINUTE,
            funding_ordering="FUNDING_FIRST",
            include_intrabar_mark_stress=False,
        ),
        cal_amb,
    )

    assert res_prot.reconciliation_error == ZERO
    assert res_fund.reconciliation_error == ZERO
    assert res_prot.episodes[0].exit_status == "STOPPED"
    assert res_fund.episodes[0].exit_status == "STOPPED"
    # PROTECTIVE_FIRST closes position before settlement => 0 funding paid; FUNDING_FIRST pays on full qty!
    assert res_prot.total_funding == ZERO
    assert res_fund.total_funding < ZERO
    assert res_prot.final_nav > res_fund.final_nav

    # 2) SOLUSDT off-grid (+17ms) 2h/4h/8h funding cadence + raw 0.001 price precision without rounding.
    entry_close_ms = BASE_MS + 316 * BAR_MS
    sol_funding = (
        FundingEvent(time_ms=entry_close_ms + 17, rate=Decimal("0.0005"), interval_hours=4),
        FundingEvent(
            time_ms=entry_close_ms + 2 * HOUR + 12, rate=Decimal("-0.0003"), interval_hours=2
        ),
    )
    tape_sol, cal_sol = _build_synthetic_tape(
        symbol="SOLUSDT",
        base_price=13.425,
        shocks={shock_idx: (-0.030, -0.020, -0.002)},
        funding_events=sol_funding,
    )
    res_sol = evaluate_oi_deleveraging(
        InMemoryTapeSource({"SOLUSDT": tape_sol}),
        "SOLUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_sol,
    )
    assert res_sol.reconciliation_error == ZERO
    assert res_sol.funding_coupons_seen == 2
    assert res_sol.total_funding != ZERO
    # Verify exact off-grid timestamps survived without snapping.
    funding_step_times = [
        s.record.time_ms for s in res_sol.steps if any(p.phase == "FUNDING" for p in s.postings)
    ]
    assert funding_step_times == [entry_close_ms + 17, entry_close_ms + 2 * HOUR + 12]


def test_capacity_partial_fills_cancel_race_and_residual_protection() -> None:
    """Verify partial entry, cancel race with ExtraPrint, unfilled cancel, partial stop & partial exit."""
    shock_idx = 313
    t0 = BASE_MS + 315 * BAR_MS
    entry_bar_close = t0 + BAR_MS  # BASE_MS + 316*5m

    # 1) Partial fill racing delayed cancellation (cancel_ms = 5m, ExtraPrint at entry_bar_close + 2m).
    extra_ts = entry_bar_close + 2 * MINUTE
    tape_race, cal_race = _build_synthetic_tape(
        shocks={shock_idx: (-0.030, -0.020, -0.002)},
        capacity_override={entry_bar_close: Decimal("0.200")},  # partial fill on bar 1
        extra_prints=(
            ExtraPrint(
                time_ms=extra_ts,
                mark=Decimal("1960.00"),
                trade=Decimal("1960.00"),
                capacity=Decimal("0.300"),  # second partial fill BEFORE cancel becomes effective!
            ),
        ),
    )
    res_race = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_race}),
        "ETHUSDT",
        EvalPath(
            oi_lag_ms=5 * MINUTE,
            cancel_ms_override=BAR_MS,  # cancel requested at t0+5m becomes effective at t0+10m
        ),
        cal_race,
    )
    assert res_race.reconciliation_error == ZERO
    ep_race = res_race.episodes[0]
    assert ep_race.requested_qty > Decimal("0.500")
    assert ep_race.filled_qty == Decimal("0.500")  # 0.200 + 0.300 raced before cancel!
    assert res_race.partial_episodes == 1
    assert ep_race.exit_status == "TIME_EXITED"

    # 2) Zero entry bar capacity => UNFILLED_CANCELLED with 0 P&L, 0 net R, planned_risk > 0.
    tape_zero, cal_zero = _build_synthetic_tape(
        shocks={shock_idx: (-0.030, -0.020, -0.002)},
        capacity_override={entry_bar_close: ZERO},
    )
    res_zero = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_zero}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_zero,
    )
    assert res_zero.unfilled_cancelled_episodes == 1
    assert res_zero.episodes[0].net_pnl == ZERO
    assert res_zero.episodes[0].net_r == ZERO
    assert res_zero.episodes[0].planned_risk > ZERO
    assert res_zero.episodes[0].filled_risk == ZERO

    # 3) Partial protective stop fill: stop triggers on bar 318 with small capacity, residual exits on bar 319.
    stop_bar_close = BASE_MS + 319 * BAR_MS
    tape_pstop, cal_pstop = _build_synthetic_tape(
        shocks={shock_idx: (-0.030, -0.020, -0.002)},
        post_drift={318: -0.040},
        capacity_override={stop_bar_close: Decimal("0.200")},
    )
    res_pstop = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_pstop}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE, include_intrabar_mark_stress=False),
        cal_pstop,
    )
    prot_postings = [p for st in res_pstop.steps for p in st.postings if p.phase == "PROTECTIVE"]
    assert len(prot_postings) == 2  # initial partial protective fill + residual protective fill!
    assert res_pstop.episodes[0].exit_status == "STOPPED"
    assert res_pstop.reconciliation_error == ZERO

    # 4) Partial time-exit fill: exit at t0 + 2h only fills 0.200, residual exits on next bar.
    exit_bar_close = t0 + 2 * HOUR + BAR_MS
    tape_pexit, cal_pexit = _build_synthetic_tape(
        shocks={shock_idx: (-0.030, -0.020, -0.002)},
        capacity_override={exit_bar_close: Decimal("0.200")},
    )
    res_pexit = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_pexit}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_pexit,
    )
    exit_postings = [p for st in res_pexit.steps for p in st.postings if p.phase == "EXIT"]
    assert len(exit_postings) == 2
    assert res_pexit.episodes[0].exit_status == "TIME_EXITED"
    assert res_pexit.reconciliation_error == ZERO


def test_terminal_cutoff_intrabar_adverse_mark_insolvency_and_unsampled_stop() -> None:
    """Verify TERMINAL close, intrabar adverse mark liquidation, gap insolvency, and unsampled stop flag."""
    # 1) Terminal close: open position 30m before terminal_bar_ms -> TERMINAL posting closes it cleanly.
    tape_term, cal_base = _build_synthetic_tape(
        n_5m_bars=330,
        shocks={313: (-0.030, -0.020, -0.002)},  # t0 = 315*5m, terminal = 329*5m (< 2h later)
    )
    cal_term = DevCalendar(
        warmup_start_ms=cal_base.warmup_start_ms,
        active_start_ms=cal_base.active_start_ms,
        end_ms=cal_base.end_ms,
        terminal_bar_ms=cal_base.terminal_bar_ms,
        last_origin_ms_override=BASE_MS + 320 * BAR_MS,
    )
    res_term = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_term}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_term,
    )
    assert res_term.reconciliation_error == ZERO
    assert res_term.episodes[0].exit_status == "TERMINAL_CLOSED"
    assert any(p.phase == "TERMINAL" for p in res_term.steps[-1].postings)

    # 2) Intrabar adverse mark breaches maintenance despite recovered close => solvent FORCED liquidation!
    # At 3x gross notional (feasible under 20% IM = 5x max), a -29.6% intrabar mark_low (1380.00) on bar 317
    # breaches 5% maintenance margin while leaving positive NAV after forced gap, even though close recovers!
    tape_insolv, cal_insolv = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks={313: (-0.030, -0.020, -0.002)},
        mark_low_override={317: Decimal("1365.00")},
    )
    lev_cfg = PolicyConfig(
        risk_budget_frac=Decimal("0.20"),
        max_gross_notional_frac=Decimal("3.0"),
    )
    res_insolv = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_insolv}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE, include_intrabar_mark_stress=True),
        cal_insolv,
        config=lev_cfg,
    )
    assert res_insolv.forced_liquidations == 1
    assert res_insolv.insolvent is False
    assert res_insolv.final_nav > ZERO
    assert res_insolv.episodes[0].exit_status == "FORCED_LIQUIDATED"
    assert res_insolv.reconciliation_error == ZERO

    # Extreme mark gap on 3x short (+60% gap up) drives NAV <= 0 => gap insolvency retaining deficit!
    tape_short_gap, cal_sg = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks={313: (-0.030, -0.020, -0.019)},  # SHORT continuation
        post_drift={317: 0.60},  # +82% gap up against 3x short => nav <= 0 insolvency!
    )
    res_sg = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_short_gap}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_sg,
        config=lev_cfg,
    )
    assert res_sg.insolvent is True
    assert res_sg.final_nav <= ZERO
    assert res_sg.episodes[0].exit_status == "INSOLVENT"
    assert res_sg.reconciliation_error == ZERO

    # Margin rejection when requested gross exposure exceeds initial margin + fee/impact reservation.
    over_im_cfg = PolicyConfig(
        risk_budget_frac=Decimal("0.50"),
        max_gross_notional_frac=Decimal("5.5"),  # > 5x max allowed by 20% IM -> REJECTED_MARGIN
    )
    tape_rej, cal_rej = _build_synthetic_tape(shocks={313: (-0.030, -0.020, -0.002)})
    res_rej = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_rej}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_rej,
        config=over_im_cfg,
    )
    assert res_rej.rejected_episodes == 1
    assert res_rej.episodes[0].exit_status == "REJECTED_MARGIN"
    assert res_rej.reconciliation_error == ZERO

    # 3) R2 D-P1-01: Recovered intrabar stop crossing (perp_low dips below stop while perp_close
    # recovers above stop) now executes as an actual S1 PROTECTIVE stop at the adverse extreme
    # rather than leaving the touch unexecuted in unsampled_stop_crossings (replaces R1 diagnostic-only check).
    tape_unsamp, cal_unsamp = _build_synthetic_tape(
        shocks={313: (-0.030, -0.020, -0.002)},  # LONG reversion (~1960 entry, stop ~1945)
        perp_low_override={317: Decimal("1850.00")},  # intrabar wick below stop, close stays ~1960
    )
    res_unsamp = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_unsamp}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE, include_intrabar_mark_stress=False),
        cal_unsamp,
    )
    assert res_unsamp.intrabar_stop_triggers == 1
    assert res_unsamp.unsampled_stop_crossings == 0
    assert res_unsamp.episodes[0].exit_status == "STOPPED"
    assert res_unsamp.reconciliation_error == ZERO
    assert len(res_unsamp.daily_nav) >= 1


def test_preflight_and_synthetic_boundaries_fail_closed() -> None:
    """Verify non-SYNTHETIC rejection, preflight span/cutoff guards, and zero lifecycle import."""
    # 1) Non-SYNTHETIC tape quality fails closed in offline engineering evaluator.
    tape, _ = _build_synthetic_tape()
    with pytest.raises(ResearchError, match="SYNTHETIC"):
        SyntheticMarketTape(
            symbol=tape.symbol,
            perp_bars=tape.perp_bars,
            spot_bars=tape.spot_bars,
            mark_bars=tape.mark_bars,
            oi_raw=tape.oi_raw,
            quality="HISTORICAL_DEV",
        )

    # 2) Preflight rejects windows wider than MAX_PREFLIGHT_SPAN_MS (no whole-history scans).
    with pytest.raises(ResearchError, match="MAX_PREFLIGHT_SPAN_MS"):
        oi_preflight.DiagnosticWindow(
            name="too_wide",
            symbols=("BTCUSDT",),
            read_start_ms=BASE_MS,
            active_start_ms=BASE_MS + DAY,
            end_ms=BASE_MS + 30 * DAY,
        )

    # 3) Preflight rejects Holdout cutoff crossing.
    with pytest.raises(LookaheadError):
        oi_preflight.DiagnosticWindow(
            name="post_cutoff",
            symbols=("BTCUSDT",),
            read_start_ms=DEV_CUTOFF_MS - DAY,
            active_start_ms=DEV_CUTOFF_MS - 12 * HOUR,
            end_ms=DEV_CUTOFF_MS + DAY,
        )

    # 4) Preflight module never imports lifecycle replay or P&L machinery.
    assert not hasattr(oi_preflight, "replay")
    assert not hasattr(oi_preflight, "evaluate_oi_deleveraging")


def test_detect_policy_signals_cash_and_submodes() -> None:
    """Verify CANDIDATE_CONFIRMED_ONLY and CANDIDATE_UNCONFIRMED_ONLY submodes decompose cleanly."""
    tape_conf, cal = _build_synthetic_tape(shocks={313: (-0.030, -0.020, -0.019)})
    src = InMemoryTapeSource({"ETHUSDT": tape_conf})
    path = EvalPath(oi_lag_ms=5 * MINUTE)

    res_conf_only = evaluate_oi_deleveraging(
        src, "ETHUSDT", path, cal, policy_kind="CANDIDATE_CONFIRMED_ONLY"
    )
    res_unconf_only = evaluate_oi_deleveraging(
        src, "ETHUSDT", path, cal, policy_kind="CANDIDATE_UNCONFIRMED_ONLY"
    )
    assert res_conf_only.distinct_episodes == 1
    assert res_unconf_only.distinct_episodes == 0

    # Verify detect_policy_signals directly matches CASH always flat.
    cash_sigs = detect_policy_signals(res_conf_only.states, policy_kind="CONTROL_CASH")
    assert all(s.side == 0 for s in cash_sigs)


def test_core3_independent_specs_and_btc_early_001_grid() -> None:
    """Verify Core-3 run independently with BTC 0.01 raw / 0.10 stop tick & SOL 0.001 raw / 0.01 stop tick."""
    # BTCUSDT with early-2022 0.01 price precision (e.g. 42315.47) and 0.10 stop tick rounding.
    btc_tape, btc_cal = _build_synthetic_tape(
        symbol="BTCUSDT",
        n_5m_bars=520,
        base_price=42315.47,
        volume_per_bar=Decimal("200"),
        shocks={
            313: (-0.030, -0.020, -0.019),  # confirmed down -> SHORT continuation
            373: (
                -0.030,
                -0.020,
                -0.002,
            ),  # unconfirmed down -> LONG reversion (5h later, outside cooldown)
        },
    )
    res_btc = evaluate_oi_deleveraging(
        InMemoryTapeSource({"BTCUSDT": btc_tape}),
        "BTCUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE, cost_regime="ADVERSE"),
        btc_cal,
    )
    assert res_btc.reconciliation_error == ZERO
    assert res_btc.distinct_episodes == 2
    assert res_btc.submitted_episodes == 2
    assert [e.side for e in res_btc.episodes] == [-1, 1]
    assert [e.spot_regime for e in res_btc.episodes] == ["SPOT_CONFIRMED", "SPOT_UNCONFIRMED"]
    # Verify all submitted stops adhered to BTC 0.10 order tick even though raw bar prices use 0.01!
    for step in res_btc.steps:
        if step.state.stop is not None:
            assert step.state.stop % Decimal("0.10") == ZERO

    # Verify SOLUSDT qualification flags explicitly distinguish 5m proxy vs 1m / verified venue terms.
    sol_spec = CORE3_SPECS["SOLUSDT"]
    assert sol_spec.supported_5m_proxy is True
    assert sol_spec.supported_1m is False
    assert sol_spec.supported_verified_venue_terms is False
    assert sol_spec.has_funding_cadence_transitions is True


def test_r2_dp101_long_and_short_recovered_wick_and_controls() -> None:
    """D-P1-01: Long and short recovered stop wicks trigger S1 protective fills for candidate and controls."""
    shock_long = {313: (-0.030, -0.020, -0.002)}  # LONG reversion
    base_l, cal_l = _build_synthetic_tape(volume_per_bar=Decimal("50000"), shocks=shock_long)
    wick_l, _ = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock_long,
        perp_low_override={317: Decimal("1850.00")},
    )
    path = EvalPath(oi_lag_ms=5 * MINUTE)
    paired_base_l = run_paired_comparison(
        InMemoryTapeSource({"ETHUSDT": base_l}), "ETHUSDT", path, cal_l
    )
    paired_wick_l = run_paired_comparison(
        InMemoryTapeSource({"ETHUSDT": wick_l}), "ETHUSDT", path, cal_l
    )

    assert paired_base_l.primary_comparison_valid is True
    assert paired_wick_l.primary_comparison_valid is True

    # Candidate LONG: recovered wick generates PROTECTIVE posting at 1850.00 and changes net R economically.
    assert paired_base_l.candidate.episodes[0].exit_status == "TIME_EXITED"
    assert paired_wick_l.candidate.episodes[0].exit_status == "STOPPED"
    assert paired_wick_l.candidate.intrabar_stop_triggers == 1
    assert paired_wick_l.candidate.unsampled_stop_crossings == 0
    prot_l = [
        p for s in paired_wick_l.candidate.steps for p in s.postings if p.phase == "PROTECTIVE"
    ]
    assert len(prot_l) == 1
    assert prot_l[0].reference == Decimal("1850.00")
    assert paired_wick_l.candidate.episodes[0].net_r is not None
    assert paired_base_l.candidate.episodes[0].net_r is not None
    assert paired_wick_l.candidate.episodes[0].net_r < paired_base_l.candidate.episodes[0].net_r
    assert paired_wick_l.candidate.reconciliation_error == ZERO

    # Same-information controls taking the same LONG side (price_displacement_only & oi_shock_revert)
    # obey the exact same intrabar protective rule.
    for ctrl in (paired_wick_l.price_displacement_only, paired_wick_l.oi_shock_revert):
        assert ctrl.episodes[0].exit_status == "STOPPED"
        assert ctrl.intrabar_stop_triggers == 1
        assert ctrl.unsampled_stop_crossings == 0
        assert ctrl.reconciliation_error == ZERO

    # SHORT continuation with recovered upside wick above short stop (perp_high = 2100.00).
    shock_short = {313: (-0.030, -0.020, -0.019)}  # SHORT continuation
    base_s, cal_s = _build_synthetic_tape(volume_per_bar=Decimal("50000"), shocks=shock_short)
    wick_s, _ = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock_short,
        perp_high_override={317: Decimal("2100.00")},
    )
    res_base_s = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": base_s}), "ETHUSDT", path, cal_s
    )
    res_wick_s = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": wick_s}), "ETHUSDT", path, cal_s
    )
    assert res_base_s.episodes[0].side == -1
    assert res_base_s.episodes[0].exit_status == "TIME_EXITED"
    assert res_wick_s.episodes[0].exit_status == "STOPPED"
    assert res_wick_s.intrabar_stop_triggers == 1
    assert res_wick_s.unsampled_stop_crossings == 0
    prot_s = [p for s in res_wick_s.steps for p in s.postings if p.phase == "PROTECTIVE"]
    assert len(prot_s) == 1
    assert prot_s[0].reference == Decimal("2100.00")
    assert res_wick_s.episodes[0].net_r is not None
    assert res_base_s.episodes[0].net_r is not None
    assert res_wick_s.episodes[0].net_r < res_base_s.episodes[0].net_r
    assert res_wick_s.reconciliation_error == ZERO


def test_r2_dp101_entry_boundary_and_partial_entry_residual_protection() -> None:
    """D-P1-01: No retrospective pre-entry wick; partial entry remainder expires and residual stays protected."""
    shock = {313: (-0.030, -0.020, -0.002)}  # decision t0 = 315*5m, fills at bar 315 close (316*5m)

    # 1) Pre-entry wick on bar 315 (entering bar 315 flat) must NOT stop out the order filling at bar 315 close!
    tape_pre, cal_pre = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        perp_low_override={315: Decimal("1800.00")},
    )
    res_pre = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_pre}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_pre,
    )
    assert res_pre.intrabar_stop_triggers == 0
    assert res_pre.unsampled_stop_crossings == 0
    assert res_pre.episodes[0].exit_status == "TIME_EXITED"
    assert res_pre.reconciliation_error == ZERO

    # 2) Partial entry fill on bar 315 (0.200 filled, remainder still live due to delayed cancel_ms = 2*5m),
    # followed on bar 316 by a recovered stop wick (1850.00) with partial bar capacity (0.100):
    # - Entry remainder is expired ("STOP"),
    # - Bar 316 closes 0.100 via PROTECTIVE at 1850.00 (no double-counting of bar 316 capacity),
    # - Bar 317 closes the remaining 0.100 residual via PROTECTIVE.
    bar315_close = BASE_MS + 316 * BAR_MS
    bar316_close = BASE_MS + 317 * BAR_MS
    tape_part, cal_part = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        perp_low_override={316: Decimal("1850.00")},
        capacity_override={
            bar315_close: Decimal("0.200"),
            bar316_close: Decimal("0.100"),
        },
    )
    res_part = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_part}),
        "ETHUSDT",
        EvalPath(
            oi_lag_ms=5 * MINUTE,
            cancel_ms_override=2 * BAR_MS,
            include_intrabar_mark_stress=False,
        ),
        cal_part,
    )
    assert res_part.reconciliation_error == ZERO
    assert res_part.intrabar_stop_triggers == 1
    assert res_part.unsampled_stop_crossings == 0
    assert res_part.episodes[0].filled_qty == Decimal("0.200")
    assert res_part.episodes[0].exit_status == "STOPPED"
    prot_fills = [p for s in res_part.steps for p in s.postings if p.phase == "PROTECTIVE"]
    assert len(prot_fills) == 2
    assert prot_fills[0].delta == Decimal("-0.100")
    assert prot_fills[0].reference == Decimal("1850.00")
    assert prot_fills[1].delta == Decimal("-0.100")
    expired_entry = [
        fin
        for s in res_part.steps
        for fin in s.finished
        if fin.intent.key.endswith(":ENTRY") and fin.status == "STOP"
    ]
    assert len(expired_entry) == 1


def test_r2_dp101_ambiguous_intrabar_funding_stop_ordering_and_unsupported_multi_funding() -> None:
    """D-P1-01: Preserve PROTECTIVE_FIRST vs FUNDING_FIRST, exact settlement clocks, and availability."""
    shock = {313: (-0.030, -0.020, -0.002)}
    bar317_open = BASE_MS + 317 * BAR_MS
    bar317_close = BASE_MS + 318 * BAR_MS
    off_grid_ts = bar317_open + 17  # 17ms into bar 317 (off-grid settlement!)

    # 1) Off-grid funding inside recovered-wick bar 317: no fabricated timestamps, exact fe.time_ms,
    # explicit bar-close availability, distinct PROTECTIVE_FIRST vs FUNDING_FIRST outcomes.
    tape_off, cal_off = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        perp_low_override={317: Decimal("1850.00")},
        funding_events=(FundingEvent(time_ms=off_grid_ts, rate=Decimal("0.01")),),
    )
    src_off = InMemoryTapeSource({"ETHUSDT": tape_off})
    res_pf = evaluate_oi_deleveraging(
        src_off,
        "ETHUSDT",
        EvalPath(
            oi_lag_ms=5 * MINUTE,
            funding_ordering="PROTECTIVE_FIRST",
            include_intrabar_mark_stress=False,
        ),
        cal_off,
    )
    res_ff = evaluate_oi_deleveraging(
        src_off,
        "ETHUSDT",
        EvalPath(
            oi_lag_ms=5 * MINUTE,
            funding_ordering="FUNDING_FIRST",
            include_intrabar_mark_stress=False,
        ),
        cal_off,
    )
    assert res_pf.reconciliation_error == ZERO
    assert res_ff.reconciliation_error == ZERO
    assert res_pf.episodes[0].exit_status == "STOPPED"
    assert res_ff.episodes[0].exit_status == "STOPPED"
    assert res_pf.total_funding == ZERO
    assert res_ff.total_funding < ZERO
    assert res_pf.final_nav > res_ff.final_nav

    # Verify exact original settlement timestamp and bar-close availability on PROTECTIVE_FIRST collision record.
    pf_fund_steps = [s for s in res_pf.steps if any(p.phase == "FUNDING" for p in s.postings)]
    assert len(pf_fund_steps) == 1
    assert pf_fund_steps[0].record.time_ms == off_grid_ts
    assert pf_fund_steps[0].record.available_ms == bar317_close

    # 2) On-grid funding at bar317_close inside recovered-wick bar 317.
    tape_on, cal_on = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        perp_low_override={317: Decimal("1850.00")},
        funding_events=(FundingEvent(time_ms=bar317_close, rate=Decimal("0.01")),),
    )
    src_on = InMemoryTapeSource({"ETHUSDT": tape_on})
    res_on_pf = evaluate_oi_deleveraging(
        src_on,
        "ETHUSDT",
        EvalPath(
            oi_lag_ms=5 * MINUTE,
            funding_ordering="PROTECTIVE_FIRST",
            include_intrabar_mark_stress=False,
        ),
        cal_on,
    )
    res_on_ff = evaluate_oi_deleveraging(
        src_on,
        "ETHUSDT",
        EvalPath(
            oi_lag_ms=5 * MINUTE,
            funding_ordering="FUNDING_FIRST",
            include_intrabar_mark_stress=False,
        ),
        cal_on,
    )
    assert res_on_pf.total_funding == ZERO
    assert res_on_ff.total_funding < ZERO
    assert res_on_pf.final_nav > res_on_ff.final_nav

    # 3) Two funding settlements inside one wick bar cannot be resolved cleanly => UNSUPPORTED.
    tape_multi, cal_multi = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        perp_low_override={317: Decimal("1850.00")},
        funding_events=(
            FundingEvent(time_ms=bar317_open + 10, rate=Decimal("0.001")),
            FundingEvent(time_ms=bar317_open + 20, rate=Decimal("0.001")),
        ),
    )
    res_multi = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_multi}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_multi,
    )
    assert res_multi.path_supported is False
    assert res_multi.excluded_from_primary is True
    assert res_multi.unsupported_reason == "UNSUPPORTED_MULTI_FUNDING_INTRABAR_STOP"
    assert res_multi.net_r_per_origin is None


def test_r2_dp102_exposed_missing_mark_and_perp_and_paired_exclusion() -> None:
    """D-P1-02: Missing mark or missing perp intersecting open exposure invalidates path without splicing."""
    shock = {313: (-0.030, -0.020, -0.002)}
    gap_mark, cal = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        missing_mark_indices={317},
    )
    gap_perp, _ = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        missing_perp_indices={317},
    )
    path = EvalPath(oi_lag_ms=5 * MINUTE)

    res_mark = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": gap_mark}), "ETHUSDT", path, cal
    )
    assert res_mark.path_supported is False
    assert res_mark.excluded_from_primary is True
    assert res_mark.unsupported_reason == "EXPOSED_MISSING_MARK"
    assert res_mark.unsupported_gap_ms == BASE_MS + 318 * BAR_MS
    assert res_mark.missing_mark_bars == 1
    assert res_mark.missing_perp_bars == 0
    assert res_mark.exposed_gap_bars == 1
    assert res_mark.flat_gap_bars == 0
    assert res_mark.episodes[0].exit_status == "UNSUPPORTED_MISSING_MARK"
    assert res_mark.episodes[0].net_r is None
    assert res_mark.net_r_per_origin is None
    assert (
        res_mark.steps[-1].state.quantity > ZERO
    )  # open position preserved, no fabricated flatten!
    assert res_mark.reconciliation_error == ZERO

    res_perp = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": gap_perp}), "ETHUSDT", path, cal
    )
    assert res_perp.path_supported is False
    assert res_perp.excluded_from_primary is True
    assert res_perp.unsupported_reason == "EXPOSED_MISSING_PERP"
    assert res_perp.unsupported_gap_ms == BASE_MS + 318 * BAR_MS
    assert res_perp.missing_perp_bars == 1
    assert res_perp.missing_mark_bars == 0
    assert res_perp.exposed_gap_bars == 1
    assert res_perp.episodes[0].exit_status == "UNSUPPORTED_MISSING_PERP"
    assert res_perp.episodes[0].net_r is None
    assert res_perp.net_r_per_origin is None
    assert res_perp.steps[-1].state.quantity > ZERO
    assert res_perp.reconciliation_error == ZERO

    # Paired comparison excludes unsupported exposed policies while CASH remains flat and supported.
    paired = run_paired_comparison(InMemoryTapeSource({"ETHUSDT": gap_mark}), "ETHUSDT", path, cal)
    assert paired.primary_comparison_valid is False
    assert "candidate" in paired.excluded_policies
    assert "cash" not in paired.excluded_policies
    assert paired.cash.path_supported is True
    assert paired.cash.flat_gap_bars == 1


def test_r2_dp102_pending_order_gap_terminal_gap_and_funding_inside_gap() -> None:
    """D-P1-02: Live pending order gap, terminal bar gap, and funding inside exposed gap fail closed."""
    shock = {
        313: (-0.030, -0.020, -0.002)
    }  # entry submitted at t0 = bar 314 close (315*5m), fills bar 315

    # 1) Missing mark on bar 315 while entry order is LIVE and pending => EXPOSED_MISSING_MARK.
    tape_pend, cal_pend = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        missing_mark_indices={315},
    )
    res_pend = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_pend}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_pend,
    )
    assert res_pend.path_supported is False
    assert res_pend.unsupported_reason == "EXPOSED_MISSING_MARK"
    assert len(res_pend.steps[-1].state.orders) == 1
    assert res_pend.episodes[0].exit_status == "UNSUPPORTED_MISSING_MARK"
    assert res_pend.reconciliation_error == ZERO

    # 2) Missing mark on terminal bar while position is still open => TERMINAL_EXPOSED_MISSING_MARK.
    tape_tgap, cal_base = _build_synthetic_tape(
        n_5m_bars=330,
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        missing_mark_indices={328},  # index 328 has close_ms = BASE_MS + 329*5m == terminal_bar_ms!
    )
    cal_tgap = DevCalendar(
        warmup_start_ms=cal_base.warmup_start_ms,
        active_start_ms=cal_base.active_start_ms,
        end_ms=cal_base.end_ms,
        terminal_bar_ms=cal_base.terminal_bar_ms,
        last_origin_ms_override=BASE_MS + 320 * BAR_MS,
    )
    res_tgap = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_tgap}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_tgap,
    )
    assert res_tgap.path_supported is False
    assert res_tgap.unsupported_reason == "TERMINAL_EXPOSED_MISSING_MARK"
    assert res_tgap.steps[-1].state.quantity > ZERO
    assert res_tgap.reconciliation_error == ZERO

    # 3) Funding event inside an exposed missing-mark bar is excluded from the preserved pre-gap prefix.
    bar317_open = BASE_MS + 317 * BAR_MS
    tape_fgap, cal_fgap = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        missing_mark_indices={317},
        funding_events=(FundingEvent(time_ms=bar317_open + 17, rate=Decimal("0.01")),),
    )
    res_fgap = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_fgap}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_fgap,
    )
    assert res_fgap.path_supported is False
    assert res_fgap.unsupported_reason == "EXPOSED_MISSING_MARK"
    assert res_fgap.funding_coupons_seen == 0
    assert res_fgap.total_funding == ZERO
    assert res_fgap.reconciliation_error == ZERO


def test_r2_dp102_flat_gap_blocks_ineligible_and_permits_valid_recovery() -> None:
    """D-P1-02: Flat missing mark/perp bars block ineligible decisions and permit valid post-warmup recovery."""
    # Missing mark at bar 301 and missing perp at bar 302 while flat; genuine shock far later at bar 343.
    tape_flat, cal_flat = _build_synthetic_tape(
        n_5m_bars=460,
        volume_per_bar=Decimal("50000"),
        missing_mark_indices={301},
        missing_perp_indices={302},
        shocks={343: (-0.030, -0.020, -0.002)},
    )
    res_flat = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": tape_flat}),
        "ETHUSDT",
        EvalPath(oi_lag_ms=5 * MINUTE),
        cal_flat,
    )
    assert res_flat.path_supported is True
    assert res_flat.excluded_from_primary is False
    assert res_flat.missing_mark_bars == 1
    assert res_flat.missing_perp_bars == 1
    assert res_flat.flat_gap_bars == 2
    assert res_flat.exposed_gap_bars == 0
    statuses = {s.status for s in res_flat.states}
    assert "MISSING_MARK" in statuses
    assert "POST_GAP_WARMUP" in statuses
    assert res_flat.distinct_episodes == 1
    assert res_flat.filled_episodes == 1
    assert res_flat.episodes[0].exit_status == "TIME_EXITED"
    assert res_flat.reconciliation_error == ZERO


def test_r2_dp103_intermediate_stale_oi_shock_baseline_warmup_and_lags() -> None:
    """D-P1-03: Six-print stale run ending inside shock window blocks READY, baseline, and all OI lags."""
    shock = {313: (-0.030, -0.020, -0.002)}
    clean, cal = _build_synthetic_tape(n_5m_bars=480, volume_per_bar=Decimal("50000"), shocks=shock)

    # Inject Sol's exact 6-print stale OI run at slots 308..313 ending at u-5m (slot 313),
    # followed by a fresh 2% contraction at slot 314 (u).
    raw = list(clean.oi_raw)
    for i, row in enumerate(raw):
        slot = (row[0] - BASE_MS) // BAR_MS
        if 308 <= slot <= 313:
            raw[i] = (row[0], 1_000_000.0, row[2])
        elif slot == 314:
            raw[i] = (row[0], 980_000.0, row[2])
    stale_tape = replace(clean, oi_raw=tuple(raw))
    src = InMemoryTapeSource({"ETHUSDT": stale_tape})

    target = BASE_MS + 315 * BAR_MS
    for lag_ms in (5 * MINUTE, 10 * MINUTE, 15 * MINUTE):
        res = evaluate_oi_deleveraging(src, "ETHUSDT", EvalPath(oi_lag_ms=lag_ms), cal)
        assert res.distinct_episodes == 0
        assert res.reconciliation_error == ZERO

        # Verify strict prefix invariance on stale-contaminated tape across every lag.
        sliced = src.get_tape("ETHUSDT", cal.warmup_start_ms, cal.end_ms)
        full_oi = rebuild_oi_samples(sliced.oi_raw, lag_ms=lag_ms, cutoff_ms=cal.end_ms)
        dec_times = tuple(s.decision_ms for s in res.states)
        mid = len(dec_times) // 2
        mid_ms = dec_times[mid]
        pref = build_causal_states(
            symbol="ETHUSDT",
            perp_bars=tuple(b for b in sliced.perp_bars if b.available_ms <= mid_ms),
            spot_bars=tuple(b for b in sliced.spot_bars if b.available_ms <= mid_ms),
            mark_bars=tuple(b for b in sliced.mark_bars if b.available_ms <= mid_ms),
            oi_samples=tuple(x for x in full_oi if x.available_ms <= mid_ms),
            oi_lag_ms=lag_ms,
            decision_times_ms=dec_times[: mid + 1],
        )
        assert pref == res.states[: mid + 1]

    # Inspect +5m target slot and subsequent 4 post-gap warmup slots + baseline exclusion.
    res_5m = evaluate_oi_deleveraging(src, "ETHUSDT", EvalPath(oi_lag_ms=5 * MINUTE), cal)
    st_target = next(s for s in res_5m.states if s.decision_ms == target)
    assert st_target.status == "STALE_OI"
    assert st_target.stale_oi_streak == 6
    assert st_target.delta_oi_log is None
    assert is_oi_contraction_shock(st_target, DEFAULT_POLICY_CONFIG) is False

    # Next 4 contiguous 15m slots enter POST_GAP_WARMUP.
    for step_idx in range(1, DEFAULT_POLICY_CONFIG.post_gap_warmup_bars + 1):
        st_warm = next(s for s in res_5m.states if s.decision_ms == target + step_idx * 3 * BAR_MS)
        assert st_warm.status == "POST_GAP_WARMUP"

    # Later READY state must exclude the contaminated stale-unfreeze baseline slot from oi_hist.
    later_ms = target + 10 * 3 * BAR_MS
    st_later = next(s for s in res_5m.states if s.decision_ms == later_ms)
    assert st_later.status == "READY"
    assert st_later.oi_baseline_obs < DEFAULT_POLICY_CONFIG.baseline_window_bars


def test_r2_adapted_qa_adversarial_probes_pass() -> None:
    """Directly verify all three QA-SOL-R22-S2-ABDE-20261214 D-adversarial probes under corrected semantics."""
    shock = {313: (-0.030, -0.020, -0.002)}
    base, cal = _build_synthetic_tape(volume_per_bar=Decimal("50000"), shocks=shock)
    wick, _ = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        perp_low_override={317: Decimal("1850.00")},
    )
    gap_mark, _ = _build_synthetic_tape(
        volume_per_bar=Decimal("50000"),
        shocks=shock,
        missing_mark_indices={317},
    )
    gap_perp = replace(
        base,
        perp_bars=tuple(b for b in base.perp_bars if b.close_ms != base.perp_bars[317].close_ms),
    )

    path = EvalPath(oi_lag_ms=5 * MINUTE)
    r_base = evaluate_oi_deleveraging(InMemoryTapeSource({"ETHUSDT": base}), "ETHUSDT", path, cal)
    r_wick = evaluate_oi_deleveraging(InMemoryTapeSource({"ETHUSDT": wick}), "ETHUSDT", path, cal)
    r_mark = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": gap_mark}), "ETHUSDT", path, cal
    )
    r_perp = evaluate_oi_deleveraging(
        InMemoryTapeSource({"ETHUSDT": gap_perp}), "ETHUSDT", path, cal
    )

    # Probe 1 (D-P1-01): wick now generates PROTECTIVE stop and economically worse net R.
    assert r_wick.episodes[0].exit_status == "STOPPED"
    assert r_wick.intrabar_stop_triggers == 1
    assert r_wick.unsampled_stop_crossings == 0
    assert r_wick.episodes[0].net_r != r_base.episodes[0].net_r

    # Probe 2 (D-P1-02): missing_mark and missing_perp both terminate as unsupported without splicing.
    assert r_mark.path_supported is False
    assert r_mark.episodes[0].exit_status == "UNSUPPORTED_MISSING_MARK"
    assert r_mark.episodes[0].net_r is None
    assert r_mark.steps[-1].state.quantity > ZERO

    assert r_perp.path_supported is False
    assert r_perp.missing_perp_bars == 1
    assert r_perp.episodes[0].exit_status == "UNSUPPORTED_MISSING_PERP"
    assert r_perp.episodes[0].net_r is None
    assert r_perp.steps[-1].state.quantity > ZERO
