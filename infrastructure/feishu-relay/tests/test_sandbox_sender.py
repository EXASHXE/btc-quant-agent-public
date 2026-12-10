from __future__ import annotations

import importlib.util
from pathlib import Path

from quant_agent_bridge import feishu_environment
from quant_agent_bridge import v6_cards as client05_cards
from quant_agent_bridge.feishu_environment import review_action_id_for_environment
from quant_agent_bridge.feishu_sender import FeishuSender

SCRIPT = Path(__file__).resolve().parents[1] / "send_sandbox_overview.py"
SPEC = importlib.util.spec_from_file_location("quant_feishu_sandbox_sender", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


def test_sandbox_sender_binds_sandbox_marker_and_center_button(monkeypatch):
    chat_id = "oc_sandbox_sender_test"
    owner = "ou_" + "a" * 20
    key = b"s" * 32
    observed = {}

    def fake_render(view, *, action, center=False, risk=False, notice=None, compact_patch_receipts=False):
        observed["center"] = center
        observed["risk"] = risk
        observed["value"] = action("center")
        return {"center": center, "action": observed["value"]}

    def fake_send(self, view, **kwargs):
        binder = feishu_environment.bind_actions(
            "overview", "a" * 64, chat_id=chat_id,
            sender_open_id=owner, signing_key=key,
        )
        rendered = client05_cards.render_overview(view, action=binder)
        return {"rendered": rendered, "kwargs": kwargs}

    monkeypatch.setattr(FeishuSender, "send_market_summary", fake_send)
    monkeypatch.setattr(client05_cards, "render_overview", fake_render)

    sender = MODULE.SandboxFeishuSender(
        None, client05=True, client05_audience=owner, client05_signing_key=key
    )
    sender.home_chat_id = chat_id
    result = sender.send_market_summary(object(), deadline_ms=123)

    value = result["rendered"]["action"]
    assert value["quant_environment"] == "sandbox"
    assert value["card_format"] == "CLIENT05_SOL_V52"
    assert value["action"] == "center"
    expected = review_action_id_for_environment(
        {name: item for name, item in value.items() if name != "action_id"},
        chat_id=chat_id, sender_open_id=owner, signing_key=key, expected_chat_id=chat_id,
    )
    assert value["action_id"] == expected
    assert observed["center"] is True
    assert observed["risk"] is True
    assert len(value["action_id"]) == 64


def test_initial_sender_loads_same_brain_registry(tmp_path, monkeypatch):
    import json

    from quant_agent_bridge import v6_ui as ui

    key = "img_v3_" + "a" * 32
    config = tmp_path / "ingress.json"
    (tmp_path / "icons.json").write_text(json.dumps({"icons": {"ai": {"img_key": key}}}))
    monkeypatch.delenv(ui.ICON_REGISTRY_ENV, raising=False)
    monkeypatch.delenv("QUANT_FEISHU_BRAIN_IMAGE_KEY", raising=False)
    assert ui.semantic_icon("ai")["tag"] == "standard_icon"
    assert MODULE.bind_sender_icon_registry(config) == "CUSTOM_KEY_BOUND"
    assert ui.semantic_icon("ai") == {"tag": "custom_icon", "img_key": key}
