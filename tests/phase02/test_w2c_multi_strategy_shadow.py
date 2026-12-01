"""Wave II-C static factors, boundary routing, and causal S9 shadow integration."""

import ast
from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from pathlib import Path
import sqlite3

import pytest

from quant_core.cli import offline_scope, read_s9_product_activation
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.factor_registry import D1_REGIME, FACTOR_REGISTRY_V1, FactorRegistryV1
from quant_core.fixtures import VENUE_START_MS, FixtureClock, FixtureTransport
from quant_core.market_context.contracts import FundingPoint, OiPoint
from quant_core.model import digest
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.prospective_scorecard import ActualTrade, ProspectiveScorecard, SIGNALS, TRADES
from quant_core.regime_router import (
    NO_ELIGIBLE_STRATEGY,
    SHADOW_STRATEGY_IDS,
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TREND_PULLBACK_SHADOW_V1,
    RegimeRouter,
)
from quant_core.strategy_b2_adapter import B2_STRATEGY_SPEC
from quant_core.strategy_catalog import DEFAULT_STRATEGY_CATALOG, CatalogEntry
from quant_core.strategy_contracts import (
    FRAME_WIDTH_MS,
    StrategyContractError,
    StrategyEvaluationInput,
    canonical_sha256,
)
from quant_core.strategy_journal_v2 import StrategyJournalV2Reader
from quant_core.strategy_runtime import (
    CausalAdapterInputProvider,
    FixtureInputProvider,
    StrategyRuntime,
    build_shared_generation,
)
from quant_core.strategy_selection import (
    SelectionManager,
    build_selection_document,
    default_b2_selection,
)
from quant_transport.budget import BudgetLedger

from test_s9_strategy_runtime import _private_dir, _write_bound_artifacts


SYMBOL = "BTCUSDT"
TICK = 1_735_689_600_000
HOUR = FRAME_WIDTH_MS["1h"]
LOCAL = FRAME_WIDTH_MS["4h"]
STEP = FRAME_WIDTH_MS["5m"]
SHA = "a" * 64


@dataclass(frozen=True)
class _Bar:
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


def _bar(frame, close, *, opened="100", high="101", low="99", price="100", volume="50"):
    return _Bar(SYMBOL, frame, close - FRAME_WIDTH_MS[frame], close, close,
                *map(Decimal, (opened, high, low, price, volume)))


def _inputs(*, squeeze=False, tick=TICK):
    bars = {}
    for frame, count in (("1d", 44), ("4h", 44), ("1h", 48), ("5m", 13)):
        width = FRAME_WIDTH_MS[frame]
        end = tick // width * width
        bars[frame] = tuple(_bar(frame, end - (count - i - 1) * width) for i in range(count))
    if squeeze:
        local = bars["4h"]
        bars["4h"] = tuple(
            _bar("4h", bar.close_ms, high="104", low="96") if i < 27 else
            _bar("4h", bar.close_ms, high="100.2", low="99.8")
            for i, bar in enumerate(local[:-1])
        ) + (_bar("4h", local[-1].close_ms, high="101.2", low="99.8", price="101"),)
        bars["5m"] = tuple(replace(bar, close=Decimal("100.5")) for bar in bars["5m"])
    else:
        hourly = bars["1h"]
        bars["1h"] = tuple(
            replace(bar, low=Decimal(98)) if i % 8 == 3 else bar
            for i, bar in enumerate(hourly[:-1])
        ) + (_bar("1h", hourly[-1].close_ms, opened="101", low="97", high="103",
                  price="102", volume="100"),)
    points = tuple(
        OiPoint(SYMBOL, tick - (13 - i) * STEP, tick - (13 - i) * STEP,
                quantity=Decimal(100 + i), unit="BASE", base_asset="BTC",
                unit_evidence_sha=SHA, unit_available_ms=tick - 14 * STEP)
        for i in range(13)
    )
    return StrategyEvaluationInput(
        SHA, tick, tick, SYMBOL, "SYNTHETIC_QA_ONLY", "OFFLINE_FIXTURE_V2", SHA,
        bars, (), points, {},
    )


def _strategy(strategy_id):
    return DEFAULT_STRATEGY_CATALOG.get(strategy_id, "1").instantiate()


def _trend_inputs(*, tick=TICK, short=False):
    inputs = _inputs(tick=tick)
    bars = dict(inputs.bars)
    for frame in ("1d", "4h"):
        bars[frame] = tuple(
            _bar(frame, bar.close_ms, opened=price - 1, high=price + 1,
                 low=price - 2, price=price)
            for price, bar in enumerate(bars[frame], start=60)
        )
    m15 = FRAME_WIDTH_MS["15m"]
    previous_hour = (tick - m15) // HOUR * HOUR
    bars["1h"] = tuple(
        _bar("1h", bar.close_ms, high="104" if bar.close_ms == previous_hour - HOUR else "101")
        if bar.close_ms != previous_hour else
        _bar("1h", bar.close_ms, low="99.6")
        for bar in bars["1h"]
    )
    bars["15m"] = (
        _bar("15m", tick - m15, opened="100", high="100.1", low="99.5", price="99.9"),
        _bar("15m", tick, opened="99.9", high="101.2", low="99.8", price="100.6"),
    )
    if short:
        bars = {frame: tuple(
            replace(bar, open=200 - bar.open, low=200 - bar.high,
                    high=200 - bar.low, close=200 - bar.close)
            for bar in rows
        ) for frame, rows in bars.items()}
    funding = (FundingPoint(SYMBOL, tick - HOUR, tick - HOUR, tick - HOUR, Decimal("0.0001")),)
    return replace(inputs, bars=bars, funding=funding)


def test_static_registry_determinism_and_no_registration_path():
    inputs = _inputs()
    registry = FactorRegistryV1()
    with localcontext() as context:
        context.prec = 3
        reduced_precision = registry.evaluate(D1_REGIME, inputs)
    assert reduced_precision == FACTOR_REGISTRY_V1.evaluate(D1_REGIME, inputs) == ("RANGE",) * 6
    spec = registry.get(D1_REGIME)
    assert spec.required_finalized_frames == ("1d",)
    with pytest.raises(FrozenInstanceError):
        spec.evaluator = lambda *_: ("TREND_DOWN",)
    with pytest.raises(TypeError):
        registry.specs["DYNAMIC"] = spec
    with pytest.raises(TypeError):
        FactorRegistryV1(specs={"DYNAMIC": spec})
    with pytest.raises(StrategyContractError, match="UNKNOWN_FACTOR_ID"):
        registry.evaluate("os.system", inputs)


@pytest.mark.parametrize("issue", ("future_close", "late_publication", "forming"))
def test_factor_rejects_unfinalized_or_future_bars(issue):
    inputs = _inputs()
    rows = inputs.bars["1d"]
    invalid = {
        "future_close": _bar("1d", TICK + FRAME_WIDTH_MS["1d"]),
        "late_publication": replace(rows[-1], available_ms=TICK + 1),
        "forming": replace(rows[-1], finalized=False),
    }[issue]
    with pytest.raises(StrategyContractError, match="FACTOR_BAR_NOT_FINAL_OR_VISIBLE"):
        FACTOR_REGISTRY_V1.evaluate(D1_REGIME, replace(inputs, bars={**inputs.bars, "1d": (*rows[:-1], invalid)}))


def test_regime_confirmation_uses_distinct_closes_and_abstains_on_bad_evidence():
    source = _inputs()
    router = RegimeRouter()
    assert router.route(source).strategy_id == SWEEP_RECLAIM_SHADOW_V1
    rows = source.bars["4h"]
    first = _bar("4h", TICK, high="103", price="102.5")
    bars = {**source.bars, "4h": (*rows[:-1], first)}
    noisy = replace(source, bars=bars)
    assert router.route(noisy).local == "RANGE"
    assert router.route(replace(noisy, cycle_ms=TICK + STEP)).local == "RANGE"
    second = _bar("4h", TICK + LOCAL, opened="102.5", low="101.5", high="104", price="103.5")
    confirmed = replace(noisy, bars={**bars, "4h": (*bars["4h"][1:], second)},
                        cycle_ms=TICK + LOCAL, bar_cutoff_ms=TICK + LOCAL)
    assert router.route(confirmed).local == "TREND_UP"
    for invalid in (
        replace(noisy, bars={**bars, "4h": bars["4h"][:-1]}),
        replace(noisy, cycle_ms=TICK + 3 * STEP),
        replace(noisy, bars={**bars, "4h": (*rows[:-1], _bar("4h", TICK, high="110"))}),
    ):
        assert router.route(invalid).strategy_id == NO_ELIGIBLE_STRATEGY


@pytest.mark.parametrize("strategy_id", (SWEEP_RECLAIM_SHADOW_V1, SQUEEZE_OI_SHADOW_V1))
def test_complementary_shadow_signals_and_causal_oi(strategy_id):
    inputs = _inputs(squeeze=strategy_id == SQUEEZE_OI_SHADOW_V1)
    strategy = _strategy(strategy_id)
    output = strategy.evaluate_cycle(inputs)
    assert output == strategy.evaluate_cycle(inputs)
    assert output.market_status == "WATCH"
    assert output.episode is output.plan is None
    assert output.diagnostics["shadow_signal"]["direction"] == "LONG"
    other = next(sid for sid in SHADOW_STRATEGY_IDS if sid != strategy_id)
    assert _strategy(other).evaluate_cycle(inputs).market_status == "NO_SETUP"
    assert strategy.evaluate_cycle(replace(inputs, drain_only=True)).market_status == "NO_SETUP"
    if strategy_id == SQUEEZE_OI_SHADOW_V1:
        points = inputs.oi
        assert output.diagnostics["shadow_signal"]["oi_delta_base"] == Decimal(12)
        for invalid in (
            (), points[:-1], tuple(replace(p, event_ms=p.event_ms - STEP) for p in points),
            (*points[:-1], replace(points[-1], available_ms=TICK + 1)),
            (*points[:-1], replace(points[-1], receipt_ms=TICK + 1)),
            (*points[:-1], replace(points[-1], unit_available_ms=TICK + 1)),
            (*points[:-1], replace(points[-1], unit="UNKNOWN")),
        ):
            assert strategy.evaluate_cycle(replace(inputs, oi=invalid)).market_status == "NO_SETUP"


def test_s9_default_off_and_only_frozen_b2_can_be_production(tmp_path):
    catalog = DEFAULT_STRATEGY_CATALOG
    assert catalog.eligible_allowed_keys() == ((B2_STRATEGY_SPEC.strategy_id, "1"),)
    assert default_b2_selection().shadow == ()
    assert read_s9_product_activation(tmp_path / "not-activated") is None
    for strategy_id in SHADOW_STRATEGY_IDS:
        entry = catalog.get(strategy_id, "1")
        assert entry.spec.parameters["shadow_only"] is True
        assert entry.spec.parameters["production_eligible"] is False
        with pytest.raises(StrategyContractError, match="STRATEGY_CEILING_VIOLATION"):
            entry.spec.identity("ELIGIBLE")
        with pytest.raises(StrategyContractError, match="UNAPPROVED_NON_SYNTHETIC_STRATEGY"):
            CatalogEntry(entry.spec, lambda: entry.instantiate())


def test_cycle_boundary_rollback_and_scorecard_causal_completion(tmp_path):
    now = datetime(2026, 12, 2, tzinfo=UTC)
    paths = [_private_dir(tmp_path / tag) for tag in ("source", "config", "b2", "shadow", "control")]
    source, cfg, legacy, shadow, control = paths
    clock = FixtureClock(VENUE_START_MS)
    ledger = BudgetLedger(source / "evidence.sqlite", clock=clock, boot="w2c-offline")
    provider = CausalAdapterInputProvider(evidence_db=ledger.path, lineage_origin=ORIGIN_FIXTURE)
    generations = {}
    for strategy_id in SHADOW_STRATEGY_IDS:
        publication = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock),
                              origin=ORIGIN_FIXTURE)
        cycle = publication["as_of_ms"]
        original = provider.acquire(cycle_ms=cycle, symbols=(SYMBOL,))
        tick = original.bar_cutoff_ms // STEP * STEP
        assert tick % LOCAL == 0
        inputs = (_trend_inputs(tick=tick) if strategy_id == TREND_PULLBACK_SHADOW_V1
                  else _inputs(squeeze=strategy_id == SQUEEZE_OI_SHADOW_V1, tick=tick))
        bars = {
            frame: tuple(replace(bar, available_ms=original.cycle_ms) for bar in rows)
            for frame, rows in inputs.bars.items()
        }
        generations[cycle] = build_shared_generation(
            cycle_ms=cycle, bar_cutoff_ms=original.bar_cutoff_ms,
            evidence_lane=original.evidence_lane, source_origin=original.source_origin,
            source_publication_sha256=original.source_publication_sha256,
            symbol_snapshots={SYMBOL: replace(
                original.symbols[SYMBOL], bars=bars, oi=inputs.oi,
                funding=inputs.funding or original.symbols[SYMBOL].funding,
            )},
            source_kind=original.source_kind,
        )
        clock.advance(LOCAL)
    rollback_boundary = next(reversed(generations))
    publication = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock),
                          origin=ORIGIN_FIXTURE)
    last = publication["as_of_ms"]
    generations[last] = provider.acquire(cycle_ms=last, symbols=(SYMBOL,))
    provider = FixtureInputProvider(lambda cycle, _symbols: generations[cycle])
    eligible = (B2_STRATEGY_SPEC.strategy_id, "1")

    def selection(generation, previous=None):
        shadows = tuple(((sid, "1"), (SYMBOL,)) for sid in SHADOW_STRATEGY_IDS) if generation == 1 else ()
        return build_selection_document(
            selection_id=f"w2c-selection-{generation}", generation=generation, eligible_entry_key=eligible,
            eligible_symbols=(SYMBOL,), shadow_entries=shadows, previous_selection_sha256=previous,
        )

    original_selection = selection(1)
    sel, approval, config, release, feishu = _write_bound_artifacts(cfg, original_selection, now_utc=now)
    rollback = selection(2, canonical_sha256(original_selection))
    manager = SelectionManager(
        selection_path=sel, approval_path=approval, config_path=config, release_manifest_path=release,
        feishu_config_path=feishu, require_owner_only_mode=True,
    )
    runtime = StrategyRuntime(selection_manager=manager, input_provider=provider,
                              shadow_root=shadow, legacy_state_dir=legacy)
    baseline = StrategyRuntime(selection_manager=SelectionManager(), input_provider=provider,
                               shadow_root=_private_dir(control / "shadow"),
                               legacy_state_dir=_private_dir(control / "legacy"))

    def stage_rollback():
        _write_bound_artifacts(cfg, rollback, now_utc=now, approval_id="w2c-rollback")

    rounds = []
    for cycle in generations:
        hooks = {(*eligible, SYMBOL): stage_rollback} if cycle == rollback_boundary else {}
        result = runtime.run_cycle(cycle, now_utc=now, before_commit_hooks=hooks, symbols=(SYMBOL,))
        reference = baseline.run_cycle(cycle, now_utc=now, symbols=(SYMBOL,))
        assert result.cycle_status == "CYCLE_COMPLETED"
        assert result.production_card_ids == reference.production_card_ids
        rounds.append(result)
    rolled_back = rounds[-1]
    assert [r.selection_identity["generation"] for r in rounds] == [1, 1, 1, 2]
    assert rolled_back.shadow_outcomes == ()
    assert rounds[-2].deferred_next_generation["generation"] == 2

    score = ProspectiveScorecard(shadow / "prospective.sqlite")
    past = utc_timestamp(TICK - HOUR)
    assert score.reconcile(ActualTrade("manual", None, SYMBOL, "LONG", past, past, "0", "HUMAN_LOGGED"))
    samples = []
    for result, strategy_id in zip(rounds[:-1], SHADOW_STRATEGY_IDS, strict=True):
        outcome = next(o for o in result.shadow_outcomes if o.strategy_id == strategy_id)
        assert outcome.status == "WATCH"
        assert outcome.card_id not in result.production_card_ids
        path = Path(result.cycle_receipt_path)
        assert score.capture_shadow_cycle(path, cycle_id=result.cycle_id) == 1
        assert score.capture_shadow_cycle(path, cycle_id=result.cycle_id) == 0
        card = StrategyJournalV2Reader(Path(outcome.journal_path)).card(outcome.card_id)
        assert card["journal_lane"] == "SHADOW"
        sample = digest([outcome.card_id, card["evidence_sha256"], result.bar_cutoff_ms // STEP * STEP])
        samples.append(sample)
        assert score.read_hypothetical(score.path, sample_id=sample, symbol=SYMBOL)["outcome_status"] == "PENDING"
    assert score.capture_shadow_cycle(Path(rolled_back.cycle_receipt_path), cycle_id=rolled_back.cycle_id) == 0

    end_ms = TICK + 3 * LOCAL
    assert score.observe_expired(observed_ms=end_ms - 1, load_bars=lambda _: None) == 0
    for sample in samples:
        with pytest.raises(ValueError, match="SCORECARD_TRADE_LINK"):
            score.reconcile(ActualTrade("shadow-link", sample, SYMBOL, "LONG", past, past, "0", "HUMAN_LOGGED"))
    path_bars = tuple(_bar("5m", end, high="104") for end in range(TICK + STEP, end_ms + STEP, STEP))
    path_bars = (*path_bars[:-1], replace(path_bars[-1], available_ms=end_ms + 1))
    assert score.observe_expired(observed_ms=end_ms, load_bars=lambda _: path_bars) == 3
    with sqlite3.connect(score.path) as db:
        assert db.execute(f"SELECT trade_id FROM {TRADES}").fetchall() == [("manual",)]
        assert db.execute(f"SELECT COUNT(*) FROM {SIGNALS} WHERE hypothetical_net_return_bps IS NOT NULL").fetchone() == (0,)
        with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_SIGNAL"):
            db.execute(f"UPDATE {SIGNALS} SET market_status='EXECUTABLE'")
    assert score.read_hypothetical(score.path, sample_id=samples[0], symbol=SYMBOL)["outcome_status"] == "COMPLETED"
    assert score.read_hypothetical(score.path, sample_id=samples[1], symbol=SYMBOL)["outcome_status"] == "COMPLETED"
    assert score.read_hypothetical(score.path, sample_id=samples[2], symbol=SYMBOL)["outcome_status"] == "AMBIGUOUS"


def test_wave_iic_sources_have_no_dynamic_loading_or_deferred_modules():
    core = Path(__file__).resolve().parents[2] / "packages/quant_core/src/quant_core"
    for name in ("factor_registry", "regime_router", "shadow_strategies"):
        tree = ast.parse((core / f"{name}.py").read_text())
        assert not {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} & {
            "eval", "exec", "__import__", "IntelligenceEventV1", "WebSocketSentinel",
        }
        assert not any(isinstance(node, ast.Attribute) and node.attr == "import_module"
                       for node in ast.walk(tree))
    assert not (core / "intelligence_event.py").exists()
    assert not (core / "ws_sentinel.py").exists()
