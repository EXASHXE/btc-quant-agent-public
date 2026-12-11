"""Exercise both advisory reason codes with the frozen executable fixture geometry."""

from dataclasses import replace

import pytest
from test_strategy import SYMBOL, after, system

from quant_core.collector import GENUINE, QA


@pytest.mark.parametrize(("lane", "reason"), [
    (QA, "MARKET_SIDE_ELIGIBLE_SYNTHETIC"),
    (GENUINE, "MARKET_SIDE_ELIGIBLE_GENUINE"),
])
def test_lane_reason_without_changing_risk_geometry(tmp_path, monkeypatch, lane, reason):
    fixture, engine = system(tmp_path)
    raw = engine.adapter.read

    def lane_fixture(*args, **kwargs):
        market = raw(*args, **kwargs)
        return replace(market, source={**market.source, "source_lane": lane})

    monkeypatch.setattr(engine.adapter, "read", lane_fixture)
    engine.evaluate(SYMBOL)
    card = after(fixture, engine)
    assert card["market_status"] == "EXECUTABLE" and card["evidence"] == lane
    assert card["reasons"] == [reason]
    assert card["account_context_status"] == "UNAVAILABLE"
    assert card["first_targets"] == [
        {key: target[key] for key in ("label", "price", "status", "reason")}
        for target in card["plan"]["targets"]
    ]
