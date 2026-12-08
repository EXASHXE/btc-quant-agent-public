import hashlib
import hmac
import json

import pytest

from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_environment import FeishuEnvironmentRouter

NOW = 1_800_000_000_000
SANDBOX_KEY = b"s" * 32
PRODUCTION_KEY = b"p" * 32


class GatewaySpy:
    def __init__(self, key, result):
        self.key = key
        self.result = result
        self.calls = []

    def handle(self, body, *, timestamp, nonce, signature):
        signed = b"QUANT_FEISHU_GATEWAY_V1\n" + timestamp.encode() + b"\n" + nonce.encode() + b"\n" + body
        expected = hmac.new(self.key, signed, hashlib.sha256).hexdigest()
        assert hmac.compare_digest(signature, expected)
        self.calls.append((body, timestamp, nonce))
        return self.result


def _body(environment="sandbox", *, event_type="card.action.trigger"):
    return json.dumps({
        "schema": "2.0",
        "header": {"event_type": event_type, "create_time": str(NOW)},
        "event": {"action": {"value": {
            "card_format": "CLIENT05_SOL_V52", "surface": "overview", "snapshot": "a" * 64,
            "revision": 1, "quant_environment": environment, "action": "center", "action_id": "b" * 64,
        }}},
    }, separators=(",", ":")).encode()


def _router(sandbox_enabled=True, production_enabled=False):
    sandbox = GatewaySpy(SANDBOX_KEY, {"env": "sandbox"})
    production = GatewaySpy(PRODUCTION_KEY, {"env": "production"})
    router = FeishuEnvironmentRouter(
        gateways={"sandbox": sandbox, "production": production},
        gateway_keys={"sandbox": SANDBOX_KEY, "production": PRODUCTION_KEY},
        enabled={"sandbox": sandbox_enabled, "production": production_enabled},
        clock_ms=lambda: NOW,
    )
    return router, sandbox, production


def test_router_dispatches_only_to_marked_environment_with_environment_key():
    router, sandbox, production = _router()
    assert router.handle(_body("sandbox")) == {"env": "sandbox"}
    assert len(sandbox.calls) == 1
    first_nonce = sandbox.calls[0][2]
    assert first_nonce.startswith("feishu_") and len(first_nonce) == 55
    assert production.calls == []
    router.handle(_body("sandbox"))
    assert sandbox.calls[1][2] == first_nonce
    with pytest.raises(BridgeError, match="FEISHU_ENVIRONMENT_DEFAULT_OFF"):
        router.handle(_body("production"))
    assert production.calls == []


@pytest.mark.parametrize("body", [
    b"{}",
    _body(None),
    _body("staging"),
    _body("sandbox", event_type="im.message.receive_v1"),
])
def test_router_rejects_missing_unknown_or_non_card_environment(body):
    router, sandbox, production = _router()
    with pytest.raises(BridgeError):
        router.handle(body)
    assert sandbox.calls == production.calls == []


def test_router_rejects_legacy_callbacks_without_v6_card_format():
    router, sandbox, production = _router()
    payload = json.loads(_body("sandbox"))
    del payload["event"]["action"]["value"]["card_format"]
    with pytest.raises(BridgeError, match="FEISHU_ENVIRONMENT_REQUIRED"):
        router.handle(json.dumps(payload).encode())
    assert sandbox.calls == production.calls == []


def test_router_rejects_reused_environment_keys():
    with pytest.raises(BridgeError, match="FEISHU_ENVIRONMENT_KEYS_REUSED"):
        FeishuEnvironmentRouter(
            gateways={"sandbox": GatewaySpy(SANDBOX_KEY, {}), "production": GatewaySpy(SANDBOX_KEY, {})},
            gateway_keys={"sandbox": SANDBOX_KEY, "production": SANDBOX_KEY},
            enabled={"sandbox": True, "production": False},
            clock_ms=lambda: NOW,
        )


def test_configured_home_chat_and_environment_are_bound_into_action_signature(tmp_path):
    from quant_agent_bridge.client05_interaction import bind_actions
    from quant_agent_bridge.feishu_environment import review_action_id_for_environment
    from quant_agent_bridge.hermes_adapter import FeishuOrigin, authorize

    owner = "ou_sandbox_owner"
    home_chat = "oc_sandbox_owner_chat"
    policy = tmp_path / "paired-senders.json"
    policy.write_text(json.dumps({owner: {"role": "OWNER"}}), encoding="utf-8")
    policy.chmod(0o600)
    origin = FeishuOrigin(owner, home_chat, "om_sandbox_card", 1)
    authorize(origin, policy, home_chat_id=home_chat)
    with pytest.raises(BridgeError, match="HERMES_ORIGIN_UNAUTHORIZED"):
        authorize(origin, policy, home_chat_id="oc_wrong_chat")

    signing_key = b"a" * 32
    binder = bind_actions(
        "overview", "b" * 64, chat_id=home_chat, sender_open_id=owner,
        signing_key=signing_key, environment_id="sandbox", expected_chat_id=home_chat,
    )
    value = binder("center")
    assert value["quant_environment"] == "sandbox"
    signed_payload = {k: v for k, v in value.items() if k != "action_id"}
    expected = review_action_id_for_environment(
        signed_payload, chat_id=home_chat, sender_open_id=owner,
        signing_key=signing_key, expected_chat_id=home_chat,
    )
    assert hmac.compare_digest(value["action_id"], expected)
    with pytest.raises(BridgeError, match="REVIEW_CALLBACK_AUDIENCE_INVALID"):
        review_action_id_for_environment(
            signed_payload, chat_id=home_chat, sender_open_id=owner,
            signing_key=signing_key, expected_chat_id="oc_wrong_chat",
        )
    prod_value = bind_actions(
        "overview", "b" * 64, chat_id=home_chat, sender_open_id=owner,
        signing_key=b"p" * 32, environment_id="production", expected_chat_id=home_chat,
    )("center")
    assert prod_value["quant_environment"] == "production"
    assert prod_value["action_id"] != value["action_id"]
