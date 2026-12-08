import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

from quant_agent_bridge.market_summary_view import project_closed_price_history
from quant_agent_bridge.public_history import make_projection, read_projected_bars
from quant_core.model import Bar, digest

FRAME = 14_400_000
CUT = FRAME * 1000


def fixture():
    bars = tuple(Bar(CUT - FRAME * (32-i), CUT - FRAME * (31-i),
                     Decimal(100), Decimal(110), Decimal(90), Decimal(101),
                     Decimal(10), {"finality":"COMPLETE", "source_available_venue_ms": CUT})
                 for i in range(32))
    r = {"bar_cutoff_venue_ms": CUT, "source_published_venue_ms": CUT,
         "source_publication_sha256": "a"*64, "source_scan_id": 1}
    card = {"card_id":"c"*64,"symbol":"BTCUSDT","evaluation_receipt":r}
    market = SimpleNamespace(source={"source_publication_sha256":"a"*64},
                             cutoff_ms=CUT,evaluated_ms=CUT,bars={"4h":bars})
    return card, market, bars


def test_public_projection_bound_to_card_and_actual_ohlc(tmp_path):
    card, market, bars = fixture()
    path = tmp_path / "history.json"
    value = make_projection(card, market)
    path.write_text(json.dumps({"BTCUSDT":value}))
    assert read_projected_bars(path, card) == bars
    assert len(project_closed_price_history(bars, cutoff_ms=CUT, published_ms=CUT, max_bars=32).points) == 32
    assert not read_projected_bars(path, {**card, "card_id":"d"*64})
    value["data"]["rows"][0]["close"] = "100"
    path.write_text(json.dumps({"BTCUSDT":value}))
    assert not read_projected_bars(path, card)
    value["data"]["rows"][-1]["finality"] = "FORMING"
    value["sha256"] = digest(value["data"])
    path.write_text(json.dumps({"BTCUSDT":value}))
    assert not read_projected_bars(path, card)
    assert make_projection(card, SimpleNamespace(**{**vars(market), "cutoff_ms":CUT+1})) is None
    assert project_closed_price_history((*bars[:-1], replace(bars[-1], close=Decimal(999))),
                                        cutoff_ms=CUT, published_ms=CUT, max_bars=32) is None
