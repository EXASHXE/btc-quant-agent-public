"""Normalized kline values and causal revision proof in the B2 Market contract."""

from dataclasses import replace
from decimal import Decimal
import json

from quant_core.admission import CausalAdapter, admit_bar
from quant_core.cli import evaluate, offline_scope
from quant_core.collector import ORIGIN_FIXTURE, Receipt, collect
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.model import Bar
from quant_core.normalize import candles
from quant_transport.budget import BudgetLedger
from quant_transport.routes import KLINES, SYMBOLS, Request

from support import fresh_dir


def test_admit_bar_maps_exact_decimal_base_volume_into_b2_volume():
    clock = FixtureClock()
    width = 300_000
    opened = clock.venue_ms // width * width - width
    request = Request(KLINES, {"symbol": "BTCUSDT", "interval": "5m", "startTime": opened,
                               "endTime": opened, "limit": 1})
    body = [[opened, "100", "104", "99", "102", "12.34012500000001", opened + width - 1,
             "1250.178215", 19, "4.5", "455.125", "0"]]
    ((candle, sha),) = candles(request, body)
    ref = Receipt(11, request, clock.sample(), clock.sample(), body, "a" * 64, None, 1)
    expected = Decimal("12.34012500000001")
    bar = admit_bar(candle, sha, ref, clock.venue_ms)
    assert type(bar) is Bar and type(bar.volume) is Decimal
    assert bar.volume == candle.base_volume == expected and bar.volume != candle.quote_volume
    assert bar.source["revision"] == 1 and bar.source["finality"] == "COMPLETE"
    assert bar.source["source_available_venue_ms"] == clock.venue_ms


class RevisedFixture(FixtureTransport):
    """Change exactly one archived closed candle without changing its price."""

    def __init__(self, clock, opened):
        super().__init__(clock)
        self.opened = opened

    def send(self, spend, deadline):
        reply = super().send(spend, deadline)
        query = spend.request
        if query.route != KLINES or query.params["symbol"] != "BTCUSDT" or query.params["interval"] != "1h":
            return reply
        body = json.loads(reply.body)
        row = next(item for item in body if item[0] == self.opened)
        row[5] = "18.97531250000001"
        return replace(reply, body=json.dumps(body, separators=(",", ":")).encode())


def test_port_evaluates_b2_market_and_keeps_candle_revisions_causal(tmp_path):
    state = fresh_dir(tmp_path, "state")
    path = state / "market_evidence.sqlite"
    clock = FixtureClock()
    ledger = BudgetLedger(path, clock=clock, boot="test")
    first = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)
    adapter = CausalAdapter(path)
    old_market = adapter.read("BTCUSDT", scan=first["scan"])
    old_bar = old_market.bars["1h"][-1]
    before = evaluate(state, first["scan"])
    assert [card["symbol"] for card in before] == list(SYMBOLS)
    assert all(card["strategy_evaluated"] for card in before)
    clock.advance(300_000)
    second = collect(ledger, offline_scope("S3_PLAN_A", clock), RevisedFixture(clock, old_bar.open_ms),
                     origin=ORIGIN_FIXTURE)
    new_bar = next(bar for bar in adapter.read("BTCUSDT", scan=second["scan"]).bars["1h"]
                   if bar.open_ms == old_bar.open_ms)
    assert new_bar.volume == Decimal("18.97531250000001")
    assert old_bar.source["revision"] == 1 and new_bar.source["revision"] == 2
    assert new_bar.source["previous_revision_sha256"] == old_bar.source["source_row_sha256"]
    assert new_bar.source["previous_receipt_id"] == old_bar.source["receipt_id"]
    assert adapter.read("BTCUSDT", as_of_ms=first["as_of_ms"]) == old_market
