from hashlib import sha256
from pathlib import Path

import pytest
from fixtures.generate import END_MS, SIGNAL_END, START_MS
from quant_research._common import MINUTE, ResearchError, digest, encode, exact
from quant_research.baseline_b2 import BASELINE_FUNNEL, BaselineB2, to_core_market
from quant_research.data_store import WARMUP_BARS
from quant_research.metrics import calculate_metrics
from quant_research.report import build_report
from quant_research.simulator import SimulationConfig, Simulator

from quant_core import engine_v1, risk_v1, strategy_v1
from quant_core.collector import WARM_BARS
from quant_core.model import DEFAULT_POLICY


def simulate(store, symbol="BTCUSDT"):
    manifest, tapes = store.dataset((symbol,), start_ms=START_MS, end_ms=END_MS)
    run = Simulator(SimulationConfig(START_MS, END_MS)).run(tapes, BaselineB2)
    return manifest, run


@pytest.mark.parametrize(
    ("symbol", "family", "direction"),
    [
        ("BTCUSDT", "TREND_PULLBACK", "LONG"),
        ("ETHUSDT", "EARLY_CONTINUATION", "SHORT"),
    ],
)
def test_adapter_invokes_frozen_core_read_only_and_executed_trades(
    fixture_store, monkeypatch, symbol, family, direction
):
    store = fixture_store(symbol=symbol, family=family, direction=direction)
    names = [
        (strategy_v1, "setup_candidates"),
        (strategy_v1, "trigger"),
        (strategy_v1, "regime"),
        (risk_v1, "prices"),
        (risk_v1, "market_plan"),
        (engine_v1, "crossed_levels"),
    ]
    original_setup, original_plan = strategy_v1.setup_candidates, risk_v1.market_plan
    before_db = store.path.read_bytes()
    hashes = {
        module.__file__: sha256(Path(module.__file__).read_bytes()).hexdigest()
        for module, _ in names
    }
    calls = []

    def spy(module, name):
        original = getattr(module, name)

        def traced(*args, **kwargs):
            calls.append((name, args))
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, traced)

    for module, name in names:
        spy(module, name)
    manifest, replay = simulate(store, symbol)
    assert store.path.read_bytes() == before_db
    assert all(
        sha256(Path(path).read_bytes()).hexdigest() == fingerprint
        for path, fingerprint in hashes.items()
    )
    assert {name for name, _ in calls} >= {name for _, name in names}
    assert WARMUP_BARS == WARM_BARS
    assert (
        BaselineB2().spec.parameters["frozen_kernel_sha256"]["risk_v1.py"]
        == hashes[risk_v1.__file__]
    )
    setup_args = next(args for name, args in calls if name == "setup_candidates")
    market = setup_args[0]
    assert market.evaluated_ms == START_MS and setup_args[2] is DEFAULT_POLICY
    active, diagnostics = exact(original_setup)(*setup_args)
    assert active[0]["family"] == family and diagnostics["screen"] == "SETUP_FOUND"
    assert to_core_market(store.slice(symbol, START_MS)) == market
    plan_args = next(args for name, args in calls if name == "market_plan")
    plan, errors = exact(original_plan)(*plan_args)
    assert errors == []
    (trade,) = replay.trades
    assert trade.intent.entry.direction == direction and trade.intent.entry.family == family
    assert (
        trade.intent.entry.entry_low == plan["entry_low"]
        and trade.intent.exit.hard_stop == plan["hard_stop"]
    )
    assert trade.intent.exit.risk_per_base == plan["unit_stop_loss_usdt"]
    assert trade.opened.time_ms == trade.intent.entry.decision_ms + 5 * MINUTE
    assert trade.opened.time_ms > SIGNAL_END + 15 * MINUTE
    report = build_report(manifest, BaselineB2().spec, replay, validation={})
    assert set(BASELINE_FUNNEL) <= report["signal_funnel"]["counts"].keys()
    assert report["signal_funnel"]["counts"]["EXECUTABLE"] == 1
    assert report["baseline"]["metrics"]["trade_count"] == 1


@pytest.mark.parametrize(
    ("variant", "required"),
    [
        ("chop", "REGIME_NOT_DIRECTIONAL"),
        ("misaligned", "ONE_HOUR_TREND_NOT_ALIGNED"),
        ("no-family", "NO_FAMILY_MATCH"),
        ("expired", "TRIGGER_EXPIRED"),
        ("tight", "FILTER_REJECTED"),
    ],
)
def test_signal_funnel_distinguishes_core_screen_and_episode_outcomes(
    fixture_store, variant, required
):
    _, result = simulate(fixture_store(variant=variant))
    reasons = [row.reasons for row in result.decisions if row.code == required and row.reasons]
    assert reasons
    assert not result.trades
    if variant == "tight":
        assert any(
            "FIRST_OBSTACLE_ROOM_INSUFFICIENT" in row or "TP1_AFTER_COST_R_INSUFFICIENT" in row
            for row in reasons
        )


def test_warmup_does_not_use_a_later_completed_daily_bar(fixture_store):
    with pytest.raises(ResearchError, match="Insufficient warmup.*1d.*need 32, found 31"):
        simulate(fixture_store(warmup=31))


def test_future_bar_mutations_leave_decisions_and_observed_fills_byte_identical(fixture_store):
    cutoff = SIGNAL_END + 40 * MINUTE
    baseline_db = fixture_store("original")
    future_db = fixture_store("changed", mutate_after=cutoff)
    original_manifest, original = simulate(baseline_db)
    altered_manifest, altered = simulate(future_db)
    assert original_manifest.manifest_hash != altered_manifest.manifest_hash
    assert encode(baseline_db.slice("BTCUSDT", cutoff)) == encode(
        future_db.slice("BTCUSDT", cutoff)
    )
    assert encode(baseline_db.slice("BTCUSDT", cutoff + 5 * MINUTE)) != encode(
        future_db.slice("BTCUSDT", cutoff + 5 * MINUTE)
    )

    def visible(run):
        return encode(
            {
                "signals": [row for row in run.decisions if row.decision_ms <= cutoff],
                "fills": [
                    fill
                    for trade in run.trades
                    for fill in (trade.opened, *trade.exits)
                    if fill.time_ms <= cutoff
                ],
            }
        )

    assert len(original.trades) and len(altered.trades)
    assert any(row.time_ms == cutoff for row in original.trades[0].exits)
    assert visible(original) == visible(altered)
    assert original.ledger_hash != altered.ledger_hash
    _, replay = simulate(baseline_db)
    assert encode(original.trades) == encode(replay.trades)
    assert digest(calculate_metrics(original)) == digest(calculate_metrics(replay))


def test_archive_row_cache_preserves_canonical_source_hashes(fixture_store):
    snapshot = fixture_store().slice("BTCUSDT", START_MS)
    market = to_core_market(snapshot)
    assert market.source["source_publication_sha256"] == digest(snapshot)
    for frame, bars in market.bars.items():
        for core, row in zip(bars, snapshot.bars[frame], strict=True):
            assert core.source["source_row_sha256"] == digest(row)
