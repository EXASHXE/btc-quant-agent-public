"""Locked Track C synthetic and adversarial checks. No development SQLite access."""

from dataclasses import replace
from time import perf_counter
from types import SimpleNamespace

import pytest

from quant_research._common import DAY, FRAMES, HOUR, D, ResearchError, encode
from quant_research.data_store import MarketTape
from quant_research.records import Funding, Kline, MarketSlice, OpenInterest
from quant_research.simulator import CLOSED_5M_REFERENCE, NEXT_BAR_OPEN, SimulationConfig, Simulator
from quant_research.track_b.factors import FundingCrowdingVeto
from quant_research.track_b.primitives import Pivot, atr14_series
from quant_research.track_c import evaluation
from quant_research.track_c.entry import raw_sfp
from quant_research.track_c.factors import CvdAbsorptionFactor, LiquidityPoolMapFactor
from quant_research.track_c.gates import P3_SLOTS, reconcile
from quant_research.track_c.primitives import (
    PRICE_SCALE,
    VOLUME_SCALE,
    LiquidityPool,
    RollingVpCache,
    _chunk,
    _cluster,
    _scaled,
    compute_rolling_vp_stateless,
    liquidity_pools,
    select_sweep,
)
from quant_research.track_c.radar import build_market_structure_radar_context
from quant_research.track_c.regime import classify_4h, directional_4h, family_for
from quant_research.track_c.registry import TrackCRegistry
from quant_research.track_c.specs import CORE, TRACK_C_SLOTS, build_strategy, derive

NOW = 1_000 * DAY
SYMBOL = "BTCUSDT"
MIRROR = D(1000)
TICK = D("0.01")


def bar(
    frame, end, low=98, high=103, close=100, *, opened=None, volume=100, taker=70, symbol=SYMBOL
):
    return Kline(
        symbol,
        frame,
        end - FRAMES[frame],
        end,
        end,
        D(close if opened is None else opened),
        D(high),
        D(low),
        D(close),
        D(volume),
        taker_buy_volume=None if taker is None else D(taker),
    )


def series(frame, count, end=NOW, **options):
    return tuple(
        bar(frame, end - (count - index - 1) * FRAMES[frame], **options) for index in range(count)
    )


def fixture(*, trend=False, fast=False):
    day = series("1d", 45, low=105, high=125, close=115)
    if trend:
        day = tuple(
            bar("1d", row.close_ms, 82 + 3 * index, 102 + 3 * index, 92 + 3 * index)
            for index, row in enumerate(day)
        )
    h4 = tuple(
        bar(
            "4h",
            row.close_ms,
            102 - (4 if index % 12 == 8 else 0),
            128 + (5 if index % 12 == 4 else 0),
            112,
        )
        for index, row in enumerate(series("4h", 90))
    )
    h1 = list(series("1h", 168, low=100, high=118, close=111))
    for index, value in ((-16, "95.5"), (-8, 95)):
        h1[index] = replace(h1[index], low=D(value))
    tf = "15m" if fast else "1h"
    trigger = bar(tf, NOW, 93, 117, 113, opened=112, volume=140, taker=100)
    if not fast:
        h1[-1] = trigger
    m5 = list(series("5m", 4032))
    m5[-12:] = [
        bar(
            "5m",
            row.close_ms,
            93 if idx == (9 if fast else 2) else 99,
            117,
            113,
            volume=110,
            taker=80,
        )
        for idx, row in enumerate(m5[-12:])
    ]
    frames = {"1d": day, "4h": h4, "1h": tuple(h1), "5m": tuple(m5)}
    if fast:
        frames["15m"] = (
            *series("15m", 95, NOW - FRAMES["15m"], low=100, high=118, close=111),
            trigger,
        )
    funding = tuple(
        Funding(SYMBOL, ms, ms, D(0), interval_hours=8)
        for ms in range(NOW - 89 * 8 * HOUR, NOW + 1, 8 * HOUR)
    )
    return MarketSlice(SYMBOL, NOW, frames, funding)


def mirror_bar(row):
    return replace(
        row,
        open=MIRROR - row.open,
        close=MIRROR - row.close,
        low=MIRROR - row.high,
        high=MIRROR - row.low,
        taker_buy_volume=row.volume - row.taker_buy_volume,
    )


def mirror_market(market):
    return replace(
        market, bars={frame: tuple(map(mirror_bar, bars)) for frame, bars in market.bars.items()}
    )


def change_frame(market, frame, index, changes):
    rows = list(market.bars[frame])
    rows[index] = replace(rows[index], **changes)
    return replace(market, bars={**market.bars, frame: tuple(rows)})


def assert_signal(strategy, market):
    (result,) = strategy.evaluate(market)
    assert result.code == "EXECUTABLE", result.reasons
    return result.intent


@pytest.mark.parametrize("trend", [True, False])
def test_track_c_p3_f01_sfp_long_short_mirror_symmetry(trend):
    market = fixture(trend=trend)
    opposite = mirror_market(market)
    strategy = build_strategy("TC-01")
    long = assert_signal(strategy, market)
    short = assert_signal(strategy, opposite)
    assert (long.entry.direction, short.entry.direction) == ("LONG", "SHORT")
    assert (
        long.entry.family
        == short.entry.family
        == ("TREND_PULLBACK_SFP" if trend else "RANGE_EDGE_SFP")
    )
    assert long.entry.entry_low == MIRROR - short.entry.entry_high
    assert long.entry.entry_high == MIRROR - short.entry.entry_low
    assert long.exit.hard_stop == MIRROR - short.exit.hard_stop
    assert long.entry_invalidation_price == MIRROR - short.entry_invalidation_price
    assert [x.price for x in long.exit.targets] == [MIRROR - x.price for x in short.exit.targets]
    assert long.exit.trailing == short.exit.trailing
    module = CvdAbsorptionFactor()
    assert (
        module.evaluate(market, "")["sides"]["LONG"]
        == module.evaluate(opposite, "")["sides"]["SHORT"]
    )


def test_track_c_rolling_vp_mirror_symmetry_and_volume_conservation():
    step = D(5)
    base = NOW - 5 * FRAMES["5m"]
    bars = tuple(
        bar("5m", base + (index + 1) * FRAMES["5m"], low, high, close, volume=vol, taker=0)
        for index, (low, high, close, vol) in enumerate(
            (
                (95, 99, 98, 25),
                (100, 100, 100, 10),
                (101, 104, 102, 50),
                (104, 112, 107, 20),
                (101, 106, 102, 10),
            )
        )
    )
    chunk = _chunk(bars, _scaled(step, PRICE_SCALE))
    assert abs(sum(chunk.bins.values()) - chunk.volume) <= VOLUME_SCALE // 10**35
    base_profile = compute_rolling_vp_stateless(bars, step, TICK)
    reflected = compute_rolling_vp_stateless(tuple(map(mirror_bar, bars)), step, TICK)
    assert base_profile.status == reflected.status == "OK"
    assert (reflected.poc, reflected.val, reflected.vah) == (
        MIRROR - base_profile.poc,
        MIRROR - base_profile.vah,
        MIRROR - base_profile.val,
    )
    boundary = _chunk((bars[1],), _scaled(step, PRICE_SCALE))
    assert boundary.bins[19] == boundary.bins[20] == 5 * VOLUME_SCALE

    tie = series("5m", 3, low=102, high=102, close=102, volume=40, taker=0)
    tie = (
        replace(tie[0], low=D(97), high=D(97), open=D(97), close=D(97), volume=D(30)),
        tie[1],
        replace(tie[2], low=D(107), high=D(107), open=D(107), close=D(107), volume=D(30)),
    )
    profile = compute_rolling_vp_stateless(tie, step, TICK)
    assert (profile.val, profile.poc, profile.vah) == (D(95), D("102.5"), D(110))


def test_track_c_rolling_vp_incremental_matches_stateless_bit_identical():
    bars = tuple(
        bar("5m", row.close_ms, 91 + i % 3, 119 + i % 7, 100, volume=i + 4, taker=0)
        for i, row in enumerate(series("5m", 90))
    )
    cache = RollingVpCache(3)
    for start in range(0, 67, 3):
        if start == 30:
            cache.reset()
        delta = D("2.5") if start < 21 or start > 57 else D(5)
        window = bars[start : start + 24]
        assert encode(cache.compute(window, delta, TICK)) == encode(
            compute_rolling_vp_stateless(window, delta, TICK),
        )


def test_track_c_liquidity_pool_causality_and_eq_clustering():
    market = fixture()
    trigger = market.bars["1h"][-1]
    pools = liquidity_pools(market, "1h", trigger.open_ms)
    cluster = next(p for p in pools if p.frame == "1h" and p.pool_kind == "EQL")
    assert cluster.level_price == D(95) and cluster.touch_count == 2
    assert cluster.latest_confirmed_ms <= trigger.open_ms
    unconfirmed = replace(cluster, latest_confirmed_ms=trigger.close_ms, frame="4h")
    early = replace(cluster, first_pivot_ms=cluster.first_pivot_ms - 1)
    deeper = replace(cluster, level_price=D(96))
    broad = replace(cluster, frame="4h", touch_count=1)
    bars = market.bars["1h"]
    atr = atr14_series(bars)[-1]
    assert select_sweep((unconfirmed, cluster, early), bars, 1, atr, TICK, D("0.35")) == early
    assert select_sweep((early, deeper), bars, 1, atr, TICK, D("0.35")) == deeper
    assert select_sweep((deeper, broad), bars, 1, atr, TICK, D("0.35")) == broad
    broken = change_frame(market, "1h", -3, {"low": D("94.99")})
    assert cluster not in liquidity_pools(broken, "1h", trigger.open_ms)
    points = [Pivot(D(price), i, i + 2) for i, price in enumerate(("100", "99", "98", "101"), 1)]
    assert [x[0] for x in _cluster(points, D(1), 1)] == [D(98), D(101)]


def tape_for(market):
    frames = {}
    for frame, rows in market.bars.items():
        future_count = 50 if frame == "5m" else max(1, 5 * HOUR // FRAMES[frame])
        future = []
        for index in range(future_count):
            width = FRAMES[frame]
            end = NOW + (index + 1) * width
            if frame != "5m":
                future.append(bar(frame, end, 104, 140, 125))
            elif index == 0:
                future.append(bar(frame, end, 111, 114, 113))
            elif index == 1:
                future.append(bar(frame, end, 113, 207, 200, opened=114))
            elif index < 48:
                future.append(bar(frame, end, 185, 206, 200))
            else:
                future.append(bar(frame, end, 120, 206, 130, opened=200))
        frames[frame] = (*rows, *future)
    funded = Funding(SYMBOL, NOW + 8 * HOUR, NOW + 8 * HOUR, D(0), interval_hours=8)
    return MarketTape(SYMBOL, frames, (*market.funding, funded), ())


@pytest.mark.parametrize("slot", ["TC-01", "TC-04", "TC-06", "TC-10"])
def test_track_c_zero_lookahead_future_bar_mutation_invariance(slot):
    market = fixture(fast=slot == "TC-06")
    if "15m" not in market.bars:
        market = replace(market, bars={**market.bars, "15m": series("15m", 96)})
    tape = tape_for(market)
    cutoff = NOW + 2 * FRAMES["5m"]
    mutated = replace(
        tape,
        bars={
            frame: tuple(
                replace(row, high=row.high + 250, volume=row.volume * 2)
                if row.available_ms > cutoff
                else row
                for row in rows
            )
            for frame, rows in tape.bars.items()
        },
        funding=(*tape.funding[:-1], replace(tape.funding[-1], rate=D("0.001"))),
    )
    params = derive("TC-10", CORE) if slot == "TC-10" else None
    outputs = []
    for source in (tape, mutated):
        run = Simulator(SimulationConfig(NOW, NOW + 5 * HOUR)).run(
            (source,),
            lambda: build_strategy(slot, params),
        )
        before = {
            "decisions": [item for item in run.decisions if item.decision_ms <= cutoff],
            "fills": [
                fill
                for trade in run.trades
                for fill in (trade.opened, *trade.exits)
                if fill.time_ms <= cutoff
            ],
        }
        assert any(row.intent is not None for row in before["decisions"]) and before["fills"]
        outputs.append(encode(before))
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize(
    ("frame", "value", "status"),
    [
        ("1h", None, "TAKER_BUY_VOLUME_UNAVAILABLE"),
        ("5m", None, "TAKER_BUY_VOLUME_UNAVAILABLE"),
        ("5m", D(1200), "TAKER_VOLUME_INVALID"),
    ],
)
def test_track_c_f05_missing_taker_buy_volume_and_invalid_volume_fail_closed(frame, value, status):
    market = change_frame(fixture(), frame, -1, {"taker_buy_volume": value})
    assert CvdAbsorptionFactor().evaluate(market, "")["reason"] == status
    (decision,) = build_strategy("TC-01").evaluate(market)
    assert decision.reasons == (status,)
    assert build_strategy("TC-05").evaluate(market) == build_strategy("TC-05").evaluate(fixture())
    assert_signal(build_strategy("TC-05"), market)


def test_track_c_f05_missing_oi_byte_identical_and_missing_funding_fail_closed():
    market = fixture()
    strategy = build_strategy("TC-01")
    sample = OpenInterest(SYMBOL, NOW, NOW, D(1), D(3))
    assert strategy.evaluate(market) == strategy.evaluate(replace(market, oi=(sample,)))
    tape = tape_for(market)
    simulator = Simulator(SimulationConfig(NOW, NOW + 5 * HOUR))
    factory = lambda: build_strategy("TC-01")
    first = simulator.run((tape,), factory)
    second = simulator.run((replace(tape, oi=(sample,)),), factory)
    assert first.ledger_hash == second.ledger_hash
    for funding, reason in (
        ((), "FUNDING_WARMUP_INSUFFICIENT"),
        (
            (
                *market.funding[:8],
                *market.funding[9:],
                Funding(SYMBOL, NOW - 720 * HOUR, NOW - 720 * HOUR, D(0), interval_hours=8),
            ),
            "FUNDING_SERIES_GAP",
        ),
    ):
        bad = replace(market, funding=tuple(sorted(funding, key=lambda row: row.available_ms)))
        (rejected,) = strategy.evaluate(bad)
        assert rejected.reasons == (reason,)
        assert FundingCrowdingVeto().evaluate(bad, "UP")["reason"] == reason
        with pytest.raises(ResearchError, match=reason):
            strategy.exit.evaluate(bad, assert_signal(strategy, market).entry)


@pytest.mark.parametrize("mode", [CLOSED_5M_REFERENCE, NEXT_BAR_OPEN])
def test_track_c_simulator_post_fill_trailing_watermark_and_dual_modes(mode):
    market = fixture()
    run = Simulator(SimulationConfig(NOW, NOW + 5 * HOUR, execution_mode=mode)).run(
        (tape_for(market),),
        lambda: build_strategy("TC-01"),
    )
    trade = run.trades[0]
    assert [row.reason for row in trade.exits] == ["TP1", "TP2", "TRAILING_STOP"]
    width = FRAMES["5m"]
    assert trade.exits[0].time_ms == trade.exits[1].time_ms == NOW + 2 * width
    assert trade.exits[2].time_ms == NOW + 4 * HOUR + width
    assert trade.intent.exit.trailing.activate_after_target == "TP1"
    assert trade.exits[2].reference_price > trade.opened.price

    tape = tape_for(market)
    data = list(tape.bars["5m"])
    at = len(market.bars["5m"])
    data[at + 2] = bar("5m", NOW + 3 * width, 110, 201, 150, opened=150)
    early = Simulator(SimulationConfig(NOW, NOW + 5 * HOUR, execution_mode=mode)).run(
        (replace(tape, bars={**tape.bars, "5m": tuple(data)}),),
        lambda: build_strategy("TC-01"),
    )
    assert early.trades[0].exits[-1].reason == "BREAKEVEN_STOP"


def test_track_c_separate_registry_16_trial_cap_and_stage2_immutability(tmp_path):
    path = tmp_path / "p3_experiments.sqlite"
    path.write_bytes(b"sealed prior registry fixture")
    old = path.read_bytes()
    registry = TrackCRegistry(tmp_path / "track_c_experiments.sqlite")
    for index, (slot, tag) in enumerate(TRACK_C_SLOTS.items(), 1):
        identity = f"{index:064x}"
        registry.reserve("f" * 64, slot, identity)
        registry.finish(slot, identity, {"tag": tag})
    assert len(registry.rows()) == 16
    assert {row["tag"] for row in registry.rows() if row["slot"].startswith("RNC-")} == {
        "NON_PROMOTABLE"
    }
    assert {row["tag"] for row in registry.rows() if row["slot"].startswith("AUC-")} == {
        "AUDIT_ONLY"
    }
    with pytest.raises(ResearchError, match="16-trial"):
        registry.reserve("f" * 64, "RNC-05", "0" * 64)
    with pytest.raises(ResearchError, match="immutable"):
        registry.finish("TC-01", f"{1:064x}", {"tampered": True})
    assert path.read_bytes() == old


def test_track_c_rolling_vp_3yr_performance_budget():
    width = FRAMES["5m"]
    bars = tuple(
        bar("5m", (idx + 1) * width, 97 + idx % 3, 111 + idx % 5, 103, volume=idx % 73 + 1, taker=0)
        for idx in range(3 * 365 * 288)
    )
    cache = RollingVpCache()
    start = perf_counter()
    for end in range(4032, len(bars) + 1, 12):
        for lookback in (2016, 4032):
            assert cache.compute(bars[end - lookback : end], D(5), TICK).status in {
                "OK",
                "POC_AMBIGUOUS",
            }
    elapsed = perf_counter() - start
    assert elapsed <= 10.0, elapsed


def test_track_c_tc_f01_poc_tie_fail_closed():
    row = bar("5m", NOW, 100, 100, 100)
    result = compute_rolling_vp_stateless((row,), D(5), TICK)
    mirror = compute_rolling_vp_stateless((mirror_bar(row),), D(5), TICK)
    assert result.status == mirror.status == "POC_AMBIGUOUS"
    assert result.poc is mirror.poc is result.val is mirror.val is None
    assert result.vwap == row.close and mirror.vwap == MIRROR - row.close
    market = fixture()
    strategy = build_strategy("TC-01")
    pool_map = LiquidityPoolMapFactor().evaluate(market, "")
    factors = {
        LiquidityPoolMapFactor.module_id: pool_map,
        "ROLLING_VP_POC_V1": {"status": result.status},
    }
    assert (
        strategy.entry.evaluate_with_diagnostics(market, "1D_RANGE|4H_RANGE", factors)[1]
        == "POC_AMBIGUOUS"
    )


def test_track_c_tc_f02_cache_content_symbol_and_fold_identity():
    bars = tuple(
        bar("5m", row.close_ms, 97 + i % 4, 116 + i % 5, 104, volume=7 + i, taker=0)
        for i, row in enumerate(series("5m", 75))
    )
    cache = RollingVpCache(3)
    for index in range(0, 63, 3):
        delta = D(5 if index % 2 else 2)
        window = bars[index : index + 12]
        for symbol in ("BTCUSDT", "ETHUSDT"):
            subset = tuple(replace(row, symbol=symbol) for row in window)
            expected = compute_rolling_vp_stateless(subset, delta, TICK)
            assert encode(cache.compute(subset, delta, TICK)) == encode(expected)
            modified = (*subset[:6], replace(subset[6], volume=D(1000)), *subset[7:])
            changed = compute_rolling_vp_stateless(modified, delta, TICK)
            assert changed.total_volume != expected.total_volume
            assert encode(cache.compute(modified, delta, TICK)) == encode(changed)
            assert encode(cache.compute(subset, delta, TICK)) == encode(expected)
        if index == 24:
            cache.reset()
    early = bars[:12]
    assert cache.compute(early, D(5), TICK) == compute_rolling_vp_stateless(early, D(5), TICK)


def test_track_c_tc_f03_pre_trigger_atr_and_partial_coverage():
    market = fixture()
    factor = LiquidityPoolMapFactor()
    base = factor.evaluate(market, "")
    changed = change_frame(market, "4h", -1, {"high": D(900), "low": D(6)})
    changed = change_frame(changed, "1h", -1, {"high": D(900), "low": D(6)})
    actual = factor.evaluate(changed, "")
    assert actual["atr_trig"] != base["atr_trig"]
    assert actual["sell_side_pools"] == base["sell_side_pools"]
    assert actual["buy_side_pools"] == base["buy_side_pools"]
    fast = fixture(fast=True)
    cutoff = NOW - FRAMES["15m"]
    assert liquidity_pools(fast, "15m", cutoff)
    without_tail = replace(fast, bars={**fast.bars, "15m": fast.bars["15m"][:-5]})
    with pytest.raises(ResearchError, match="DATA_GAP:15m"):
        liquidity_pools(without_tail, "15m", cutoff)
    without_h4 = replace(
        fast, bars={**fast.bars, "4h": fast.bars["4h"][:-3] + fast.bars["4h"][-2:]}
    )
    with pytest.raises(ResearchError, match="DATA_GAP:4h"):
        liquidity_pools(without_h4, "15m", cutoff)
    without_h1 = replace(
        fast, bars={**fast.bars, "1h": fast.bars["1h"][:-3] + fast.bars["1h"][-2:]}
    )
    with pytest.raises(ResearchError, match="DATA_GAP:1h"):
        liquidity_pools(without_h1, "15m", cutoff)


def test_track_c_tc_f05_locked_four_hour_criteria():
    atr = D(10)
    for sign in (1, -1):
        good = [sign * D(value) for value in ("1.01", "0.01", "5.01", "0.01")]
        piv = (Pivot(D(40), 0, 1), Pivot(D(40 + 2 * sign), 2, 3))
        assert directional_4h(sign, *good, atr, piv, piv)
        for index, threshold in enumerate(("1", "0", "5", "0")):
            boundary = list(good)
            boundary[index] = sign * D(threshold)
            assert not directional_4h(sign, *boundary, atr, piv, piv)
        assert not directional_4h(sign, *good, atr, tuple(reversed(piv)), tuple(reversed(piv)))
    assert classify_4h(series("4h", 90, low=100, high=100, close=100)) == "INVALID_ATR:4h"
    assert classify_4h(series("4h", 90)) == "PIVOT_INSUFFICIENT:4h"
    assert classify_4h(fixture().bars["4h"]) == "RANGE"
    assert family_for("1D_UP|4H_DOWN", 1, "DUAL_CONTEXT") == "TREND_PULLBACK_SFP"
    assert family_for("1D_DOWN|4H_UP", -1, "DUAL_CONTEXT") == "TREND_PULLBACK_SFP"
    assert family_for("1D_UP|4H_TRANSITION", -1, "DUAL_CONTEXT") is None
    assert family_for("1D_DOWN|4H_TRANSITION", 1, "DUAL_CONTEXT") is None


def test_track_c_tc_f05_raw_double_sweep_precedes_directional_filters():
    market = fixture(trend=True)
    bars = (*market.bars["1h"][:-1], bar("1h", NOW, 90, 120, 107, opened=105, volume=150))
    pool_map = {
        "status": "OK",
        "atr_trig": D(20),
        "sell_side_pools": (LiquidityPool("1h", "SELL_SIDE", "EQL", D(96), 2, 1, 2, 3),),
        "buy_side_pools": (LiquidityPool("4h", "BUY_SIDE", "EQH", D(113), 2, 1, 2, 3),),
    }
    # The close-position threshold admits LONG only, but the earlier raw veto sees both sides.
    levels = (*pool_map["sell_side_pools"], *pool_map["buy_side_pools"])
    assert select_sweep(levels, bars, 1, D(20), TICK, D("0.35"))
    assert select_sweep(levels, bars, -1, D(20), TICK, D("0.35")) is None
    assert raw_sfp(pool_map, bars, TICK, D("0.35")) == (None, "AMBIGUOUS_OUTSIDE_DOUBLE_SWEEP")
    changed = replace(market, bars={**market.bars, "1h": bars})
    assert (
        build_strategy("TC-01").entry.evaluate_with_diagnostics(
            changed,
            "1D_UP|4H_UP",
            {"LIQUIDITY_POOL_MAP_V1": pool_map},
        )[1]
        == "AMBIGUOUS_OUTSIDE_DOUBLE_SWEEP"
    )


def test_track_c_radar_offline_provenance_and_degradation():
    market = fixture()
    result = build_market_structure_radar_context(market)
    assert result["evidence_class"] == "LOCAL_ARCHIVE_OR_SYNTHETIC_DIAGNOSTIC"
    assert set(result["provenance"]) == {
        "volume_profile",
        "liquidity_pools",
        "taker_flow",
        "sweep_recovery",
    }
    assert result["orderflow"]["status"] == "OK"
    assert isinstance(result["volume_profile_7d"]["poc"], str)
    minimal = replace(market, bars={"1h": market.bars["1h"]})
    unavailable = build_market_structure_radar_context(minimal)
    assert unavailable["volume_profile_7d"]["status"] == "FEATURE_WARMUP:4h"
    assert unavailable["orderflow"]["status"] == "UNAVAILABLE"


def test_track_c_tc_f06_synthetic_batch_reuses_slots_and_reconciles_dsr(tmp_path, monkeypatch):
    tape = tape_for(fixture())
    windows = {
        "IS": SimpleNamespace(start_ms=NOW, end_ms=NOW + 2 * HOUR),
        "WF1": SimpleNamespace(start_ms=NOW + 2 * HOUR, end_ms=NOW + 4 * HOUR),
    }
    monkeypatch.setattr(evaluation, "PACKAGE2_PARTITIONS", tuple(windows))
    monkeypatch.setattr(
        evaluation, "package2_plan", lambda: SimpleNamespace(select=windows.__getitem__)
    )
    store = SimpleNamespace(dataset=lambda *args, **kwargs: (None, (tape,)))
    registry = TrackCRegistry(tmp_path / "track_c_experiments.sqlite")
    research = evaluation.Evaluation(store, registry)
    research.batch({"TC-01": (CORE, None)})
    assert len(registry.rows()) == 1 and registry.rows()[0]["state"] == "COMPLETED"
    trial = research.trials["TC-01"]
    assert len(trial["scenarios"]) == 7
    assert {item["spec_hash"] for item in trial["scenarios"].values()} == {trial["spec_hash"]}
    assert trial["cost_sensitivity"]["IS"]
    (evidence,) = trial["sweep_recovery_flow_proxy"]["IS"].values()
    assert evidence["cvd_divergence_D"] is not None
    p3 = [
        {
            "slot": slot,
            "state": "COMPLETED",
            "spec_hash": str(index),
            "metrics_summary": {
                "modes": {
                    mode: {"is_and_wf_daily_sharpe": str(D(index) / 100)}
                    for mode in evaluation.MODES
                },
            },
        }
        for index, slot in enumerate(sorted(P3_SLOTS))
    ]
    before = reconcile(p3, research.trials)
    after = reconcile(p3, {**research.trials, "RNC-01": trial, "AUC-01": trial})
    assert (before["M_P3"], before["M_global"], after["M_global"]) == (9, 10, 12)
    for mode in evaluation.MODES:
        assert after["by_mode"][mode]["dsr_global"]["TC-01"]["trial_count"] == 12
