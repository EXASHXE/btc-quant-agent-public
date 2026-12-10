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


def test_mobile_history_fold_preserves_all_prices_and_readable_time_anchors():
    from test_v15_client05_premium import _assert_native
    from test_v15_client05_sol import _overview_cards, _payloads

    from quant_agent_bridge.market_summary_view import ClosedPriceHistory
    from quant_agent_bridge.v6_cards import render_inspection
    from quant_agent_bridge.v6_opportunity_view import build_unified_opportunity_view
    from quant_agent_bridge.v6_ui import _time

    for synthetic in (False, True):
        source = _overview_cards(synthetic=synthetic)["BTCUSDT"]
        view = build_unified_opportunity_view(source)
        cutoff = source["evaluation_receipt"]["bar_cutoff_venue_ms"]
        end = cutoff - cutoff % FRAME
        points = tuple((end - FRAME * (31 - i), Decimal(100 + i)) for i in range(32))
        history = ClosedPriceHistory(cutoff, view.source_as_of_ms, points)
        card = render_inspection(view, source, history=history)
        _assert_native(card)
        body = card["body"]["elements"]
        assert not any(el["tag"] == "chart" for el in body)
        panel = next(el for el in body if el.get("element_id") == "price_history")
        assert panel["expanded"] is False
        spec = next(el["chart_spec"] for el in _payloads(panel) if el.get("tag") == "chart")
        assert spec["data"]["values"] == [
            {"time": _time(t), "close": float(p)} for t, p in points
        ]
        assert spec["axes"][1]["label"]["visible"] is False
        assert spec["label"]["visible"] is False
        assert spec["point"]["visible"] is False
        assert "UTC+8" in str(panel)
        row = next(el for el in panel["elements"] if el["tag"] == "column_set")
        for col, (t, _) in zip(row["columns"], (points[0], points[15], points[-1]), strict=True):
            date, clock = _time(t).split()
            content = col["elements"][0]["content"]
            assert date in content and clock in content and "\n" in content
        stale = render_inspection(view, source, history=replace(history, cutoff_ms=cutoff - FRAME))
        assert not any(el.get("element_id") == "price_history" for el in stale["body"]["elements"])


def test_multiframe_projection_rejects_swapped_frame_and_unclosed_bar(tmp_path):
    card, market, bars = fixture()
    all_bars = {"4h": bars}
    for frame, width in (("1h", 3600000), ("15m", 900000)):
        all_bars[frame] = tuple(replace(b, open_ms=CUT - width * (32 - i),
                                      end_ms=CUT - width * (31 - i)) for i, b in enumerate(bars))
    market.bars = all_bars
    value = make_projection(card, market)
    value["frames"] = {frame: make_projection(card, market, frame=frame) for frame in ("1h", "15m")}
    path = tmp_path / "history.json"
    path.write_text(json.dumps({"BTCUSDT": value}))
    for frame, bs in all_bars.items():
        assert read_projected_bars(path, card, frame=frame) == bs
    assert project_closed_price_history(all_bars["1h"], cutoff_ms=CUT, published_ms=CUT, frame="15m") is None
    value["frames"]["15m"] = value["frames"]["1h"]
    path.write_text(json.dumps({"BTCUSDT": value}))
    assert not read_projected_bars(path, card, frame="15m")
    market.bars["1h"] = (*all_bars["1h"][:-1], replace(all_bars["1h"][-1],
                          source={"finality": "FORMING", "source_available_venue_ms": CUT}))
    assert make_projection(card, market, frame="1h") is None


def test_snapshot_cache_refresh_revision_ttl_and_failed_load():
    import pytest

    from quant_agent_bridge.client05_interaction import MarketSnapshotCache

    revision = [1]
    clock = [0]
    calls = []
    def load():
        calls.append(revision[0])
        if revision[0] == 3:
            raise ValueError("invalid publication")
        return object()
    cache = MarketSnapshotCache(load, lambda: revision[0], clock=lambda: clock[0], ttl_seconds=300)
    first = cache()
    assert cache() is first and len(calls) == 1
    refreshed = cache(force=True)
    assert refreshed is not first and cache() is refreshed and len(calls) == 2
    revision[0] = 2
    second = cache()
    assert second is not refreshed and len(calls) == 3
    clock[0] = 301
    assert cache() is not second and len(calls) == 4
    revision[0] = 3
    with pytest.raises(ValueError):
        cache()
    with pytest.raises(ValueError):
        cache()
    revision[0] = None
    assert cache() is not cache()


def test_snapshot_cache_never_reuses_unstable_revision():
    from quant_agent_bridge.client05_interaction import MarketSnapshotCache

    rev = [1]
    calls = []
    def load():
        calls.append(rev[0])
        rev[0] += 1
        return object()
    cache = MarketSnapshotCache(load, lambda: rev[0])
    assert cache() is not cache()
    assert calls == [1, 2]
