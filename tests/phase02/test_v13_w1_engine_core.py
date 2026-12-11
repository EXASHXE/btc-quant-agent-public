"""Wave 1 engine-core acceptance using only synthetic causal publications."""

import ast
import json
import sqlite3
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path

import pytest
from test_w2a_incremental_and_telemetry import _fixture_budget
from test_w2c_multi_strategy_shadow import HOUR, LOCAL, STEP, TICK, _bar, _inputs, _trend_inputs

from quant_core import admission, cli
from quant_core.admission import CausalAdapter
from quant_core.cli import offline_scope
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.engine_v1 import Engine
from quant_core.fixtures import PRICES, FixtureClock, FixtureTransport, fixture_reply
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, DecisionError, encode
from quant_core.plan_manifest import (
    NOMINAL_CUTOFF_MS,
    RESEARCH_WARMUP_FRAMES,
    NominalPlanManifestV1,
    publication_warmup_frames,
)
from quant_core.radar_runtime import radar_state_path
from quant_core.regime_router import (
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TREND_PULLBACK_SHADOW_V1,
    RegimeRouter,
)
from quant_core.regime_router_v2 import (
    ADMISSION_RULES,
    SWING_MEDIUM_TREND_V1,
    SWING_SHORT_TREND_V1,
    Direction,
    Liquidity,
    RegimeRouterV2,
    RegimeStateV2,
    Structure,
    Volatility,
)
from quant_core.rolling_cache import RollingCache
from quant_core.strategy_b2_adapter import B2_STRATEGY_SPEC, LegacyB2Adapter, verify_b2_byte_parity
from quant_core.strategy_catalog import DEFAULT_STRATEGY_CATALOG
from quant_core.strategy_contracts import (
    FRAME_WIDTH_MS,
    KNOWN_SYMBOLS,
    AdvisoryEligibility,
    EconomicStatus,
    HorizonLane,
    StrategyContractError,
)
from quant_core.strategy_runtime import (
    CausalAdapterInputProvider,
    SharedGenerationSnapshotAdapter,
    discover_multi_horizon,
    slice_for_strategy,
)
from quant_transport.budget import BudgetLedger
from quant_transport.routes import KLINES, SYMBOLS, SourceBlocked

EXPECTED_WARMUP = {"1d": 64, "4h": 96, "1h": 168, "15m": 64, "5m": 64}


@pytest.mark.parametrize(("symbols", "count", "old_weight", "new_weight"), (
    (SYMBOLS, 39, 54, 57), (KNOWN_SYMBOLS, 63, 88, 93),
))
def test_strategy_warmup_keeps_get_count_and_debits_only_hourly_tier(symbols, count, old_weight, new_weight):
    scope = offline_scope("S3_PLAN_A", FixtureClock(), symbols)
    baseline = NominalPlanManifestV1.for_scope(scope, warmup_frames=RESEARCH_WARMUP_FRAMES)
    extended = NominalPlanManifestV1.for_scope(scope)
    assert len(extended.requests) == len(baseline.requests) == count
    assert (baseline.total_weight, extended.total_weight) == (old_weight, new_weight)
    for old, new, old_debit, debit in zip(
        baseline.requests, extended.requests, baseline.weights, extended.weights, strict=True,
    ):
        assert new.method == old.method == "GET"
        if new.route != KLINES:
            assert new == old
            assert debit == old_debit
            continue
        frame = new.params["interval"]
        assert old_debit == 1 and debit == (2 if frame == "1h" else 1)
        assert new.params["limit"] == EXPECTED_WARMUP[frame]
        assert new.params["endTime"] == old.params["endTime"]
        assert new.params["endTime"] + FRAME_WIDTH_MS[frame] <= NOMINAL_CUTOFF_MS
        assert new.params["startTime"] == new.params["endTime"] - (
            EXPECTED_WARMUP[frame] - 1
        ) * FRAME_WIDTH_MS[frame]
        assert tuple(new.params[key] for key in ("symbol", "interval")) == (
            old.params["symbol"], old.params["interval"],
        )


def test_collection_rejects_unsupported_warmup_before_spending(tmp_path):
    clock = FixtureClock()
    transport = FixtureTransport(clock)
    ledger = BudgetLedger(tmp_path / "source.sqlite", clock=clock, boot="warmup-contract")
    with pytest.raises(SourceBlocked, match="INVALID_KLINE_WARMUP_FRAMES"):
        collect(ledger, offline_scope("S3_PLAN_A", clock), transport, origin=ORIGIN_FIXTURE,
                warmup_frames=("1d", "5m"))
    assert transport.weight == 0


@pytest.mark.parametrize("marker", (
    {"kline_warmup_bars": {**EXPECTED_WARMUP, "4h": 64}},
    {"kline_warmup_bars": {**EXPECTED_WARMUP, "4h": 96.0}},
    {"kline_warmup_bars": EXPECTED_WARMUP, "kline_warmup_frames": ["1d"]},
    {"kline_warmup_frames": None},
))
def test_publication_rejects_ambiguous_or_invalid_warmup(marker):
    with pytest.raises(SourceBlocked, match="INVALID_KLINE_WARMUP"):
        publication_warmup_frames(marker)


def test_legacy_and_extended_publications_keep_exact_b2_tail_and_raw_replay(tmp_path, monkeypatch):
    clock = FixtureClock()
    path = tmp_path / "source.sqlite"
    ledger = BudgetLedger(path, clock=clock, boot="warmup-replay")
    legacy = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock),
                     origin=ORIGIN_FIXTURE, warmup_frames=())
    clock.advance(STEP)
    prior_wave = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock),
                         origin=ORIGIN_FIXTURE, warmup_frames=RESEARCH_WARMUP_FRAMES)
    clock.advance(STEP)
    extended = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock),
                       origin=ORIGIN_FIXTURE)
    assert "kline_warmup_frames" not in legacy
    assert prior_wave["kline_warmup_frames"] == list(RESEARCH_WARMUP_FRAMES)
    assert extended["kline_warmup_bars"] == EXPECTED_WARMUP

    monkeypatch.setattr("quant_core.engine_v1.time.time_ns", lambda: TICK * 1_000_000)
    adapter = CausalAdapter(path)
    provider = CausalAdapterInputProvider(evidence_db=path)
    symbol = SYMBOLS[0]
    direct = Journal(tmp_path / "direct.sqlite", create=True, policy=DEFAULT_POLICY)
    shared = Journal(tmp_path / "shared.sqlite", create=True, policy=DEFAULT_POLICY)
    b2 = LegacyB2Adapter()
    for publication, counts in (
        (legacy, dict.fromkeys(EXPECTED_WARMUP, 32)),
        (prior_wave, {frame: 64 if frame in RESEARCH_WARMUP_FRAMES else 32 for frame in EXPECTED_WARMUP}),
        (extended, EXPECTED_WARMUP),
    ):
        cycle = (publication["as_of_ms"] // STEP + 1) * STEP
        scan = publication["scan"]
        market = adapter.read(symbol, scan=scan)
        generation = provider.acquire(cycle_ms=cycle, symbols=(symbol,))
        snapshot = generation.symbols[symbol]
        assert snapshot.legacy_market == market
        assert all(market.bars[frame] == bars[-32:] for frame, bars in snapshot.bars.items())
        assert {frame: len(bars) for frame, bars in snapshot.bars.items()} == counts
        inputs, reason = slice_for_strategy(generation, B2_STRATEGY_SPEC, symbol)
        assert reason is None and inputs.bars == market.bars
        expected = Engine(adapter, direct).evaluate(symbol, scan=scan)
        actual = b2.evaluate_legacy(symbol, adapter=SharedGenerationSnapshotAdapter(generation),
                                    journal=shared, scan=scan)
        assert verify_b2_byte_parity(expected, actual, ignore_recorded_wall_ms=False)["raw_byte_parity"]
    assert b2.replay_legacy_with_adapter(adapter, shared.path, card_id=actual["card_id"],
                                        symbol=symbol)["status"] == "REPLAY_MATCH"


def test_incremental_collection_reuses_strategy_warmup_without_extra_gets(private_state, capsys):
    _fixture_budget(private_state)
    args = ["scan", "--radar-v2", "--state", str(private_state)]
    assert cli.main(args) == 0
    cold = json.loads(capsys.readouterr().out)
    assert (cold["attempts"], cold["total_weight"]) == (39, 57)

    assert cli.main(args) == 0
    warm = json.loads(capsys.readouterr().out)
    assert (warm["cache_mode"], warm["attempts"], warm["total_weight"]) == ("INCREMENTAL", 27, 42)
    assert all(card["cache"] == "INGESTED" for card in warm["radar_v2"]["cards"])

    cache = RollingCache(radar_state_path(private_state), "RESEARCH_OFFLINE")
    cache.path.rename(cache.path.with_suffix(".away"))
    market = CausalAdapter(private_state / "market_evidence.sqlite").read_research(
        SYMBOLS[0], scan=warm["scan"],
    )
    assert {frame: len(bars) for frame, bars in market.bars.items()} == EXPECTED_WARMUP
    assert len(market.source["reused_kline_receipts"]) == len(SYMBOLS) * (sum(EXPECTED_WARMUP.values()) - 1)
    adapter = CausalAdapter(private_state / "market_evidence.sqlite")
    batch = adapter.read_views_batch(SYMBOLS, scan=warm["scan"])
    assert all(pair == adapter.read_views(symbol, scan=warm["scan"]) for symbol, pair in batch.items())
    batch[SYMBOLS[0]][0].source["reused_kline_receipts"][0].clear()
    assert len(batch[SYMBOLS[1]][0].source["reused_kline_receipts"][0]) == 2
    assert cli.main(["replay", "--state", str(private_state), "--card-id", warm["card_ids"][0]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "REPLAY_MATCH"


def _book(cycle, *, wide=False, thin=False):
    bid, ask = ("99.8", "100.2") if wide else ("99.99", "100.01")
    size = "0.01" if thin else "10"
    times = {"source_event_ms": cycle - 2, "received_venue_upper_ms": cycle - 1}
    return {
        "quote": {**times, "values": {"bidPrice": bid, "askPrice": ask, "bidQty": size, "askQty": size}},
        "depth": {**times, "values": {"bids": ((bid, size),), "asks": ((ask, size),), "event_ms": cycle - 1}},
    }


def _regime_inputs(*, trend=1, compression=False, elevated=False, tick=TICK):
    frames = {}
    for frame in ("1d", "4h"):
        width = FRAME_WIDTH_MS[frame]
        end = tick // width * width
        rows = []
        for i in range(64):
            price = Decimal(100) + trend * Decimal(i - 63) / 4
            half_range = Decimal(1)
            if frame == "4h" and i >= 44:
                if compression:
                    half_range = Decimal("0.10")
                elif elevated:
                    half_range = Decimal("2.2")
            rows.append(_bar(
                frame, end - (63 - i) * width, opened=price, high=price + half_range,
                low=price - half_range, price=price,
            ))
        frames[frame] = tuple(rows)
    return replace(_inputs(tick=tick), bars=frames, context=_book(tick))


@pytest.mark.parametrize(("trend", "direction"), ((1, Direction.UP), (-1, Direction.DOWN)))
def test_trend_can_coexist_with_compression_and_admit_multiple_mechanisms(trend, direction):
    route = RegimeRouterV2().route(_regime_inputs(trend=trend, compression=True))
    assert route.state == RegimeStateV2(direction, Structure.TREND, Volatility.LOW, Liquidity.NORMAL)
    assert route.eligible_strategy_ids == (
        TREND_PULLBACK_SHADOW_V1, SWING_SHORT_TREND_V1, SWING_MEDIUM_TREND_V1, SQUEEZE_OI_SHADOW_V1,
    )
    assert 0 < len(ADMISSION_RULES) <= 12


def test_range_normal_high_vol_and_opposing_trends():
    router = RegimeRouterV2()
    flat = router.route(_regime_inputs(trend=0))
    assert flat.state == RegimeStateV2(Direction.NEUTRAL, Structure.RANGE, Volatility.NORMAL, Liquidity.NORMAL)
    assert flat.eligible_strategy_ids == (SWEEP_RECLAIM_SHADOW_V1,)
    up = _regime_inputs()
    assert router.route(up).state.volatility == Volatility.NORMAL
    high = router.route(_regime_inputs(elevated=True))
    assert high.state.volatility == Volatility.HIGH
    assert high.eligible_strategy_ids == ()
    opposing = replace(up, bars={**up.bars, "4h": _regime_inputs(trend=-1).bars["4h"]})
    conflict = router.route(opposing)
    assert conflict.state.structure == Structure.TRANSITION
    assert conflict.eligible_strategy_ids == ()


@pytest.mark.parametrize("failure", ("missing", "wide", "thin", "late", "late_depth", "stale", "crossed"))
def test_liquidity_veto_is_immediate_and_fails_closed(failure):
    inputs = _regime_inputs()
    context = _book(TICK, wide=failure == "wide", thin=failure == "thin")
    if failure == "missing":
        del context["depth"]
    elif failure == "late":
        context["quote"]["received_venue_upper_ms"] = TICK + 1
    elif failure == "late_depth":
        context["depth"]["values"]["event_ms"] = TICK + 1
    elif failure == "stale":
        context["quote"]["source_event_ms"] = TICK - 60_000
    elif failure == "crossed":
        context["quote"]["values"]["bidPrice"] = "102"
    route = RegimeRouterV2().route(replace(inputs, context=context))
    assert route.state.liquidity == (Liquidity.STRESS if failure in ("wide", "thin") else Liquidity.UNKNOWN)
    assert route.eligible_strategy_ids == ()


def test_prices_require_two_distinct_closes_after_dislocation():
    router = RegimeRouterV2()
    clean = _regime_inputs(trend=0)
    local = clean.bars["4h"]
    shock = (*local[:-1], replace(local[-1], high=Decimal("110")))
    for count in range(3):
        tick = TICK + count * LOCAL
        later = _regime_inputs(trend=0, tick=tick)
        offset = len(shock) - count
        rows = (*shock[count:], *later.bars["4h"][offset:])
        inputs = replace(later, bars={**later.bars, "4h": rows})
        decision = router.route(inputs)
        assert bool(decision.eligible_strategy_ids) == (count == 2)
        assert router.route(replace(inputs, cycle_ms=tick + 50)).eligible_strategy_ids == (
            decision.eligible_strategy_ids
        )


@pytest.mark.parametrize("failure", ("short", "forming", "future", "gap"))
def test_unknown_from_incomplete_noncausal_or_gapped_lookback(failure):
    inputs = _regime_inputs()
    local = inputs.bars["4h"]
    changed = {
        "short": local[1:],
        "forming": (*local[:-1], replace(local[-1], finalized=False)),
        "future": (*local[:-1], replace(local[-1], available_ms=TICK + 1)),
        "gap": (*local[:2], *local[1:]),
    }[failure]
    route = RegimeRouterV2().route(replace(inputs, bars={**inputs.bars, "4h": changed}))
    assert route.state == RegimeStateV2(Direction.UNKNOWN, Structure.UNKNOWN, Volatility.UNKNOWN, Liquidity.NORMAL)
    assert route.eligible_strategy_ids == ()


def test_v1_routes_keep_the_original_single_mechanism_and_no_book_requirement():
    router = RegimeRouter()
    assert router.route(_trend_inputs()).strategy_id == TREND_PULLBACK_SHADOW_V1
    assert router.route(_inputs()).strategy_id == SWEEP_RECLAIM_SHADOW_V1
    assert router.route(_inputs(squeeze=True)).strategy_id == SQUEEZE_OI_SHADOW_V1


class _TrendTransport(FixtureTransport):
    """Synthetic pullback and continuation bars for all three horizon lanes."""

    def __init__(self, clock):
        super().__init__(clock, KNOWN_SYMBOLS)
        self.requests = []

    def send(self, spend, deadline):
        request = spend.request
        self.requests.append(request)
        reply = super().send(spend, deadline)
        if request.route != KLINES:
            return reply
        symbol, frame = request.params["symbol"], request.params["interval"]
        width = FRAME_WIDTH_MS[frame]
        body = json.loads(reply.body)
        for row in body:
            offset = (row[0] + width - TICK) // width
            if frame in ("1d", "4h"):
                slope = Decimal("0.6") if frame == "1d" else Decimal("0.4")
                price = Decimal("102.2") + offset * slope
                opened = price + Decimal("0.1") if offset == -1 else price - Decimal("0.1")
                low = Decimal("1.5") if frame == "4h" else Decimal("0.7")
                values = (opened, price + Decimal("0.3"), price - low, price)
            elif frame == "1h":
                values = {0: ("100", "102.5", "99.8", "102.2"),
                          -1: ("100.1", "101", "99.6", "100"),
                          -2: ("100", "108", "99", "100")}.get(offset, ("100", "101", "99", "100"))
            elif frame == "15m" and offset in (0, -1):
                values = ("99.9", "102.5", "99.8", "102.2") if offset == 0 else ("100", "100.1", "99.5", "99.9")
            else:
                continue
            opened, high, low, close = map(Decimal, values)
            if symbol in KNOWN_SYMBOLS[-2:]:
                opened, high, low, close = 200 - opened, 200 - low, 200 - high, 200 - close
            scale = Decimal(PRICES[symbol]) / 100
            row[1:5] = [format(price * scale, "f") for price in (opened, high, low, close)]
        return fixture_reply(body, headers=reply.headers)


@pytest.fixture
def five_symbol_publication(tmp_path):
    clock = FixtureClock()
    ledger = BudgetLedger(tmp_path / "source.sqlite", clock=clock, boot="batch-fixture")
    publication = collect(ledger, offline_scope("S3_PLAN_A", clock, KNOWN_SYMBOLS),
                          _TrendTransport(clock), origin=ORIGIN_FIXTURE)
    return ledger, publication


def test_batch_views_match_single_bytes_and_keep_sources_private(five_symbol_publication):
    ledger, publication = five_symbol_publication
    adapter = CausalAdapter(ledger.path)
    scan = publication["scan"]

    def view_bytes(pair):
        return tuple(encode(asdict(view)).encode() for view in pair)

    singles = {sym: view_bytes(adapter.read_views(sym, scan=scan)) for sym in KNOWN_SYMBOLS}
    for n in (1, 3, 5):
        symbols = KNOWN_SYMBOLS[:n]
        batch = adapter.read_views_batch(symbols, scan=scan)
        assert tuple(batch) == symbols
        assert {sym: view_bytes(pair) for sym, pair in batch.items()} == {sym: singles[sym] for sym in symbols}
    batch[KNOWN_SYMBOLS[0]][0].source["raw_receipts"][0]["request"]["params"]["mutated"] = True
    batch[KNOWN_SYMBOLS[0]][1].context["depth"]["values"].clear()
    assert view_bytes(batch[KNOWN_SYMBOLS[1]]) == singles[KNOWN_SYMBOLS[1]]


def test_batch_pinned_acquisition_rebuilds_once(five_symbol_publication, monkeypatch):
    ledger, publication = five_symbol_publication
    counts = {"rebuild_publication": 0, "publication_row": 0, "read_store": 0}

    def count(name, method):
        def counted(*args, **kwargs):
            counts[name] += 1
            return method(*args, **kwargs)
        return counted

    for name in counts:
        monkeypatch.setattr(admission, name, count(name, getattr(admission, name)))
    cycle = publication["as_of_ms"]
    singles = CausalAdapterInputProvider(evidence_db=ledger.path)
    expected = singles.acquire(cycle_ms=cycle, symbols=KNOWN_SYMBOLS)
    assert set(counts.values()) == {5}
    provider = CausalAdapterInputProvider(evidence_db=ledger.path, scan_resolver=lambda _: publication["scan"])
    assert provider.acquire(cycle_ms=cycle, symbols=KNOWN_SYMBOLS) == expected
    assert set(counts.values()) == {6}
    assert provider.underlying_read_count == 5 and provider.acquisition_count == 1


def test_batch_refuses_missing_future_corrupt_and_mixed_lane(five_symbol_publication):
    ledger, publication = five_symbol_publication
    scan = publication["scan"]
    adapter = CausalAdapter(ledger.path)
    with pytest.raises(DecisionError, match="UNQUALIFIED_SYMBOL"):
        adapter.read_views_batch((KNOWN_SYMBOLS[0], "XRPUSDT"), scan=scan)
    with pytest.raises(DecisionError, match="NO_DURABLE_PUBLICATION_AS_OF"):
        adapter.read_views_batch(KNOWN_SYMBOLS, scan=scan, as_of_ms=publication["as_of_ms"] - 1)
    with pytest.raises(DecisionError, match="ORIGIN_BINDING"):
        CausalAdapter(ledger.path, lineage_origin="PERSONAL_TRANSPORT_V3").read_views_batch(KNOWN_SYMBOLS, scan=scan)
    with ledger.connection(write=True) as db:
        db.execute("UPDATE debits SET raw=x'00' WHERE id=(SELECT max(id) FROM debits WHERE "
                   "json_extract(request,'$.params.symbol')=?)", (KNOWN_SYMBOLS[-1],))
    with pytest.raises(DecisionError, match="SOURCE_EVIDENCE_INVALID"):
        adapter.read_views_batch(KNOWN_SYMBOLS, scan=scan)


def test_batch_provider_checks_every_projected_lane_and_evaluation_time(five_symbol_publication, monkeypatch):
    ledger, publication = five_symbol_publication
    adapter = CausalAdapter(ledger.path)
    scan = publication["scan"]
    provider = CausalAdapterInputProvider(adapter=adapter, scan_resolver=lambda _: scan)
    pairs = adapter.read_views_batch(KNOWN_SYMBOLS, scan=scan)
    monkeypatch.setattr(adapter, "read_views_batch", lambda *args, **kwargs: pairs)
    cycle = publication["as_of_ms"]
    with pytest.raises(StrategyContractError, match="FUTURE_MARKET_PUBLICATION"):
        provider.acquire(cycle_ms=cycle - 1, symbols=KNOWN_SYMBOLS)
    market, _ = pairs[max(KNOWN_SYMBOLS)]
    market.source["source_lane"] = "PERSONAL_PUBLIC_MARKET_GENUINE"
    with pytest.raises(StrategyContractError, match="MIXED_PUBLICATION_GENERATION"):
        provider.acquire(cycle_ms=cycle, symbols=KNOWN_SYMBOLS)


def test_batch_keeps_first_snapshot_during_concurrent_publication(five_symbol_publication, monkeypatch):
    ledger, first = five_symbol_publication
    ledger.clock.advance(STEP)
    second = collect(ledger, offline_scope("S3_PLAN_A", ledger.clock, KNOWN_SYMBOLS),
                     _TrendTransport(ledger.clock), origin=ORIGIN_FIXTURE)
    # WAL permits a real second connection to expose the newer fixture during projection.
    with sqlite3.connect(ledger.path) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE runs SET state='PUBLISH_PENDING' WHERE id=?", (second["scan"],))
        writer.commit()
        adapter = CausalAdapter(ledger.path)
        project = adapter._market

        def concurrent_project(db, row, symbol, **kwargs):
            if symbol == KNOWN_SYMBOLS[0]:
                writer.execute("UPDATE runs SET state='COMPLETE' WHERE id=?", (second["scan"],))
                writer.commit()
            assert admission.publication_row(db, None, None)["scan"] == first["scan"]
            return project(db, row, symbol, **kwargs)

        monkeypatch.setattr(adapter, "_market", concurrent_project)
        batch = adapter.read_views_batch(KNOWN_SYMBOLS, scan=first["scan"])
        assert all(full.source["source_scan_id"] == first["scan"] for full, _ in batch.values())
    assert CausalAdapter(ledger.path).read(KNOWN_SYMBOLS[0]).source["source_scan_id"] == second["scan"]


def test_all_five_symbols_discover_concurrent_horizons_from_one_publication(tmp_path):
    clock = FixtureClock()
    transport = _TrendTransport(clock)
    ledger = BudgetLedger(tmp_path / "market.sqlite", clock=clock, boot="horizon-discovery")
    publication = collect(ledger, offline_scope("S3_PLAN_A", clock, KNOWN_SYMBOLS), transport,
                          origin=ORIGIN_FIXTURE)
    provider = CausalAdapterInputProvider(evidence_db=ledger.path)
    generation = provider.acquire(cycle_ms=publication["as_of_ms"], symbols=KNOWN_SYMBOLS)
    candidates = discover_multi_horizon(generation)
    assert discover_multi_horizon(generation) == candidates
    assert provider.acquisition_count == 1
    assert provider.underlying_read_count == len(KNOWN_SYMBOLS)
    assert len(transport.requests) == publication["attempts"] == 63
    assert transport.weight == publication["total_weight"] == 93
    assert all(
        {frame: len(bars) for frame, bars in snapshot.bars.items()} == EXPECTED_WARMUP
        for snapshot in generation.symbols.values()
    )
    request_ids = {(request.route, tuple(request.params.items())) for request in transport.requests}
    assert len(request_ids) == 62  # The opening and closing venue-time witnesses share a request shape.

    expected = {
        HorizonLane.INTRADAY: (TREND_PULLBACK_SHADOW_V1, 12),
        HorizonLane.SWING_SHORT: (SWING_SHORT_TREND_V1, 48),
        HorizonLane.SWING_MEDIUM: (SWING_MEDIUM_TREND_V1, 120),
    }
    assert len(candidates) == len(KNOWN_SYMBOLS) * len(expected)
    assert {(candidate.symbol, candidate.horizon_lane) for candidate in candidates} == {
        (symbol, lane) for symbol in KNOWN_SYMBOLS for lane in expected
    }
    for candidate in candidates:
        strategy_id, hours = expected[candidate.horizon_lane]
        assert candidate.strategy_id == strategy_id and candidate.strategy_version == "1"
        assert candidate.advisory_eligibility is AdvisoryEligibility.ENGINEERING_QUALIFIED
        assert candidate.economic_status is EconomicStatus.UNVALIDATED
        payload = candidate.to_canonical_dict()
        assert payload["advisory_eligibility"] == "ENGINEERING_QUALIFIED"
        assert payload["economic_status"] == "UNVALIDATED"
        assert "economic_qualification_status" not in payload
        assert candidate.expiry_ms - candidate.trigger_close_ms == hours * HOUR
        assert candidate.trigger_close_ms == TICK
        short = candidate.symbol in KNOWN_SYMBOLS[-2:]
        assert candidate.direction == ("SHORT" if short else "LONG")
        prices = (candidate.invalidation_price, candidate.reference_price, *candidate.staged_targets)
        assert tuple(sorted(prices, reverse=short)) == prices
        if candidate.horizon_lane == HorizonLane.INTRADAY:
            continue
        entry = DEFAULT_STRATEGY_CATALOG.get(strategy_id, "1")
        inputs, reason = slice_for_strategy(generation, entry.spec, candidate.symbol)
        assert reason is None
        output = entry.instantiate().evaluate_cycle(inputs)
        assert output.market_status == "WATCH"
        assert output.plan is output.episode is None
        assert output.diagnostics["research_candidate"] == candidate.to_canonical_dict()
        assert entry.instantiate().evaluate_cycle(replace(inputs, drain_only=True)).market_status == "NO_SETUP"
    assert DEFAULT_STRATEGY_CATALOG.eligible_allowed_keys() == ((B2_STRATEGY_SPEC.strategy_id, "1"),)


def test_catalog_labels_research_and_frozen_control_without_promoting_either():
    entries = DEFAULT_STRATEGY_CATALOG.manifest()["entries"]
    for entry in entries:
        if entry["is_synthetic_fixture"]:
            assert {"advisory_eligibility", "economic_status"}.isdisjoint(entry)
            continue
        assert entry["advisory_eligibility"] == "ENGINEERING_QUALIFIED"
        assert entry["economic_status"] == ("FROZEN_CONTROL" if entry["is_legacy_b2"] else "UNVALIDATED")
        assert entry["governance_ceiling"] == ("ELIGIBLE_ALLOWED" if entry["is_legacy_b2"] else "SHADOW_ONLY")


def test_core_has_no_quant_research_imports():
    source = Path(__file__).resolve().parents[2] / "packages/quant_core/src/quant_core"
    for path in source.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "quant_research" for alias in node.names), path
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert not node.module or node.module.split(".")[0] != "quant_research", path
