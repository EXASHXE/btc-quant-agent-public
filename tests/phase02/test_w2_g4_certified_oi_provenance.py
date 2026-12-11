"""Offline acceptance for the certified Squeeze OI window and scorecard."""

import json
import sqlite3
from dataclasses import astuple, replace
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest
from test_s9_strategy_runtime import _private_dir, _write_bound_artifacts
from test_w2c_multi_strategy_shadow import LOCAL, SYMBOL, TICK, _inputs, _strategy

from quant_core.admission import CausalAdapter
from quant_core.certified_oi import (
    PRICE_VOLUME,
    PROVENANCE,
    STEP,
    UNIT,
    VISIBILITY,
    WINDOW,
    CertifiedOiSeriesV1,
    OiCertificationPolicy,
    canonical_json_bytes,
    canonical_sha256,
    grid,
    wire_rows,
)
from quant_core.cli import offline_scope, read_s9_product_activation
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.fixtures import FixtureClock, FixtureTransport, fixture_reply
from quant_core.market_context.contracts import SYMBOL_BASE_ASSET
from quant_core.model import STRATEGY
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.oi_publication import read_published_oi
from quant_core.plan_manifest import NominalPlanManifestV1
from quant_core.prospective_scorecard import (
    SIGNAL_FIELDS,
    SIGNALS,
    ProspectiveScorecard,
    ProspectiveSignal,
)
from quant_core.regime_router import (
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TREND_PULLBACK_SHADOW_V1,
)
from quant_core.shadow_strategies import SHADOW_SIGNAL_REASON, build_squeeze_oi
from quant_core.strategy_contracts import StrategyContractError
from quant_core.strategy_journal_v2 import CycleReceiptReaderV2, StrategyJournalV2Reader
from quant_core.strategy_runtime import (
    CausalAdapterInputProvider,
    FixtureInputProvider,
    StrategyRuntime,
    build_shared_generation,
)
from quant_core.strategy_selection import SelectionManager, build_selection_document
from quant_transport.budget import BudgetLedger
from quant_transport.routes import HOST, KLINES, OI_HISTORY, SYMBOLS, SourceBlocked

FIVE = tuple(SYMBOL_BASE_ASSET)
ORIGIN = ORIGIN_FIXTURE
LANE = "SYNTHETIC_QA_ONLY"


def _policy(symbols=FIVE, *, kind="BASE", mapping="EXCLUSIVE_CLOSE_V1", update=None):
    source = "Synthetic quantity semantics for G4 offline acceptance."
    controller = "SYNTHETIC-G4-TEST-MANIFEST"
    unit = {
        "quote_asset": "USDT", "product_type": "PERPETUAL", "host": HOST, "route": OI_HISTORY,
        "wire_field": "sumOpenInterest", "effective_from_ms": TICK - 20 * STEP,
        "effective_to_ms": TICK + 20 * STEP, "unit_available_ms": TICK - 20 * STEP,
        "source": source, "source_version": "fixture-1", "source_sha256": sha256(source.encode()).hexdigest(),
        "controller_manifest_ref": controller, "unit": kind,
        "base_per_contract": "0.5" if kind == "CONTRACT" else None,
    }
    document = {
        "schema": "OiCertificationPolicyV1", "origin": ORIGIN, "evidence_lane": LANE,
        "timestamp_mapping_id": mapping, "effective_from_ms": TICK - 30 * STEP,
        "controller_manifest_ref": controller, "mapping_source": source,
        "mapping_source_sha256": sha256(source.encode()).hexdigest(),
        "units": {symbol: {**unit, "instrument_id": symbol, "base_asset": SYMBOL_BASE_ASSET[symbol]}
                  for symbol in symbols},
    }
    if update:
        update(document)
    return OiCertificationPolicy(canonical_json_bytes(document), canonical_sha256(document))


class _Transport(FixtureTransport):
    def __init__(self, clock, symbols, *, kind="BASE", mapping="EXCLUSIVE_CLOSE_V1", mutate=None):
        super().__init__(clock, symbols)
        self.kind, self.mapping, self.mutate = kind, mapping, mutate
        self.calls = []

    def send(self, spend, deadline):
        self.calls.append(spend)
        reply = super().send(spend, deadline)
        request = spend.request
        body = json.loads(reply.body)
        if request.route == OI_HISTORY:
            cutoff = request.params["endTime"]
            final_stamp = cutoff // STEP * STEP
            shift = STEP if self.mapping == "PERIOD_OPEN_V1" else 0
            body = [{
                "symbol": request.params["symbol"], "timestamp": stamp, "sumOpenInterest": str(
                    (100 + (stamp + shift - grid(TICK).start) // STEP) * (2 if self.kind == "CONTRACT" else 1)
                ), "sumOpenInterestValue": "1000.00",
            } for stamp in range(final_stamp - 4 * STEP, final_stamp + STEP, STEP)]
        if request.route == KLINES:
            if request.params["interval"] == "5m":
                for bar in body:
                    bar[1:5] = ["100", "102", "99", "100.5"]
            elif request.params["interval"] == "4h" and body[-1][6] + 1 == TICK:
                body[-1][1:5] = ["100", "101.2", "99.8", "101"]
        if self.mutate is not None:
            updated = self.mutate(request, body)
            if updated is not None:
                return updated
        return fixture_reply(body, headers=reply.headers)


def _gather(path, *, symbols=SYMBOLS, kind="BASE", mapping="EXCLUSIVE_CLOSE_V1", policy=None,
            offsets=tuple(range(-12, 1)), mutate=None, reopen=True):
    trust = policy if policy is not None else _policy(symbols, kind=kind, mapping=mapping)
    clock = FixtureClock(TICK + offsets[0] * STEP + 120_000)
    ledger = BudgetLedger(path, clock=clock, boot="g4-fixture")
    publications = []
    for offset in offsets:
        clock.advance(TICK + offset * STEP + 120_000 - clock.venue_ms)
        transport = _Transport(clock, symbols, kind=kind, mapping=mapping,
                               mutate=None if mutate is None else lambda req, body, index=offset: mutate(index, req, body))
        scope = offline_scope("S3_PLAN_A", clock, symbols)
        publication = collect(ledger, scope, transport, origin=ORIGIN, oi_policy=trust)
        nominal = NominalPlanManifestV1.for_scope(scope)
        assert len(transport.calls) == len(nominal.requests) == publication["attempts"] == (39 if len(symbols) == 3 else 63)
        assert sum(call.weight for call in transport.calls) == nominal.total_weight == publication["total_weight"]
        oi = [call for call in transport.calls if call.request.route == OI_HISTORY]
        assert len(oi) == len(symbols) and all(call.weight == 0 for call in oi)
        assert all(call.request.params["limit"] == 5 and call.request.params["period"] == "5m" for call in oi)
        publications.append(publication)
        if reopen:
            ledger = BudgetLedger(path, clock=clock, boot="g4-fixture")
    return trust, publications, clock


def _inputs_for(path, publication, trust, symbol=SYMBOL):
    cycle = publication["as_of_ms"]
    generation = CausalAdapterInputProvider(evidence_db=path, lineage_origin=ORIGIN, oi_policy=trust).acquire(
        cycle_ms=cycle, symbols=(symbol,),
    )
    snapshot = generation.symbols[symbol]
    # The immutable collector still acquires 32 bars per frame. Supply the
    # router's longer synthetic warmup while retaining all matched raw 5m bars.
    initialized = _inputs(squeeze=True)
    bars = {**snapshot.bars, **{
        frame: tuple(replace(bar, symbol=symbol) for bar in initialized.bars[frame])
        for frame in ("4h", "1d")
    }}
    inputs = replace(initialized, symbol=symbol, generation_id=generation.generation_id, cycle_ms=cycle,
                     bar_cutoff_ms=generation.bar_cutoff_ms, evidence_lane=generation.evidence_lane,
                     source_origin=generation.source_origin, source_publication_sha256=generation.source_publication_sha256,
                     bars=bars, certified_oi=snapshot.certified_oi)
    return generation, inputs


def _sealed(path, publication, source, symbol=SYMBOL):
    market = CausalAdapter(path).read(symbol, scan=publication["scan"])
    sha = market.source["source_publication_sha256"]
    return read_published_oi(CausalAdapter(path), scan=publication["scan"], publication_sha256=sha,
                             symbol=symbol, cycle_ms=publication["as_of_ms"], trust=source)


def _assert_blocked(inputs, code):
    output = build_squeeze_oi().evaluate_cycle(inputs)
    assert output.market_status == "NO_SETUP"
    assert output.reasons == (code,)
    assert output.events == ()


@pytest.mark.parametrize(("kind", "symbols", "mapping"), [
    ("BASE", SYMBOLS, "EXCLUSIVE_CLOSE_V1"), ("CONTRACT", SYMBOLS, "EXCLUSIVE_CLOSE_V1"),
    ("BASE", FIVE, "EXCLUSIVE_CLOSE_V1"), ("CONTRACT", FIVE, "PERIOD_OPEN_V1"),
])
def test_rolling_exact_window_and_nominal_budget(tmp_path, kind, symbols, mapping):
    path = tmp_path / "evidence.sqlite"
    trust, publications, _ = _gather(path, symbols=symbols, kind=kind, mapping=mapping)
    for symbol in symbols:
        final = publications[-1]
        sealed = _sealed(path, final, trust, symbol)
        generation, inputs = _inputs_for(path, final, trust, symbol)
        sha, rows = sealed.verify(
            trust, symbol=symbol, origin=ORIGIN, lane=LANE, trigger_ms=TICK, cutoff_ms=inputs.bar_cutoff_ms,
            cycle_ms=inputs.cycle_ms, publication_sha256=inputs.source_publication_sha256,
        )
        assert tuple(row.event_ms for row in rows) == tuple(grid(TICK))
        assert tuple(row.quantity for row in rows) == tuple(map(Decimal, range(100, 113)))
        assert all(row.unit == "BASE" and row.base_asset == SYMBOL_BASE_ASSET[symbol]
                   and row.base_per_contract is None for row in rows)
        output = build_squeeze_oi().evaluate_cycle(inputs)
        assert output.market_status == "WATCH"
        assert output.diagnostics["oi_provenance"]["series_sha256"] == sha
        assert len(output.diagnostics["oi_provenance"]["price_bars"]) == 12
        assert output.diagnostics["shadow_signal"]["oi_delta_base"] == 12
        assert output.plan is output.episode is None
        original = generation.symbols[symbol].legacy_market
        without_policy = CausalAdapterInputProvider(evidence_db=path).acquire(
            cycle_ms=inputs.cycle_ms, symbols=(symbol,),
        )
        assert without_policy.symbols[symbol].legacy_market == original
        assert without_policy.symbols[symbol].context == generation.symbols[symbol].context
        assert without_policy.symbols[symbol].oi == generation.symbols[symbol].oi
        for strategy in (SWEEP_RECLAIM_SHADOW_V1, TREND_PULLBACK_SHADOW_V1):
            assert _strategy(strategy).evaluate_cycle(inputs) == _strategy(strategy).evaluate_cycle(
                replace(inputs, certified_oi=None),
            )
        stored = json.loads(sealed.series.encoded)
        assert stored["rows"][0]["receipt"]["source_scan_id"] == publications[0]["scan"]
        assert stored["rows"][-1]["receipt"]["source_scan_id"] == final["scan"]
        restaged = _sealed(path, final, trust, symbol)
        assert restaged == sealed


def test_timing_and_strict_seal(tmp_path):
    path = tmp_path / "evidence.sqlite"
    trust, publications, _ = _gather(path)
    published = _sealed(path, publications[-1], trust)
    _, inputs = _inputs_for(path, publications[-1], trust)
    encoded = published.series.encoded
    envelope = json.loads(encoded)
    row = envelope["rows"][-1]
    kwargs = {"symbol": SYMBOL, "origin": ORIGIN, "lane": LANE, "trigger_ms": TICK,
                  "cutoff_ms": inputs.bar_cutoff_ms, "cycle_ms": inputs.cycle_ms, "exposure_ms": inputs.cycle_ms}

    def reseal():
        return CertifiedOiSeriesV1.seal({key: value for key, value in envelope.items() if key != "series_sha256"})

    assert published.series.verify(trust, **kwargs)[0] == envelope["series_sha256"]
    for offset in (-1, 0, 1):
        row["receipt"]["send_venue_lower_ms"] = TICK + offset
        row["receipt"]["receipt_ms"] = inputs.cycle_ms
        row["receipt"]["raw_evidence_visible_venue_upper_ms"] = inputs.cycle_ms
        row["available_ms"] = inputs.cycle_ms
        series = reseal()
        if offset == -1:
            with pytest.raises(StrategyContractError, match=PROVENANCE):
                series.verify(trust, **kwargs)
        else:
            assert series.verify(trust, **kwargs)[1][-1].available_ms == inputs.cycle_ms
    for delta in (-1, 0, 1):
        receipt_time = inputs.cycle_ms + delta
        row["receipt"]["receipt_ms"] = row["receipt"]["raw_evidence_visible_venue_upper_ms"] = receipt_time
        row["available_ms"] = receipt_time
        expect = delta > 0
        if expect:
            with pytest.raises(StrategyContractError, match=VISIBILITY):
                reseal().verify(trust, **kwargs)
        else:
            reseal().verify(trust, **kwargs)
        boundary = inputs.cycle_ms + 1
        exposure_kwargs = {**kwargs, "cycle_ms": boundary, "exposure_ms": boundary + delta}
        if expect:
            with pytest.raises(StrategyContractError, match=VISIBILITY):
                published.series.verify(trust, **exposure_kwargs)
        else:
            published.series.verify(trust, **exposure_kwargs)
    assert build_squeeze_oi().evaluate_cycle(replace(inputs, cycle_ms=TICK + STEP - 1)).market_status == "WATCH"
    assert build_squeeze_oi().evaluate_cycle(replace(inputs, cycle_ms=TICK + STEP)).market_status != "WATCH"
    for raw in (encoded.replace(b'"lag_ms":300000', b'"lag_ms":3e5'),
                encoded.replace(b'"lag_ms":300000', b'"lag_ms":300000,"lag_ms":300000'),
                encoded.replace(b'"lag_ms":300000', b'"lag_ms":300000,"future_field":true'),
                encoded.replace(b'"quantity_base":"100"', b'"quantity_base":"999"')):
        with pytest.raises(StrategyContractError, match=PROVENANCE):
            CertifiedOiSeriesV1(raw).verify(trust, **kwargs)
    for target, key, value, reason in (
        ("row", "raw_row_sha256", "0" * 64, PROVENANCE),
        ("receipt", "clock_receipt_ids", [1], PROVENANCE),
        ("receipt", "received", {"wall_ms": 1, "mono_ms": 1}, VISIBILITY),
    ):
        envelope = json.loads(encoded)
        last = envelope["rows"][-1]
        (last if target == "row" else last["receipt"])[key] = value
        with pytest.raises(StrategyContractError, match=reason):
            reseal().verify(trust, **kwargs)


def test_current_only_and_five_row_cold_start(tmp_path):
    path = tmp_path / "evidence.sqlite"
    trust, publications, _ = _gather(path, offsets=(0,))
    _, inputs = _inputs_for(path, publications[-1], trust)
    assert inputs.oi
    _assert_blocked(replace(inputs, certified_oi=None), PROVENANCE)
    _assert_blocked(inputs, WINDOW)


@pytest.mark.parametrize(("fault", "reason"), [
    ("missing_unit", UNIT), ("wrong_base", UNIT), ("late_unit", VISIBILITY), ("expired_unit", UNIT),
    ("unknown_unit", UNIT), ("forged_source", UNIT),
])
def test_effective_unit_metadata(tmp_path, fault, reason):
    def change(doc):
        unit = doc["units"][SYMBOL]
        match fault:
            case "missing_unit":
                doc["units"].pop(SYMBOL)
            case "wrong_base":
                unit["base_asset"] = "ETH"
            case "late_unit":
                unit["unit_available_ms"] = TICK + STEP
            case "expired_unit":
                unit["effective_to_ms"] = TICK - STEP
            case "unknown_unit":
                unit["unit"] = "UNKNOWN"
            case "forged_source":
                unit["source_sha256"] = "a" * 64
    path = tmp_path / "evidence.sqlite"
    trust, publications, _ = _gather(path, policy=_policy(update=change))
    _, inputs = _inputs_for(path, publications[-1], trust)
    _assert_blocked(inputs, reason)


def test_route_wire_and_price_fail_closed(tmp_path):
    path = tmp_path / "evidence.sqlite"
    trust, publications, _ = _gather(path)
    _, inputs = _inputs_for(path, publications[-1], trust)
    series = _sealed(path, publications[-1], trust).series
    envelope = json.loads(series.encoded)
    request = envelope["rows"][-1]["receipt"]["request"]
    wire = [{"symbol": SYMBOL, "timestamp": TICK - 2 * STEP, "sumOpenInterest": "1"},
            {"symbol": SYMBOL, "timestamp": TICK - STEP, "sumOpenInterest": "2"}]
    for bad in (wire[::-1], wire * 2, [{**wire[0], "timestamp": TICK - 1}],
                [{**wire[0], "timestamp": TICK + STEP}], [{**wire[0], "sumOpenInterest": "0"}],
                [{**wire[0], "sumOpenInterest": "NaN"}], [{**wire[0], "sumOpenInterest": 0.1}]):
        with pytest.raises(StrategyContractError, match=WINDOW):
            tuple(wire_rows(json.dumps(bad).encode(), request, "EXCLUSIVE_CLOSE_V1"))
    with pytest.raises(StrategyContractError, match=PROVENANCE):
        tuple(wire_rows(canonical_json_bytes([{**wire[0], "symbol": "ETHUSDT"}]), request, "EXCLUSIVE_CLOSE_V1"))
    with pytest.raises(StrategyContractError, match=PROVENANCE):
        _policy(mapping="AMBIGUOUS")
    for field, value in (("origin", "WRONG"), ("symbol", "ETHUSDT"), ("period_ms", 900_000),
                         ("window_start_ms", envelope["window_start_ms"] - STEP)):
        body = {key: item for key, item in envelope.items() if key != "series_sha256"}
        with pytest.raises(StrategyContractError, match=f"{PROVENANCE}|{WINDOW}"):
            CertifiedOiSeriesV1.seal({**body, field: value}).verify(
                trust, symbol=SYMBOL, origin=ORIGIN, lane=LANE, trigger_ms=TICK,
                cutoff_ms=inputs.bar_cutoff_ms, cycle_ms=inputs.cycle_ms, exposure_ms=inputs.cycle_ms,
            )
    _assert_blocked(replace(inputs, source_publication_sha256="0" * 64), PROVENANCE)
    candles = inputs.bars["5m"]
    required = next(bar for bar in candles if bar.open_ms == grid(TICK).start)
    for bars in (
        tuple(bar for bar in candles if bar is not required),
        tuple(replace(bar, source={**bar.source, "source_available_venue_ms": inputs.cycle_ms + 1})
              if bar is required else bar for bar in candles),
        tuple(replace(bar, source={**bar.source, "finality": "FORMING"}) if bar is required else bar for bar in candles),
        tuple(replace(bar, volume=Decimal("0.5")) if bar is required else bar for bar in candles),
    ):
        _assert_blocked(replace(inputs, bars={**inputs.bars, "5m": bars}), PRICE_VOLUME)


def test_missing_scans_late_fill_and_revision_quarantine(tmp_path):
    schedule = (-12, *range(-6, 1))
    gap_path = _private_dir(tmp_path / "gap") / "evidence.sqlite"
    trust, publications, _ = _gather(gap_path, offsets=schedule)
    _, inputs = _inputs_for(gap_path, publications[-1], trust)
    _assert_blocked(inputs, WINDOW)

    filled_path = _private_dir(tmp_path / "filled") / "evidence.sqlite"
    trust, publications, _ = _gather(filled_path, offsets=(-12, -8, *range(-6, 2)), mutate=_revision_after_tick)
    _, inputs = _inputs_for(filled_path, publications[-2], trust)
    assert build_squeeze_oi().evaluate_cycle(inputs).market_status == "WATCH"
    original = _sealed(filled_path, publications[-2], trust)
    assert original.series is not None
    assert _sealed(filled_path, publications[-2], trust) == original
    assert _sealed(filled_path, publications[-1], trust).series is None

    conflict = _private_dir(tmp_path / "conflict") / "evidence.sqlite"
    trust, publications, _ = _gather(conflict, mutate=lambda offset, req, body: _revision_after_tick(
        offset + 3, req, body,
    ))
    _, inputs = _inputs_for(conflict, publications[-1], trust)
    _assert_blocked(inputs, WINDOW)


def _revision_after_tick(offset, request, body):
    if offset == 1 and request.route == OI_HISTORY and request.params["symbol"] == SYMBOL:
        body[0]["sumOpenInterest"] = "500"


def test_interrupted_publication_never_enters_rollup(tmp_path, monkeypatch):
    path = tmp_path / "evidence.sqlite"
    trust, prior, clock = _gather(path, offsets=tuple(range(-12, 0)))
    ledger = BudgetLedger(path, clock=clock, boot="g4-fixture")
    clock.advance(TICK + 100_000 - clock.venue_ms)
    stage = ledger.stage_publication

    def interrupt(scan, payload):
        stage(scan, payload)
        raise KeyboardInterrupt("simulated loss after staging")

    monkeypatch.setattr(ledger, "stage_publication", interrupt)
    with pytest.raises(KeyboardInterrupt):
        collect(ledger, offline_scope("S3_PLAN_A", clock), _Transport(clock, SYMBOLS), origin=ORIGIN, oi_policy=trust)
    with sqlite3.connect(path) as db:
        interrupted = db.execute("SELECT id FROM runs WHERE state='PUBLISH_PENDING'").fetchone()[0]
    with pytest.raises(ValueError):
        CausalAdapter(path).read(SYMBOL, scan=interrupted)
    clock.advance(65_000)
    reopened = BudgetLedger(path, clock=clock, boot="g4-fixture")
    final = collect(reopened, offline_scope("S3_PLAN_A", clock), _Transport(clock, SYMBOLS), origin=ORIGIN, oi_policy=trust)
    sealed = _sealed(path, final, trust).series
    assert sealed is not None
    assert all(row["receipt"]["source_scan_id"] != interrupted for row in json.loads(sealed.encoded)["rows"])
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT state FROM runs WHERE id=?", (interrupted,)).fetchone() == ("ABANDONED",)
    assert prior[-1]["scan"] < interrupted < final["scan"]


@pytest.mark.parametrize(("problem", "error"), [
    (429, "VENUE_COOLDOWN"), (418, "STICKY_VENUE_STOP"), ("DEADLINE", "REQUEST_TIMING_MODEL"),
])
def test_oi_transport_stops_and_does_not_retry(tmp_path, problem, error):
    clock = FixtureClock(TICK + 120_000)
    ledger = BudgetLedger(tmp_path / "evidence.sqlite", clock=clock, boot="g4-stops")
    scope = offline_scope("S3_PLAN_A", clock)

    def block(request, body):
        if request.route != OI_HISTORY:
            return None
        if problem == "DEADLINE":
            clock.advance(8_001)
            return fixture_reply(body)
        return fixture_reply({}, status=problem, headers={"retry-after": "60"})

    transport = _Transport(clock, SYMBOLS, mutate=block)
    with pytest.raises(SourceBlocked, match=error):
        collect(ledger, scope, transport, origin=ORIGIN, oi_policy=_policy(SYMBOLS))
    assert transport.calls[-1].request.route == OI_HISTORY
    assert sum(call.request.route == OI_HISTORY for call in transport.calls) == 1
    assert transport.calls[-1].weight == 0
    with sqlite3.connect(ledger.path) as db:
        assert db.execute("SELECT family FROM debits WHERE id=?", (transport.calls[-1].seq,)).fetchone()[0]
        assert db.execute("SELECT COUNT(*) FROM publications").fetchone() == (0,)
        assert db.execute("SELECT state FROM runs").fetchone() == ("FAILED",)


def _run_squeeze(root, source, inputs, *, enable_shadow):
    root = _private_dir(root)
    snapshot = replace(source.symbols[SYMBOL], bars=inputs.bars, certified_oi=inputs.certified_oi if enable_shadow else None)
    generation = build_shared_generation(
        cycle_ms=inputs.cycle_ms, bar_cutoff_ms=inputs.bar_cutoff_ms, evidence_lane=inputs.evidence_lane,
        source_origin=ORIGIN, source_publication_sha256=inputs.source_publication_sha256,
        symbol_snapshots={SYMBOL: snapshot}, source_kind=source.source_kind,
    )
    manager = SelectionManager()
    now = datetime.fromtimestamp(inputs.cycle_ms / 1000, UTC)
    if enable_shadow:
        config = _private_dir(root / "config")
        selection = build_selection_document(
            selection_id="g4-synthetic", generation=1, eligible_entry_key=(STRATEGY, "1"), eligible_symbols=(SYMBOL,),
            shadow_entries=(((SQUEEZE_OI_SHADOW_V1, "1"), (SYMBOL,)),),
        )
        sel, approval, cfg, release, feishu = _write_bound_artifacts(config, selection, now_utc=now)
        manager = SelectionManager(selection_path=sel, approval_path=approval, config_path=cfg,
                                   release_manifest_path=release, feishu_config_path=feishu,
                                   require_owner_only_mode=True)
    runtime = StrategyRuntime(
        selection_manager=manager, input_provider=FixtureInputProvider(lambda cycle, symbols: generation),
        shadow_root=_private_dir(root / "shadow"), legacy_state_dir=_private_dir(root / "legacy"),
    )
    result = runtime.run_cycle(inputs.cycle_ms, now_utc=now, symbols=(SYMBOL,))
    assert result.cycle_status == "CYCLE_COMPLETED"
    return result


def test_completed_cycle_scorecard_reopens_original_evidence_and_rejects_bypass(tmp_path, monkeypatch):
    path = tmp_path / "evidence.sqlite"
    trust, publications, _ = _gather(path)
    generation, inputs = _inputs_for(path, publications[-1], trust)
    assert read_s9_product_activation(tmp_path / "default") is None
    result = _run_squeeze(tmp_path / "valid", generation, inputs, enable_shadow=True)
    b2 = _run_squeeze(tmp_path / "b2", generation, inputs, enable_shadow=False)
    assert result.production_card_ids == b2.production_card_ids
    for current, baseline in zip(result.eligible_outcomes, b2.eligible_outcomes, strict=True):
        assert (current.status, current.episode_id, current.episode_state, current.reason) == (
            baseline.status, baseline.episode_id, baseline.episode_state, baseline.reason,
        )
        assert current.card["evaluation_receipt"] == baseline.card["evaluation_receipt"]
    outcome, = result.shadow_outcomes
    assert outcome.status == "WATCH" and outcome.card_id not in result.production_card_ids
    receipt_path = Path(result.cycle_receipt_path)
    receipt = CycleReceiptReaderV2(receipt_path).latest_for_cycle(result.cycle_id)
    card = StrategyJournalV2Reader(Path(outcome.journal_path)).card(outcome.card_id)
    assert card["generation_id"] == result.generation_id
    assert card["evidence_sha256"] == receipt["boundary_identity"]["source_publication_sha256"]
    assert card["plan"] is card["episode_id"] is None
    score = ProspectiveScorecard(tmp_path / "score.sqlite")
    capture = {"cycle_id": result.cycle_id, "oi_policy": trust, "oi_evidence": path}
    with pytest.raises(ValueError, match=PROVENANCE):
        score.capture_shadow_cycle(receipt_path, cycle_id=result.cycle_id)
    assert score.capture_shadow_cycle(receipt_path, **capture) == 1
    assert score.capture_shadow_cycle(receipt_path, **capture) == 0

    tick = utc_timestamp(TICK)
    baseline = ProspectiveSignal("b" * 64, SYMBOL, tick, result.production_card_ids[0],
                                 inputs.source_publication_sha256, STRATEGY, "WATCH", "LONG",
                                 "100", "99", None, None, utc_timestamp(TICK + LOCAL),
                                 utc_timestamp(inputs.cycle_ms), "DETERMINISTIC_WATCH")
    score.capture((baseline,))
    compare = {"symbol": SYMBOL, "tick_ms": TICK, "source_publication_sha256": inputs.source_publication_sha256,
                   "oi_policy": trust, "oi_evidence": path, "oi_receipt_path": receipt_path}

    def pair(scorecard, **updates):
        report = scorecard.read_matched_comparison(scorecard.path, **{**compare, **updates})
        return next(item for item in report["comparisons"] if item["shadow_strategy_id"] == SQUEEZE_OI_SHADOW_V1)

    assert pair(score)["match_status"] == "MATCHED"
    assert pair(score, oi_policy=None)["match_status"] == "SHADOW_PROVENANCE_UNVERIFIED"
    assert pair(score, tick_ms=TICK + STEP)["shadow"] is None
    forged_sample = replace(baseline, sample_id="f" * 64, strategy_id=SQUEEZE_OI_SHADOW_V1,
                            eligibility_reason=SHADOW_SIGNAL_REASON)
    forged = ProspectiveScorecard(tmp_path / "forged.sqlite")
    forged.capture((baseline,))
    with pytest.raises(ValueError, match=PROVENANCE):
        forged.capture((forged_sample,))
    with sqlite3.connect(forged.path) as db:
        db.execute(f"INSERT INTO {SIGNALS} ({','.join(SIGNAL_FIELDS)}) VALUES ({','.join('?' * len(SIGNAL_FIELDS))})",
                   astuple(forged_sample))
    assert pair(forged)["match_status"] == "SHADOW_PROVENANCE_UNVERIFIED"
    with sqlite3.connect(forged.path) as db:
        duplicate = replace(forged_sample, sample_id="e" * 64)
        db.execute(f"INSERT INTO {SIGNALS} ({','.join(SIGNAL_FIELDS)}) VALUES ({','.join('?' * len(SIGNAL_FIELDS))})",
                   astuple(duplicate))
    assert pair(forged)["match_status"] == "AMBIGUOUS_SAMPLE_IDENTITY"

    cls = type(build_squeeze_oi())
    evaluate = cls.evaluate_cycle

    def missing_seal(self, current):
        output = evaluate(self, current)
        if self.spec.strategy_id == SQUEEZE_OI_SHADOW_V1 and output.market_status == "WATCH":
            return replace(output, diagnostics={name: value for name, value in output.diagnostics.items()
                                                if name != "oi_provenance"})
        return output

    monkeypatch.setattr(cls, "evaluate_cycle", missing_seal)
    missing = _run_squeeze(tmp_path / "missing-seal", generation, inputs, enable_shadow=True)
    assert missing.shadow_outcomes[0].status == "WATCH"
    with pytest.raises(ValueError, match=PROVENANCE):
        score.capture_shadow_cycle(Path(missing.cycle_receipt_path), **{**capture, "cycle_id": missing.cycle_id})

    with sqlite3.connect(path) as db:
        scan = publications[-1]["scan"]
        durable = db.execute("SELECT durable_stamp FROM publications WHERE scan=?", (scan,)).fetchone()[0]
        db.execute("UPDATE publications SET durable_stamp=NULL WHERE scan=?", (scan,))
    assert pair(score)["match_status"] == "SHADOW_PROVENANCE_UNVERIFIED"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE publications SET durable_stamp=? WHERE scan=?", (durable, scan))
    assert pair(score)["match_status"] == "MATCHED"

    with sqlite3.connect(path) as db:
        selected = json.loads(publications[-1]["certified_oi"]["symbols"][SYMBOL]["series"])["rows"][0]
        seq = selected["receipt"]["receipt_id"]
        original = db.execute("SELECT raw FROM debits WHERE id=?", (seq,)).fetchone()[0]
        db.execute("UPDATE debits SET raw=? WHERE id=?", (original + b" ", seq))
    assert pair(score)["match_status"] == "SHADOW_PROVENANCE_UNVERIFIED"
    with pytest.raises(ValueError, match=PROVENANCE):
        score.capture_shadow_cycle(receipt_path, **capture)
