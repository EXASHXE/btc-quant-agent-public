"""Offline acceptance for the certified Squeeze OI window and scorecard."""

import json
import sqlite3
from hashlib import sha256

import pytest

from quant_core.admission import CausalAdapter
from quant_core.certified_oi import (
    STEP,
    OiCertificationPolicy,
    canonical_json_bytes,
    canonical_sha256,
    grid,
)
from quant_core.cli import offline_scope
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.fixtures import FixtureClock, FixtureTransport, fixture_reply
from quant_core.market_context.contracts import SYMBOL_BASE_ASSET
from quant_core.oi_publication import read_published_oi
from quant_core.plan_manifest import NominalPlanManifestV1
from quant_transport.budget import BudgetLedger
from quant_transport.routes import HOST, INTERVALS, KLINES, OI_HISTORY, SYMBOLS, SourceBlocked

SYMBOL = "BTCUSDT"
TICK = 1_735_689_600_000
LOCAL = INTERVALS["4h"]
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


def _sealed(path, publication, source, symbol=SYMBOL):
    market = CausalAdapter(path).read(symbol, scan=publication["scan"])
    sha = market.source["source_publication_sha256"]
    return read_published_oi(CausalAdapter(path), scan=publication["scan"], publication_sha256=sha,
                             symbol=symbol, cycle_ms=publication["as_of_ms"], trust=source)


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
