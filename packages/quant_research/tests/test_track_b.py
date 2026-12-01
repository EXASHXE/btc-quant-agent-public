"""100% offline synthetic unit tests for Stage 2 Package 3 Track B."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
import pytest

from quant_research import interfaces as qr_interfaces
from quant_research._common import DAY, FRAMES, FUNDING_WIDTH, HOUR, MINUTE, ZERO, D, ResearchError, encode
from quant_research.records import Funding, Kline, MarketSlice, OpenInterest
from quant_research.track_b import (
    TRACK_B_WARMUP_BARS,
    FundingCrowdingVeto,
    SlowSwing1dRegime,
    SlowSwing1hTrigger,
    SlowSwing4hStructure,
    SlowSwingMultiDayExit,
    TrackBTrialOutcome,
    TrailingRule,
    VolRegime4hGate,
    atr14_series,
    axis,
    build_robustness_neighbors,
    select_tb04,
    select_tb05,
    select_tb06,
    tb01_core_96h,
    tb02_horizon_72h,
    tb03_horizon_120h,
    tb04_structural_trail,
    tb05_funding_veto,
    tb06_vol_gate,
)

SYMBOL = "BTCUSDT"
K4H_CLOSE_MS = 1_735_689_600_000  # 2025-01-01T00:00:00Z (aligned to 1d, 4h, 1h, 5m, 8h)
MIRROR_SUM = D("2000")


def _kline(symbol: str, frame: str, close_ms: int, opened, high, low, close, volume="100") -> Kline:
    width = FRAMES[frame]
    return Kline(
        symbol,
        frame,
        close_ms - width,
        close_ms,
        close_ms,
        D(opened),
        D(high),
        D(low),
        D(close),
        D(volume),
    )


def _mirror_kline(bar: Kline, mirror_sum: Decimal = MIRROR_SUM) -> Kline:
    return Kline(
        bar.symbol,
        bar.frame,
        bar.open_ms,
        bar.close_ms,
        bar.available_ms,
        mirror_sum - bar.open,
        mirror_sum - bar.low,
        mirror_sum - bar.high,
        mirror_sum - bar.close,
        bar.volume,
    )


def _build_track_b_slice(
    *,
    direction: str = "LONG",
    family: str = "SLOW_PULLBACK",
    trigger_hour: int = 1,
    obstacle_mode: str = "blue_sky",
    decision_offset_ms: int = 0,
    funding_rate: str = "0.00010",
    funding_interval_hours: int = 8,
    include_oi: bool = True,
    five_m_override: dict[int, tuple[str, str, str, str]] | None = None,
    extra_trigger_hours: tuple[int, ...] = (),
    future_mutate_after_ms: int | None = None,
) -> MarketSlice:
    """Construct a clean causal MarketSlice for Track B testing."""
    assert direction in {"LONG", "SHORT"}
    assert family in {"SLOW_PULLBACK", "SLOW_CONTINUATION"}
    assert 1 <= trigger_hour <= 4

    decision_ms = K4H_CLOSE_MS + trigger_hour * HOUR + decision_offset_ms
    # 1D bars: 45 bars ending at K4H_CLOSE_MS.
    day_bars: list[Kline] = []
    for i in range(-44, 1):
        close_ms = K4H_CLOSE_MS + i * DAY
        close = D("900") + D(i + 44) * D("2.5")
        opened = close - D("1.0")
        high = close + D("1.5")
        low = close - D("2.0")
        if obstacle_mode == "near" and i == -5:
            high = D("1030")
        elif obstacle_mode == "far" and i == -5:
            high = D("1200")
        day_bars.append(_kline(SYMBOL, "1d", close_ms, opened, high, low, close))

    # 4H bars: 90 bars ending at K4H_CLOSE_MS (plus 1 bar at +4h when trigger_hour == 4).
    h4_bars: list[Kline] = []
    max_4h_idx = 1 if trigger_hour == 4 else 0
    for i in range(-89, max_4h_idx + 1):
        close_ms = K4H_CLOSE_MS + i * FRAMES["4h"]
        if i <= -13:
            close = D("985") + D(i + 89) * D("0.4")
            opened, high, low = close - D("0.5"), close + D("2.0"), close - D("2.0")
        elif -12 <= i <= -4:
            if family == "SLOW_PULLBACK":
                # Impulse peak at i == -6
                close = D("1015") if i != -6 else D("1020")
                high = D("1017") if i != -6 else D("1022")
                low = D("1013")
                opened = close - D("0.5")
            else:
                close = D("1014.5")
                opened, high, low = D("1014.0"), D("1016.0"), D("1013.0")
        elif i in (-3, -2, -1):
            if family == "SLOW_PULLBACK":
                if i == -3:
                    opened, high, low, close = D("1015"), D("1017"), D("1012"), D("1014")
                elif i == -2:
                    opened, high, low, close = D("1014"), D("1016"), D("1010"), D("1013")
                else:
                    opened, high, low, close = D("1013"), D("1017"), D("1013"), D("1014")
            else:
                opened, high, low, close = D("1014.0"), D("1016.0"), D("1013.0"), D("1015.0")
        elif i == 0:
            if family == "SLOW_PULLBACK":
                opened, high, low, close = D("1014.5"), D("1020.0"), D("1013.5"), D("1019.0")
            else:
                opened, high, low, close = D("1015.2"), D("1019.0"), D("1014.8"), D("1018.5")
        else:
            # 4h bar closing at K4H_CLOSE_MS + 4h when trigger_hour == 4.
            opened, high, low, close = D("1019.0"), D("1021.5"), D("1018.5"), D("1021.0")
        if future_mutate_after_ms is not None and close_ms > future_mutate_after_ms:
            close = close + D("50")
            high = max(high, close + D("5"))
        h4_bars.append(_kline(SYMBOL, "4h", close_ms, opened, high, low, close))

    # 1H bars: 48+ bars up to decision_ms // HOUR * HOUR.
    last_1h_close = (decision_ms // HOUR) * HOUR
    h1_bars: list[Kline] = []
    start_1h_idx = -48
    end_1h_idx = (last_1h_close - K4H_CLOSE_MS) // HOUR
    for idx in range(start_1h_idx, end_1h_idx + 1):
        close_ms = K4H_CLOSE_MS + idx * HOUR
        if idx in extra_trigger_hours or (idx == trigger_hour and decision_offset_ms == 0):
            opened, high, low, close = D("1019.0"), D("1021.3"), D("1018.8"), D("1021.0")
        else:
            opened, high, low, close = D("1018.0"), D("1019.0"), D("1017.0"), D("1018.5")
        if future_mutate_after_ms is not None and close_ms > future_mutate_after_ms:
            close = close - D("40")
            low = min(low, close - D("5"))
        h1_bars.append(_kline(SYMBOL, "1h", close_ms, opened, high, low, close))

    # 5m bars: 60+ bars up to decision_ms // 5m * 5m.
    last_5m_close = (decision_ms // FRAMES["5m"]) * FRAMES["5m"]
    m5_bars: list[Kline] = []
    start_5m_ms = last_5m_close - 80 * FRAMES["5m"]
    t_5m = start_5m_ms
    while t_5m <= last_5m_close:
        if five_m_override and t_5m in five_m_override:
            opened, high, low, close = (D(x) for x in five_m_override[t_5m])
        else:
            opened, high, low, close = D("1018.5"), D("1019.2"), D("1018.0"), D("1018.8")
        if future_mutate_after_ms is not None and t_5m > future_mutate_after_ms:
            high = high + D("80")
        m5_bars.append(_kline(SYMBOL, "5m", t_5m, opened, high, low, close))
        t_5m += FRAMES["5m"]

    # Funding: 95 settlements ending at or before decision_ms.
    step_ms = funding_interval_hours * HOUR
    last_fund_ms = (decision_ms // step_ms) * step_ms
    funding_rows = tuple(
        Funding(
            SYMBOL,
            last_fund_ms - (94 - i) * step_ms,
            last_fund_ms - (94 - i) * step_ms,
            -D(funding_rate) if direction == "SHORT" else D(funding_rate),
            D("1015"),
            funding_interval_hours,
        )
        for i in range(95)
    )

    oi_rows = (
        tuple(
            OpenInterest(SYMBOL, last_5m_close - (5 - i) * FRAMES["5m"], last_5m_close - (5 - i) * FRAMES["5m"], D("50000"))
            for i in range(6)
        )
        if include_oi
        else ()
    )

    if direction == "SHORT":
        day_bars = [_mirror_kline(b) for b in day_bars]
        h4_bars = [_mirror_kline(b) for b in h4_bars]
        h1_bars = [_mirror_kline(b) for b in h1_bars]
        m5_bars = [_mirror_kline(b) for b in m5_bars]

    return MarketSlice(
        symbol=SYMBOL,
        decision_ms=decision_ms,
        bars={
            "1d": tuple(day_bars),
            "4h": tuple(h4_bars),
            "1h": tuple(h1_bars),
            "5m": tuple(m5_bars),
        },
        funding=funding_rows,
        oi=oi_rows,
    )


@pytest.mark.parametrize("family", ["SLOW_PULLBACK", "SLOW_CONTINUATION"])
def test_p3_f01_directional_symmetry_long_short_mirror(family):
    long_slice = _build_track_b_slice(direction="LONG", family=family, trigger_hour=1)
    short_slice = _build_track_b_slice(direction="SHORT", family=family, trigger_hour=1)

    strategy = tb01_core_96h()
    (long_dec,) = strategy.evaluate(long_slice)
    (short_dec,) = strategy.evaluate(short_slice)

    assert long_dec.code == "EXECUTABLE" and short_dec.code == "EXECUTABLE"
    li, si = long_dec.intent, short_dec.intent
    assert li.entry.direction == "LONG" and si.entry.direction == "SHORT"
    assert li.entry.family == family and si.entry.family == family
    assert li.entry.regime == "UP" and si.entry.regime == "DOWN"

    # Exact mirrored geometry around MIRROR_SUM = 2000.
    assert li.entry.entry_low + si.entry.entry_high == MIRROR_SUM
    assert li.entry.entry_high + si.entry.entry_low == MIRROR_SUM
    assert li.exit.hard_stop + si.exit.hard_stop == MIRROR_SUM
    assert li.exit.targets[0].price + si.exit.targets[0].price == MIRROR_SUM
    assert li.exit.targets[1].price + si.exit.targets[1].price == MIRROR_SUM
    assert li.exit.targets[0].fraction == D("0.50") and li.exit.targets[1].fraction == D("0.30")

    # Verify structural fields via SlowSwing4hStructure directly.
    struct = SlowSwing4hStructure()
    lf = struct.evaluate(long_slice, "UP")
    sf = struct.evaluate(short_slice, "DOWN")
    assert lf["confirmation_line"] + sf["confirmation_line"] == MIRROR_SUM
    assert lf["structural_invalidation"] + sf["structural_invalidation"] == MIRROR_SUM
    assert lf["atr14_4h"] == sf["atr14_4h"]


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_p3_f01_premature_tp1_and_invalidation_symmetry(direction):
    base_slice = _build_track_b_slice(direction=direction, family="SLOW_PULLBACK", trigger_hour=1)
    strategy = tb01_core_96h()
    (dec,) = strategy.evaluate(base_slice)
    tp1_price = dec.intent.exit.targets[0].price
    hard_stop = dec.intent.exit.hard_stop

    # 1) 1 tick shy of TP1 must still pass!
    test_t = K4H_CLOSE_MS + 30 * MINUTE
    if direction == "LONG":
        shy_bar = ("1018.5", str(tp1_price - D("0.01")), "1018.0", "1018.8")
        hit_tp1_bar = ("1018.5", str(tp1_price), "1018.0", "1018.8")
        hit_stop_bar = ("1018.5", "1019.0", str(hard_stop), "1018.8")
    else:
        shy_bar = ("981.5", "982.0", str(tp1_price + D("0.01")), "981.2")
        hit_tp1_bar = ("981.5", "982.0", str(tp1_price), "981.2")
        hit_stop_bar = ("981.5", str(hard_stop), "981.0", "981.2")

    # Rebuild 5m bar at test_t cleanly in raw LONG coordinates or direct replacement.
    def replace_5m(bar_tuple):
        rows = list(base_slice.bars["5m"])
        for idx, row in enumerate(rows):
            if row.close_ms == test_t:
                rows[idx] = _kline(SYMBOL, "5m", test_t, *bar_tuple)
                break
        return replace(base_slice, bars={**base_slice.bars, "5m": tuple(rows)})

    shy_slice = replace_5m(shy_bar)
    assert len(strategy.evaluate(shy_slice)) == 1

    # 2) Premature TP1 touch must reject with MISSED_NO_CHASE for BOTH LONG and SHORT (P3-F01).
    hit_tp1_slice = replace_5m(hit_tp1_bar)
    regime = SlowSwing1dRegime().evaluate(hit_tp1_slice)
    factors = {"SLOW_SWING_4H_STRUCTURE_V1": SlowSwing4hStructure().evaluate(hit_tp1_slice, regime)}
    sig, reason = SlowSwing1hTrigger().evaluate_with_diagnostics(hit_tp1_slice, regime, factors)
    assert sig is None and reason == "MISSED_NO_CHASE"
    assert strategy.evaluate(hit_tp1_slice) == ()

    # 3) Pre-entry structural invalidation must reject for BOTH LONG and SHORT.
    hit_stop_slice = replace_5m(hit_stop_bar)
    factors_stop = {"SLOW_SWING_4H_STRUCTURE_V1": SlowSwing4hStructure().evaluate(hit_stop_slice, regime)}
    sig2, reason2 = SlowSwing1hTrigger().evaluate_with_diagnostics(hit_stop_slice, regime, factors_stop)
    assert sig2 is None and reason2 == "STRUCTURAL_INVALIDATION"
    assert strategy.evaluate(hit_stop_slice) == ()


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_blue_sky_breakout_allowed_and_near_1d_obstacle_rejected(direction):
    blue = _build_track_b_slice(direction=direction, obstacle_mode="blue_sky")
    near = _build_track_b_slice(direction=direction, obstacle_mode="near")
    far = _build_track_b_slice(direction=direction, obstacle_mode="far")

    struct = SlowSwing4hStructure()
    trig = SlowSwing1hTrigger()
    regime_mod = SlowSwing1dRegime()

    for sl, expected_status, expected_code in (
        (blue, "BLUE_SKY_UNBOUNDED", "EXECUTABLE"),
        (near, "DAILY_PIVOT_ESTABLISHED", "DAILY_OBSTACLE_ROOM_INSUFFICIENT"),
        (far, "DAILY_PIVOT_ESTABLISHED", "EXECUTABLE"),
    ):
        reg = regime_mod.evaluate(sl)
        s_out = struct.evaluate(sl, reg)
        assert s_out["status"] == "SETUP_FOUND"
        assert s_out["obstacle_status"] == expected_status
        sig, code = trig.evaluate_with_diagnostics(sl, reg, {"SLOW_SWING_4H_STRUCTURE_V1": s_out})
        assert code == expected_code
        assert (sig is not None) == (expected_code == "EXECUTABLE")


def test_stateless_1h_trigger_deduplication_and_4h_boundary():
    # Trigger at hour 1 -> EXECUTABLE; at hour 2 with fresh strategy instance -> ALREADY_TRIGGERED.
    h1_slice = _build_track_b_slice(trigger_hour=1)
    h2_slice = _build_track_b_slice(trigger_hour=2, extra_trigger_hours=(1,))
    h4_late_slice = _build_track_b_slice(trigger_hour=4)  # decision_ms % 4h == 0 uses h4[-2]

    assert len(tb01_core_96h().evaluate(h1_slice)) == 1
    assert tb01_core_96h().evaluate(h2_slice) == ()
    reg2 = SlowSwing1dRegime().evaluate(h2_slice)
    f2 = {"SLOW_SWING_4H_STRUCTURE_V1": SlowSwing4hStructure().evaluate(h2_slice, reg2)}
    sig2, reason2 = SlowSwing1hTrigger().evaluate_with_diagnostics(h2_slice, reg2, f2)
    assert sig2 is None and reason2 == "ALREADY_TRIGGERED"

    # Late 4th-hour trigger at exact 4h boundary still matches K_4h = h4[-2] and emits EXECUTABLE.
    (late_dec,) = tb01_core_96h().evaluate(h4_late_slice)
    assert late_dec.code == "EXECUTABLE"
    assert late_dec.decision_ms == K4H_CLOSE_MS + 4 * HOUR

    # Non-1h 5m boundary returns ().
    off_hour = _build_track_b_slice(trigger_hour=1, decision_offset_ms=5 * MINUTE)
    assert tb01_core_96h().evaluate(off_hour) == ()


def test_zero_lookahead_future_bar_mutation_invariance():
    # Build slice up to hour 4, evaluate at hour 1..4 on unmutated vs future-mutated > hour 1.
    cutoff = K4H_CLOSE_MS + HOUR
    clean_full = _build_track_b_slice(trigger_hour=4)
    mutated_full = _build_track_b_slice(trigger_hour=4, future_mutate_after_ms=cutoff)

    def prefix_slice(full: MarketSlice, now_ms: int) -> MarketSlice:
        return MarketSlice(
            symbol=full.symbol,
            decision_ms=now_ms,
            bars={
                frame: tuple(row for row in rows if row.available_ms <= now_ms)
                for frame, rows in full.bars.items()
            },
            funding=tuple(row for row in full.funding if row.available_ms <= now_ms),
            oi=tuple(row for row in full.oi if row.available_ms <= now_ms),
        )

    strategy = tb06_vol_gate(funding_veto_enabled=True)
    for t in range(K4H_CLOSE_MS, cutoff + 1, FRAMES["5m"]):
        d_clean = strategy.evaluate(prefix_slice(clean_full, t))
        d_mut = strategy.evaluate(prefix_slice(mutated_full, t))
        assert encode(d_clean) == encode(d_mut)


def test_f02_f05_contracts_warmup_gaps_missing_oi_and_funding_cadence():
    assert dict(TRACK_B_WARMUP_BARS) == {
        "1d": 45,
        "4h": 90,
        "1h": 48,
        "15m": 0,
        "5m": 60,
        "funding": 90,
        "oi": 0,
    }

    base = _build_track_b_slice(trigger_hour=1, include_oi=True)
    no_oi = _build_track_b_slice(trigger_hour=1, include_oi=False)
    gapped_oi = replace(
        base,
        oi=(base.oi[0], base.oi[-1]),
    )
    for factory in (tb01_core_96h, tb04_structural_trail, tb05_funding_veto, tb06_vol_gate):
        strat = factory()
        assert encode(strat.evaluate(base)) == encode(strat.evaluate(no_oi))
        assert encode(strat.evaluate(base)) == encode(strat.evaluate(gapped_oi))

    # Insufficient warmup or gaps on 1d / 4h / 1h / 5m / funding fail closed explicitly.
    trig = SlowSwing1hTrigger()
    reg_mod = SlowSwing1dRegime()
    struct_mod = SlowSwing4hStructure()

    for frame in ("1d", "4h", "1h", "5m"):
        short_bars = {**base.bars, frame: base.bars[frame][-(TRACK_B_WARMUP_BARS[frame] - 1) :]}
        short_slice = replace(base, bars=short_bars)
        assert tb01_core_96h().evaluate(short_slice) == ()
        r = reg_mod.evaluate(short_slice)
        f = {"SLOW_SWING_4H_STRUCTURE_V1": struct_mod.evaluate(short_slice, r)}
        sig, reason = trig.evaluate_with_diagnostics(short_slice, r, f)
        assert sig is None and reason == f"FEATURE_WARMUP:{frame}"

        first = base.bars[frame][0]
        extra_bar = _kline(
            SYMBOL,
            frame,
            first.open_ms,
            first.open,
            first.high,
            first.low,
            first.close,
        )
        gapped_list = [extra_bar, *base.bars[frame]]
        gapped_list.pop(-5)
        gap_slice = replace(base, bars={**base.bars, frame: tuple(gapped_list)})
        assert tb01_core_96h().evaluate(gap_slice) == ()
        r_g = reg_mod.evaluate(gap_slice)
        f_g = {"SLOW_SWING_4H_STRUCTURE_V1": struct_mod.evaluate(gap_slice, r_g)}
        sig_g, reason_g = trig.evaluate_with_diagnostics(gap_slice, r_g, f_g)
        assert sig_g is None and reason_g == f"DATA_GAP:{frame}"

    # Missing or gapped funding fails closed everywhere (entry, veto factor, and exit).
    short_fund = replace(base, funding=base.funding[-89:])
    gap_fund = replace(base, funding=base.funding[:-5] + base.funding[-4:])
    veto = FundingCrowdingVeto()
    assert veto.evaluate(short_fund, "UP")["reason"] == "FUNDING_WARMUP_INSUFFICIENT"
    assert veto.evaluate(gap_fund, "UP")["reason"] == "FUNDING_SERIES_GAP"
    assert tb05_funding_veto().evaluate(short_fund) == ()
    assert tb05_funding_veto().evaluate(gap_fund) == ()

    exit_mod = SlowSwingMultiDayExit()
    dummy_entry = tb01_core_96h().evaluate(base)[0].intent.entry
    with pytest.raises(ResearchError, match="FUNDING_WARMUP_INSUFFICIENT"):
        exit_mod.evaluate(short_fund, dummy_entry)
    with pytest.raises(ResearchError, match="FUNDING_SERIES_GAP"):
        exit_mod.evaluate(gap_fund, dummy_entry)

    # Non-8h real funding cadence (4h and 8h->4h transition with sub-minute jitter) passes cleanly.
    cadence_4h = _build_track_b_slice(trigger_hour=1, funding_interval_hours=4)
    assert veto.evaluate(cadence_4h, "UP")["passed"] is True
    assert len(tb05_funding_veto().evaluate(cadence_4h)) == 1

    rows_4h = list(cadence_4h.funding)
    rows_4h.pop(-3)
    gap_4h = replace(cadence_4h, funding=tuple(rows_4h))
    assert veto.evaluate(gap_4h, "UP")["reason"] == "FUNDING_SERIES_GAP"


def test_funding_crowding_veto_and_vol_gate_thresholds():
    base = _build_track_b_slice(direction="LONG", trigger_hour=1, funding_rate="0.00010")
    # Last 3 settlements extreme positive (0.00040 > 0.00030 floor AND >= Q90).
    crowded_rows = list(base.funding)
    for idx in (-3, -2, -1):
        crowded_rows[idx] = replace(crowded_rows[idx], rate=D("0.00040"))
    crowded = replace(base, funding=tuple(crowded_rows))
    veto = FundingCrowdingVeto()
    out = veto.evaluate(crowded, "UP")
    assert out["passed"] is False and out["reason"] == "EXTREME_CROWDING_FUNDING_VETO"
    # Opposing direction (SHORT) is NOT vetoed by positive funding!
    assert veto.evaluate(crowded, "DOWN")["passed"] is True
    # Below 0.00030 floor even if >= Q90 is NOT vetoed!
    low_floor_rows = list(base.funding)
    for idx in (-3, -2, -1):
        low_floor_rows[idx] = replace(low_floor_rows[idx], rate=D("0.00025"))
    assert veto.evaluate(replace(base, funding=tuple(low_floor_rows)), "UP")["passed"] is True

    # VolRegime4hGate: passes normal [0.80, 2.25], rejects compressed < 0.80 and spike > 2.25.
    gate = VolRegime4hGate()
    assert gate.evaluate(base, "UP")["passed"] is True

    # Inflate early 4h bars so median ATR is high -> current ATR ratio < 0.80 -> compressed.
    comp_h4 = list(base.bars["4h"])
    for idx in range(len(comp_h4) - 45):
        b = comp_h4[idx]
        comp_h4[idx] = _kline(SYMBOL, "4h", b.close_ms, b.open, b.high + D("20"), b.low - D("20"), b.close)
    comp_slice = replace(base, bars={**base.bars, "4h": tuple(comp_h4)})
    comp_out = gate.evaluate(comp_slice, "UP")
    assert comp_out["passed"] is False and comp_out["reason"] == "VOL_REGIME_COMPRESSED"

    # Spike latest 4h bar -> current ATR ratio > 2.25 -> climactic spike.
    spike_h4 = list(base.bars["4h"])
    last_b = spike_h4[-1]
    spike_h4[-1] = _kline(SYMBOL, "4h", last_b.close_ms, last_b.open, last_b.high + D("80"), last_b.low, last_b.close)
    spike_slice = replace(base, bars={**base.bars, "4h": tuple(spike_h4)})
    spike_out = gate.evaluate(spike_slice, "UP")
    assert spike_out["passed"] is False and spike_out["reason"] == "VOL_REGIME_CLIMACTIC_SPIKE"


def test_multiday_funding_stress_trailing_shim_and_spec_determinism(monkeypatch):
    sl = _build_track_b_slice(direction="LONG", trigger_hour=1, funding_rate="0.00020")
    s72 = tb02_horizon_72h()
    s96 = tb01_core_96h()
    s120 = tb03_horizon_120h()
    s_piv = tb04_structural_trail(max_hold_hours=96)

    (d72,) = s72.evaluate(sl)
    (d96,) = s96.evaluate(sl)
    (d120,) = s120.evaluate(sl)
    assert d72.intent.exit.max_hold_ms == 72 * HOUR
    assert d96.intent.exit.max_hold_ms == 96 * HOUR
    assert d120.intent.exit.max_hold_ms == 120 * HOUR

    # Multi-settlement funding stress: 120h (15 crossings) > 96h (12) > 72h (9).
    ref_entry = sl.bars["1h"][-1].close
    delta_96_72 = d96.intent.exit.risk_per_base - d72.intent.exit.risk_per_base
    delta_120_96 = d120.intent.exit.risk_per_base - d96.intent.exit.risk_per_base
    expected_3x_stress = ref_entry * D("0.00020") * 3
    assert delta_96_72 == expected_3x_stress
    assert delta_120_96 == expected_3x_stress

    # P3-F02: pure causal TrailingRule parameters exposed cleanly without caching pre-entry extrema.
    rule_core = s96.exit.trailing_rule()
    rule_piv = s_piv.exit.trailing_rule()
    assert rule_core == TrailingRule(
        activate_after_target="TP1",
        breakeven_on_activate=True,
        trail_frame="4h",
        atr_period=14,
        atr_multiplier=D("2.00"),
        include_confirmed_pivot=False,
        pivot_buffer_atr=D("0.25"),
        tick=D("0.01"),
    )
    assert rule_piv.include_confirmed_pivot is True

    # Verify automatic ExitPlan(trailing=...) attachment when Sol's ExitPlan extension is present.
    @dataclass(frozen=True, slots=True)
    class ExtendedExitPlan:
        hard_stop: Decimal
        targets: tuple
        risk_per_base: Decimal
        max_hold_ms: int
        trailing: TrailingRule | None = None

    monkeypatch.setattr(qr_interfaces, "ExitPlan", ExtendedExitPlan)
    plan_with_trail = s_piv.exit.evaluate(sl, d96.intent.entry)
    assert plan_with_trail.trailing == rule_piv

    # Spec determinism, unique spec_hash across TB-01..06 & RN-05..08, and NON_PROMOTABLE tag.
    primaries = [
        tb01_core_96h(),
        tb02_horizon_72h(),
        tb03_horizon_120h(),
        tb04_structural_trail(),
        tb05_funding_veto(),
        tb06_vol_gate(),
    ]
    neighbors = build_robustness_neighbors(primaries[0].spec)
    assert len(neighbors) == 4
    assert all(n.spec.parameters["promotable"] is False for n in neighbors)
    assert all(n.spec.parameters["non_promotable_tag"] == "NON_PROMOTABLE" for n in neighbors)

    all_specs = [s.spec for s in primaries] + [n.spec for n in neighbors]
    hashes = [spec.spec_hash for spec in all_specs]
    assert len(set(hashes)) == len(all_specs) == 10
    assert tb01_core_96h().spec.spec_hash == primaries[0].spec.spec_hash

    # Conditional selection helpers (P3-F06).
    low_n = [
        TrackBTrialOutcome("TB-01", primaries[0].spec, 20, D("0.20"), D("3.0")),
        TrackBTrialOutcome("TB-02", primaries[1].spec, 15, D("0.30"), D("2.5")),
        TrackBTrialOutcome("TB-03", primaries[2].spec, 29, D("0.40"), D("2.0")),
    ]
    assert select_tb04(low_n) is None

    ok_n = [
        TrackBTrialOutcome("TB-01", primaries[0].spec, 50, D("0.12"), D("4.0")),
        TrackBTrialOutcome("TB-02", primaries[1].spec, 48, D("0.09"), D("3.5")),
        TrackBTrialOutcome("TB-03", primaries[2].spec, 52, D("0.18"), D("4.2")),
    ]
    tb04 = select_tb04(ok_n)
    assert tb04 is not None and tb04.spec.parameters["max_hold_hours"] == 120
    assert tb04.spec.parameters["parent_trial_id"] == "TB-03"

    exit_outcomes = ok_n + [TrackBTrialOutcome("TB-04", tb04.spec, 52, D("0.22"), D("3.8"))]
    tb05 = select_tb05(exit_outcomes)
    assert tb05 is not None and tb05.spec.parameters["parent_trial_id"] == "TB-04"
    assert tb05.spec.parameters["include_confirmed_pivot"] is True

    # TB-05 misses E_wf -> TB-06 branches from TB-04 without stacking TB-05.
    tb05_miss = TrackBTrialOutcome("TB-05", tb05.spec, 45, D("0.19"), D("3.9"))
    tb06_no_stack = select_tb06(exit_outcomes, tb05_miss)
    assert tb06_no_stack is not None
    assert tb06_no_stack.spec.parameters["funding_veto_enabled"] is False
    assert tb06_no_stack.spec.parameters["parent_trial_id"] == "TB-04"

    # TB-05 beats E_wf -> TB-06 stacks on top of TB-05.
    tb05_beat = TrackBTrialOutcome("TB-05", tb05.spec, 45, D("0.25"), D("3.5"))
    tb06_stack = select_tb06(exit_outcomes, tb05_beat)
    assert tb06_stack is not None
    assert tb06_stack.spec.parameters["funding_veto_enabled"] is True
    assert tb06_stack.spec.parameters["parent_trial_id"] == "TB-05"

    # Sanity check atr14_series matches expected length.
    assert len(atr14_series(sl.bars["4h"])) == len(sl.bars["4h"]) - 14
    assert len(axis(sl.bars["4h"][-1], 1)) == 4
