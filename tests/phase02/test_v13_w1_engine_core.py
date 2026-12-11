"""Wave 1 engine-core acceptance using only synthetic causal publications."""

import ast
import json
import sqlite3
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

import pytest
from test_w2a_incremental_and_telemetry import _fixture_budget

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
from quant_core.rolling_cache import RollingCache
from quant_core.strategy_b2_adapter import LegacyB2Adapter, verify_b2_byte_parity
from quant_core.strategy_contracts import (
    FRAME_WIDTH_MS,
    KNOWN_SYMBOLS,
)
from quant_transport.budget import BudgetLedger
from quant_transport.routes import KLINES, SYMBOLS, SourceBlocked

STEP = FRAME_WIDTH_MS["5m"]
TICK = 1_735_689_600_000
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
    symbol = SYMBOLS[0]
    direct = Journal(tmp_path / "direct.sqlite", create=True, policy=DEFAULT_POLICY)
    shared = Journal(tmp_path / "shared.sqlite", create=True, policy=DEFAULT_POLICY)
    b2 = LegacyB2Adapter()
    for publication, counts in (
        (legacy, dict.fromkeys(EXPECTED_WARMUP, 32)),
        (prior_wave, {frame: 64 if frame in RESEARCH_WARMUP_FRAMES else 32 for frame in EXPECTED_WARMUP}),
        (extended, EXPECTED_WARMUP),
    ):
        scan = publication["scan"]
        full, market = adapter.read_views(symbol, scan=scan)
        assert market == adapter.read(symbol, scan=scan)
        assert all(market.bars[frame] == bars[-32:] for frame, bars in full.bars.items())
        assert {frame: len(bars) for frame, bars in full.bars.items()} == counts
        expected = Engine(adapter, direct).evaluate(symbol, scan=scan)
        actual = b2.evaluate_legacy(symbol, adapter=adapter,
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


def test_core_has_no_quant_research_imports():
    source = Path(__file__).resolve().parents[2] / "packages/quant_core/src/quant_core"
    for path in source.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "quant_research" for alias in node.names), path
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert not node.module or node.module.split(".")[0] != "quant_research", path
