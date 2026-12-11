"""Deterministic Sandbox callback and provider-wire fixtures."""

import json
import sqlite3
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_v15_client05_sol import GATEWAY_KEY, _buttons, _text
from test_v611_advisory_v3 import NOW, SKILL, backend, capture
from test_w2_p0_daily_use_hardening import OTHER, SENDER, SIGNING_KEY

from quant_agent_bridge import market_capture, outbox
from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.feishu_environment import (
    bind_actions,
    overview_binding,
)
from quant_agent_bridge.feishu_interaction import FeishuEnvironmentRouter
from quant_agent_bridge.feishu_sender import build_feishu_patch_transport
from quant_agent_bridge.feishu_unified_ipc import json_bytes
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.market_summary_view import SUMMARY_MAX_AGE_MS
from quant_agent_bridge.outbox import SummaryDeliveryKey, SummaryDeliveryOutbox
from quant_agent_bridge.publication_manifest import MANIFEST_DB_NAME
from quant_core.model import digest

RELAY = Path(__file__).resolve().parents[2] / "infrastructure/feishu-relay"
APP = "cli_canary_fixture"
MESSAGE = "om_canary_fixture"


def protected(path, data, mode=0o600):
    raw = data if isinstance(data, bytes) else json_bytes(data)
    path.write_bytes(raw)
    path.chmod(mode)
    return raw


@pytest.fixture
def canary_fixture(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(RELAY))
    import run_feishu_gateway as relay
    from sandbox_canary import SandboxCanary

    captured = capture(status="WATCH")
    state, source = tmp_path / "state", tmp_path / "snapshot"
    state.mkdir(mode=0o700)
    source.mkdir(mode=0o700)
    for name in ("decision.sqlite", MANIFEST_DB_NAME):
        protected(source / name, b"offline fixture", 0o400)
    path, pairing = tmp_path / "canary.json", tmp_path / "pairing.json"
    protected(pairing, {SENDER: {"role": "OWNER"}})
    feishu = protected(tmp_path / "sandbox-canary-feishu.json", {
        "app_id": APP, "app_secret": "offline-fixture", "receive_id_type": "chat_id",
        "receive_id": HOME_CHAT, "enable_native_card_update": True,
    })
    env = {
        "enabled": True, "state": str(state), "source_market_state": str(source),
        "pairing_policy": str(pairing), "home_chat_id": HOME_CHAT, "recipient_open_id": SENDER,
        "enable_client05": True, "enable_client07_workspace": True, "enable_v6_terminal": True,
        "enable_unified_callbacks": False, "layer2": {"enabled": False},
        "advisory": {
            "enabled": True, "inspection_id": "case-1", "tick_ms": captured.view.tick_ms,
            "manifest_sha256": captured.publication_manifest["manifest_sha256"], "provider": "gemini",
            "model": "gemini-4-hydrogen", "skill_directory": str(SKILL),
        },
        "card_update": {"enabled": True, "feishu_config_sha256": sha256(feishu).hexdigest()},
    }
    document = {
        "schema": "QUANT_FEISHU_UNIFIED_INGRESS_V1", "enabled": True, "app_id": APP,
        "environments": {"sandbox": env, "production": {"enabled": False}},
    }
    canary = SandboxCanary.parse(path, protected(path, document))
    credentials = tmp_path / "credentials"
    credentials.mkdir(mode=0o700)
    protected(credentials / relay.SANDBOX_GATEWAY_CREDENTIAL, GATEWAY_KEY, 0o400)
    protected(credentials / relay.SANDBOX_ACTION_CREDENTIAL, SIGNING_KEY, 0o400)
    monkeypatch.setattr(relay, "product_facade", lambda _: SimpleNamespace(
        state=source, market_context=lambda *a, **kw: None))
    monkeypatch.setattr(market_capture, "capture_latest", lambda _: captured)
    now = [NOW]
    monkeypatch.setattr(outbox, "time", SimpleNamespace(time_ns=lambda: now[0] * 1_000_000))
    clock = SimpleNamespace(sample=lambda: SimpleNamespace(wall_ms=now[0]))
    runs, patches = [], []

    def fake_runs(directory, provider, *, skill_directory, session_scope):
        assert directory == credentials and provider == "gemini" and skill_directory == SKILL
        assert session_scope == canary.delivery_identity

        def invoke(prompt, **kwargs):
            runs.append(json.loads(prompt)["scope"])
            run = "run_" + "1" * 32
            return replace(
                backend(prompt, **kwargs), input_tokens_scope="HERMES_SESSION",
                output_tokens_scope="HERMES_SESSION", provider_requested=provider, provider_executed=provider,
                run_id=run, physical_session_id=run, events_sha256="e" * 64,
                execution_provenance="HERMES_RUNS_EVENTS_AND_STATE_DB_SCHEMA_35",
                auxiliary_accounting_status="FINAL",
            )
        return invoke

    def http(method, path, headers, body, _timeout):
        assert method == "PATCH" and path.endswith("/" + MESSAGE)
        assert headers["Authorization"] == "Bearer fixture-token"
        patches.append(body)
        return 200, {"code": 0}

    import sandbox_canary

    monkeypatch.setattr(sandbox_canary, "hermes_v3_backend", fake_runs)
    monkeypatch.setattr(sandbox_canary, "build_feishu_patch_transport", lambda **kwargs:
                        build_feishu_patch_transport(http_request=http, token_provider=lambda _: "fixture-token",
                                                     **kwargs))

    def gateway(*, worker=False):
        result, _, _, _ = relay._build_sandbox_gateway(
            env, credentials_dir=credentials, clock=clock, config_path=path, config_raw=path.read_bytes(),
            unified_app_id=APP, canary=canary, canary_worker=worker,
        )
        return result

    def action(*, signing_key=SIGNING_KEY, revision=1, environment="sandbox"):
        return bind_actions(
            "overview", overview_binding(captured.view), chat_id=HOME_CHAT, sender_open_id=SENDER,
            signing_key=signing_key, symbol="BTCUSDT", revision=revision,
            environment_id=environment, expected_chat_id=HOME_CHAT,
        )("market_ai")

    def callback(value, *, message=MESSAGE, actor=SENDER, event_id="evt_canary_fixture"):
        return json_bytes({
            "schema": "2.0", "header": {"app_id": APP, "create_time": str(now[0]),
                                        "event_type": "card.action.trigger", "event_id": event_id},
            "event": {"operator": {"open_id": actor}, "context": {
                "open_chat_id": HOME_CHAT, "open_message_id": message}, "action": {"value": value}},
        })

    def send_receipt(identity, message):
        key = SummaryDeliveryKey(HOME_CHAT, captured.view.tick_ms, identity,
                                 captured.view.source_publication_sha256, captured.view.summary_id,
                                 captured.view.universe_digest, "a" * 64)
        db = SummaryDeliveryOutbox(state)
        db.claim(key)
        db.finish(key, "PROVIDER_ACK", message)

    return SimpleNamespace(canary=canary, document=document, gateway=gateway, action=action, callback=callback,
                           credentials=credentials, captured=captured,
                           send_receipt=send_receipt, runs=runs, patches=patches, now=now)


def test_sandbox_canary_joined_ack_and_idempotent_sender_retry(canary_fixture):
    from send_sandbox_overview import main

    f = canary_fixture
    ingress = f.gateway()
    router = FeishuEnvironmentRouter(
        gateways={"sandbox": ingress}, gateway_keys={"sandbox": GATEWAY_KEY},
        enabled={"sandbox": True}, clock_ms=lambda: f.now[0],
    )
    f.send_receipt(f.canary.delivery_identity, MESSAGE)
    f.send_receipt("b" * 64, "om_previous_sandbox")
    for callback, error in [
        (f.callback(f.action(), message="om_previous_sandbox"), "FEISHU_UNIFIED_ORIGINAL_CARD"),
        (f.callback(f.action(), actor=OTHER), "HERMES_SENDER_UNAUTHORIZED"),
        (f.callback(f.action(signing_key=b"p" * 32)), "FEISHU_UNIFIED_ACTION"),
        (f.callback(f.action(environment="production")), "FEISHU_ENVIRONMENT_DEFAULT_OFF"),
        (f.callback(f.action(revision=2)), "FEISHU_UNIFIED_ORIGINAL_CARD"),
    ]:
        with pytest.raises(BridgeError, match=error):
            router.handle(callback)
    admitted = f.callback(f.action())
    assert "toast" in router.handle(admitted)
    with pytest.raises(BridgeError, match="FEISHU_GATEWAY_REPLAY"):
        router.handle(admitted)
    assert not f.runs and not f.patches
    worker = f.gateway(worker=True)
    worker.client05.tick(signing_key=SIGNING_KEY)
    worker.client05.tick(signing_key=SIGNING_KEY)
    assert f.runs == ["MARKET"] and len(f.patches) == 1
    with sqlite3.connect(f.canary.ledger) as db:
        message, revision, state, request_id = db.execute(
            "SELECT message_id,revision,state,patch_request FROM summary_advisory_anchor_v3"
        ).fetchone()
        result, delivery, key = db.execute(
            "SELECT state,delivery,update_key FROM workspace_reviews_v1 WHERE request_id=?", (request_id,)
        ).fetchone()
        receipt = json.loads(db.execute(
            "SELECT receipt FROM summary_provider_receipts_v3 WHERE request_id=?", (request_id,)
        ).fetchone()[0])
    assert (message, revision, state, result, delivery) == (MESSAGE, 2, "CURRENT", "VERIFIED", "UPDATED")
    assert json.loads(key)["original_message_id"] == f.canary.anchor()["message_id"] == MESSAGE
    card = json.loads(json.loads(f.patches[0])["content"])
    assert "Sandbox · AI 验收 · v2" in _text(card)
    assert "market_ai" not in _buttons(card)
    assert {"select", "inspect", "refresh", "center", "risk"} <= _buttons(card).keys()
    assert json.loads(key)["revision"] == revision
    assert json.loads(key)["payload_digest"] == digest(card)
    assert receipt == {"http_status": 200, "provider_code": 0, "response_sha256": digest({"code": 0}),
                       "request_sha256": sha256(f.patches[0]).hexdigest()}
    f.now[0] = f.captured.view.as_of_ms + SUMMARY_MAX_AGE_MS
    with pytest.raises(BridgeError, match="FEISHU_UNIFIED_ORIGINAL_CARD"):
        router.handle(f.callback(f.action(), event_id="evt_stale_fixture"))
    # Exact sender retry can return an ACK without credentials, a fresh snapshot or network.
    args = ["--config", str(f.canary.path), "--inspection-id", f.canary.inspection_id, "--send"]
    ingress_path = f.canary.path.with_name("ingress.json")
    protected(ingress_path, f.document)
    assert main(args) == 0
    assert len(f.patches) == 1
    shared = deepcopy(f.document)
    shared["environments"]["sandbox"]["state"] = str(f.canary.ledger.parent.parent / "other")
    protected(ingress_path, shared)
    with pytest.raises(BridgeError, match="SANDBOX_CANARY_INGRESS_BINDING"):
        main(args)


def test_sandbox_canary_configuration_rejects_cross_environment(canary_fixture):
    from sandbox_canary import SandboxCanary

    f = canary_fixture
    for key, value in [("state", f.canary.env["source_market_state"]),
                       ("layer2", {"enabled": True}), ("enable_trade_callbacks", False),
                       ("advisory", f.canary.env["advisory"] | {"auto": {"enabled": True}})]:
        document = deepcopy(f.document)
        document["environments"]["sandbox"][key] = value
        with pytest.raises(BridgeError, match="SANDBOX_CANARY"):
            SandboxCanary.parse(f.canary.path, json_bytes(document))
    with pytest.raises(BridgeError, match="SANDBOX_CANARY_INGRESS_BINDING"):
        f.canary.match_ingress(APP, f.canary.env | {"recipient_open_id": OTHER})
    prod = deepcopy(f.document)
    prod["environments"]["production"] = {"enabled": True, "card_update": {"enabled": False}}
    with pytest.raises(BridgeError, match="SANDBOX_CANARY_ISOLATION"):
        SandboxCanary.parse(f.canary.path, json_bytes(prod))
    protected(f.canary.feishu_path, {"app_id": APP, "receive_id": "oc_wrong"})
    with pytest.raises(BridgeError, match="FEISHU_CONFIG_BINDING_CHANGED"):
        f.canary.load_feishu()


def test_profile_selects_isolated_gateway_and_worker_cannot_build_production(canary_fixture, monkeypatch):
    import run_feishu_gateway as ingress

    f = canary_fixture
    folder = f.canary.path.parent
    production = {
        "enabled": True, "state": str(folder / "operator"), "workspace_state": str(folder / "workspace"),
        "advisory": {"enabled": True, "v3": {"auto": {"enabled": True}}},
        "card_update": {"enabled": False}, "layer2": {"enabled": False},
    }
    shared = deepcopy(f.document)
    sandbox = shared["environments"]["sandbox"]
    sandbox.pop("advisory")
    sandbox.pop("card_update")
    shared["environments"]["production"] = production
    cfg_path = folder / "ingress.json"
    raw = protected(cfg_path, shared)
    seen = []

    def build(env, **kwargs):
        assert env == production and kwargs["config_raw"] == raw
        seen.append(env)
        gateway = SimpleNamespace(_action_key=b"a" * 32, _gateway_key=b"g" * 32,
                                  service_workspace=lambda: None)
        return gateway, gateway._gateway_key

    def serve(_socket, router, *, workspace_tick=None):
        if workspace_tick is None:
            assert set(router._gateways) == {"sandbox"}
            assert router._gateways["sandbox"].client05.v3_auto_config["enabled"] is False
        else:
            assert set(router._gateways) == {"production"}
            assert router._gateways["production"].service_workspace == workspace_tick

    monkeypatch.setattr(ingress, "build_production_gateway", build)
    monkeypatch.setattr(ingress, "serve", serve)
    args = ["--transport", "ipc", "--config", str(cfg_path), "--credentials-dir", str(f.credentials)]
    canary_args = ["--sandbox-canary-config", str(f.canary.path)]
    sandbox_args = [*args, "--profile", "sandbox", "--socket", str(folder / "sandbox.sock"), *canary_args]
    production_args = [*args, "--profile", "production", "--socket", str(folder / "production.sock")]
    assert ingress.main(sandbox_args) == 0
    assert ingress.main([*sandbox_args, "--sandbox-canary-worker"]) == 2
    assert not seen
    assert ingress.main([*production_args, *canary_args]) == 2
    assert ingress.main(production_args) == 0
    assert seen == [production] and cfg_path.read_bytes() == raw
    production["workspace_state"] = f.canary.env["state"]
    protected(cfg_path, shared)
    assert ingress.main(sandbox_args) == 2
    assert len(seen) == 1

def test_sandbox_failure_is_written_to_original_card(canary_fixture):
    f = canary_fixture
    ingress = f.gateway()
    router = FeishuEnvironmentRouter(
        gateways={"sandbox": ingress}, gateway_keys={"sandbox": GATEWAY_KEY},
        enabled={"sandbox": True}, clock_ms=lambda: f.now[0],
    )
    f.send_receipt(f.canary.delivery_identity, MESSAGE)
    assert "toast" in router.handle(f.callback(f.action()))
    worker = f.gateway(worker=True)

    def failed_backend(*args, **kwargs):
        raise ValueError("ADVISORY_V3_BINDING")

    worker.client05.v3_backend = failed_backend
    worker.client05.tick(signing_key=SIGNING_KEY)
    worker.client05.tick(signing_key=SIGNING_KEY)
    assert len(f.patches) == 1
    card = json.loads(json.loads(f.patches[0])["content"])
    assert "研判失败" in _text(card)
    assert "market_ai" not in _buttons(card)
    with sqlite3.connect(f.canary.ledger) as db:
        assert db.execute("SELECT state,delivery FROM workspace_reviews_v1").fetchone() == ("FAILED", "UPDATED")
        assert db.execute("SELECT revision FROM summary_advisory_anchor_v3").fetchone() == (2,)

def test_sandbox_overview_keeps_single_symbol_navigation(canary_fixture):
    f = canary_fixture
    router = FeishuEnvironmentRouter(
        gateways={"sandbox": f.gateway()}, gateway_keys={"sandbox": GATEWAY_KEY},
        enabled={"sandbox": True}, clock_ms=lambda: f.now[0],
    )
    f.send_receipt(f.canary.delivery_identity, MESSAGE)
    action = f.action()
    bind = bind_actions("overview", action["snapshot"], chat_id=HOME_CHAT,
                        sender_open_id=SENDER, signing_key=SIGNING_KEY,
                        symbol="BTCUSDT", revision=1, environment_id="sandbox",
                        expected_chat_id=HOME_CHAT)
    detail = router.handle(f.callback(bind("inspect")))
    detail_card = detail["card"]["data"]
    back = _buttons(detail_card)["overview"]
    assert back["revision"] == 2
    overview = router.handle(f.callback(back, event_id="evt_return"))
    assert {"market_ai", "select", "inspect", "refresh", "center", "risk"} <= _buttons(overview["card"]["data"]).keys()
    assert _buttons(overview["card"]["data"])["market_ai"]["revision"] == 3
