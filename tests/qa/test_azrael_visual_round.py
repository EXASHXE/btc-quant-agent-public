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


def test_upload_and_delivery_flow(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import run_radar
    cfg = SimpleNamespace(receive_id="ou_test", receive_id_type="open_id",
                          app_id="cli_test", app_secret="fake_test_value",
                          base_url=az.DEFAULT_BASE_URL)
    approval = SimpleNamespace(approved_destination=cfg.receive_id, feishu_config_sha256="test")
    monkeypatch.setattr(run_radar, "validate_approval", lambda **kw: approval)
    monkeypatch.setattr(az.FeishuConfig, "load", lambda *a, **kw: cfg)
    monkeypatch.setattr(az, "tls_context", lambda: None)
    monkeypatch.setenv(ui.ICON_REGISTRY_ENV, "")
    for env in ui._IMAGE_ENV.values():
        monkeypatch.setenv(env, "")
    uploaded = []
    sent = []
    def upload(*args):
        uploaded.append(args[-1].name)
        return f"img_v3_{len(uploaded):032x}"
    def post(host, port, context, path, body, **kwargs):
        if path == az.TOKEN_PATH:
            return 200, {"code": 0, "tenant_access_token": "fake-test-token"}
        assert len(uploaded) == 5
        sent.append(body)
        return 200, {"code": 0, "data": {"message_id": f"om_test{len(sent)}"}}
    monkeypatch.setattr(az, "upload_icon", upload)
    monkeypatch.setattr(az, "post_json", post)
    out = tmp_path / "R2"
    assert az.run(out, upload_icons=True) == 0
    assert len(uploaded) == 5 and len(sent) == 6
    assert len({m["uuid"] for m in sent}) == 6
    assert len(json.loads((out / "icon_registry.json").read_text())["icons"]) == 5
    report = json.loads((out / "LIVE_VISUAL_RECEIPT.json").read_text())
    assert report["provider_acks"] == 6
    assert report["callback"] == "NOT_RUN"
