import importlib.util
import json
import sys
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as Data

import pytest

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.facade import AgentFacade
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin, record_feedback

ASSETS = Path(__file__).resolve().parents[2] / "packages/quant_agent_bridge/hermes_assets"
SENDER = "ou_paired_sender"
OTHER = "ou_another_paired_sender"


@pytest.fixture
def credentials(tmp_path, private_state, write_card):
    card = write_card()
    policy = tmp_path / "approved.json"
    policy.write_text(json.dumps({SENDER: {}, OTHER: {}}))
    policy.chmod(0o600)
    origin = FeishuOrigin(SENDER, HOME_CHAT, "om_sample", card["evaluated_ms"] + 10)
    payload = {"sender_open_id": SENDER, "chat_id": HOME_CHAT, "card_id": card["card_id"],
                   "action": "NOTE", "time_ms": origin.time_ms, "note": "人工备注"}
    return AgentFacade(private_state), policy, origin, payload


@pytest.mark.parametrize(("origin_change", "payload_change", "error"), [
    ({"sender_open_id": "ou_unknown"}, {"sender_open_id": "ou_unknown"}, "HERMES_SENDER_UNAUTHORIZED"),
    ({"chat_id": "oc_elsewhere"}, {"chat_id": "oc_elsewhere"}, "HERMES_ORIGIN_UNAUTHORIZED"),
    ({}, {"sender_open_id": OTHER}, "HERMES_ORIGIN_MISMATCH"),
    ({}, {"sender_open_id": "Owner"}, "HERMES_ORIGIN_MISMATCH"),
    ({}, {"chat_id": "oc_elsewhere"}, "HERMES_ORIGIN_MISMATCH"),
    ({}, {"card_id": "2fb6e77f4a3a"}, "HERMES_FULL_CARD_ID_REQUIRED"),
    ({}, {"card_id": None}, "HERMES_FULL_CARD_ID_REQUIRED"),
    ({}, {"card_id": "a" * 64}, "NOT_FOUND"),
    ({}, {"action": "EXECUTABLE"}, "HERMES_FEEDBACK_INVALID"),
    ({}, {"action": []}, "HERMES_FEEDBACK_INVALID"),
    ({}, {"operator_id": "Owner"}, "HERMES_FEEDBACK_INVALID"),
])
def test_denied_before_journal_append(credentials, origin_change, payload_change, error):
    facade, policy, origin, payload = credentials
    before = facade.reader.path.read_bytes()
    with pytest.raises(BridgeError, match=f"^{error}$"):
        record_feedback(facade, replace(origin, **origin_change), payload | payload_change, policy)
    assert before == facade.reader.path.read_bytes()


@pytest.mark.parametrize("policy_state", ["missing", "readable_by_group", "symlink", "malformed"])
def test_pairing_policy_fails_closed(credentials, tmp_path, policy_state):
    facade, policy, origin, payload = credentials
    if policy_state == "missing":
        policy.unlink()
    elif policy_state == "readable_by_group":
        policy.chmod(0o640)
    elif policy_state == "symlink":
        original = tmp_path / "original.json"
        policy.rename(original)
        policy.symlink_to(original)
    else:
        policy.write_text("[not a mapping]")
    with pytest.raises(BridgeError, match="^HERMES_POLICY_UNAVAILABLE$"):
        record_feedback(facade, origin, payload, policy)
    assert not any(event["kind"] == "MANUAL" for event in facade.recent_events())


@pytest.mark.parametrize("action", ["WATCH", "SKIP", "INTENDED_ACTION", "NOTE"])
def test_literal_note_retries_and_distinct_messages(credentials, tmp_path, action):
    facade, policy, origin, payload = credentials
    unwanted = tmp_path / "not-created"
    note = f'$(touch {unwanted}) `id` ; rm -rf | cat && echo "outer" \'inner\''
    payload |= {"action": action, "note": note}
    saved = record_feedback(facade, origin, payload, policy)
    assert record_feedback(facade, origin, payload, policy) == saved
    assert saved["operator_id"] == SENDER
    assert saved["exchange_fill_status"] == "UNKNOWN" and not unwanted.exists()

    other = record_feedback(facade, replace(origin, message_id="om_another"), payload, policy)
    assert other["operator_event_id"] != saved["operator_event_id"]
    events = [event for event in facade.recent_events() if event["kind"] == "MANUAL"]
    assert len(events) == 2
    assert all(event["detail"]["note"] == note for event in events)
    assert all(event["detail"]["operator_id"] == SENDER for event in events)
    assert facade.card_detail(payload["card_id"])["market_status"] == "WATCH"


@pytest.fixture
def native_plugin(monkeypatch):
    session = ModuleType("gateway.session_context")
    session._SESSION_TURN_EVENT = ContextVar("turn", default=None)
    bound = {}
    session.bound_session_env = lambda key: bound.get(key, "")
    monkeypatch.setitem(sys.modules, session.__name__, session)
    spec = importlib.util.spec_from_file_location("test_quant_s5_plugin", ASSETS / "plugins/quant-s5/__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(plugin)
    return plugin, session._SESSION_TURN_EVENT, bound


def test_native_plugin_binds_provider_open_id_to_managed_turn(native_plugin, credentials, monkeypatch):
    plugin, turn, bound = native_plugin
    facade, policy, origin, payload = credentials
    monkeypatch.setattr(plugin, "STATE", facade.state)
    monkeypatch.setattr(plugin, "POLICY", policy)
    note = '逐项核对 $(id) `id` ; x | cat "原样"'
    args = {"card_id": payload["card_id"], "action": "NOTE", "note": note}
    source = Data(platform=Data(value="feishu"), chat_id=HOME_CHAT, is_bot=False)
    event = Data(source=source, text=f"记录 NOTE {payload['card_id']} {note}", internal=False,
                 message_id=origin.message_id, sender_id=lambda: "tenant-user")
    event.raw_message = Data(event=Data(
        sender=Data(sender_id=Data(open_id=SENDER, user_id="tenant-user"), sender_type="user"),
        message=Data(create_time=str(origin.time_ms), message_id=origin.message_id, chat_id=HOME_CHAT),
    ))
    bound |= {"HERMES_SESSION_PLATFORM": "feishu", "HERMES_SESSION_CHAT_ID": HOME_CHAT,
              "HERMES_SESSION_ACTOR_ID": "tenant-user"}
    assert plugin.capture_ingress(event) is None
    event.raw_message = None  # Durable Hermes admission reconstructs the event without provider data.
    turn.set(event)
    assert json.loads(plugin.response(plugin.query, {"kind": "card", "card_id": args["card_id"]}))["card_id"] == args["card_id"]
    assert json.loads(plugin.response(plugin.feedback, args | {"sender_open_id": OTHER}))["error"] == "HERMES_FEEDBACK_INVALID"
    assert json.loads(plugin.response(plugin.feedback, args | {"note": "altered"}))["error"] == "HERMES_EXPLICIT_FEEDBACK_REQUIRED"
    bound["HERMES_SESSION_ACTOR_ID"] = OTHER
    assert json.loads(plugin.response(plugin.feedback, args))["error"] == "HERMES_ORIGIN_UNAUTHORIZED"
    bound["HERMES_SESSION_ACTOR_ID"] = "tenant-user"
    assert json.loads(plugin.response(plugin.feedback, args)) == {
        "card_id": args["card_id"], "action": "NOTE", "exchange_fill_status": "UNKNOWN"}
    assert plugin.guard_home_tools("terminal")["action"] == "block"
    assert plugin.guard_home_tools("send_message")["action"] == "block"
    assert plugin.guard_home_tools("quant_query") is None
    events = json.loads(plugin.response(plugin.query, {"kind": "events"}))
    assert next(event["detail"] for event in events if event["kind"] == "MANUAL") == {"exchange_fill_status": "UNKNOWN"}
    bound["HERMES_SESSION_CHAT_ID"] = "oc_elsewhere"
    assert json.loads(plugin.response(plugin.feedback, args))["error"] == "HERMES_ORIGIN_UNAUTHORIZED"
    assert plugin.guard_home_tools("terminal") is None
    event.text = "/restart"
    assert plugin.capture_ingress(event)["action"] == "skip"


def test_skill_and_memory_assets_have_offline_authority_boundaries():
    skill = (ASSETS / "skills/quant/SKILL.md").read_text()
    assert skill.startswith("---\nname: quant\n")
    for required in ("quant_query", "quant_feedback", "禁用", "--live", "--yes", "--live-feishu",
                     "UNKNOWN", "完整 card_id", "outbox"):
        assert required in skill
    assert "card_id" in (ASSETS / "memories/MEMORY.md").read_text()
    assert "evaluated_ms" in (ASSETS / "memories/MEMORY.md").read_text()
    for path in ASSETS.rglob("*"):
        if path.suffix in {".md", ".py", ".yaml"}:
            for secret in ("app_secret", "Authorization: Bearer", "sk-proj-", "tenant_access_token"):
                assert secret not in path.read_text()
