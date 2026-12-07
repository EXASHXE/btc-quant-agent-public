import json

import azrael_visual_acceptance as az
from quant_agent_bridge import native_card_ui as ui


def test_round_uuid_scoped():
    a = az.round_uuid("R1", "a", "long")
    assert len(a) == 36
    assert a == az.round_uuid("R1", "a", "long")
    assert len({a, az.round_uuid("R2", "a", "long"),
                az.round_uuid("R1", "b", "long"),
                az.round_uuid("R1", "a", "short")}) == 4


def test_all_custom_icon_roles_and_summary(monkeypatch):
    keys = {role: f"img_v3_{i:032x}" for i, role in enumerate(ui.ICON_ASSET_MANIFEST, 1)}
    for role, key in keys.items():
        monkeypatch.setenv(ui._IMAGE_ENV[role], key)
    cards = list(az.cards_for_live_visual())
    assert len(cards) == 6
    actual = set()
    for name, card in cards:
        found = {node["img_key"] for node in az.walk(card) if node.get("tag") == "custom_icon"}
        if name in ('market_overview', 'long_opportunity', 'short_opportunity', 'mtf_regime_full'):
            assert found, name
        actual |= found
        assert "结构结构暂缺" not in json.dumps(card, ensure_ascii=False)
    assert actual == set(keys.values())
