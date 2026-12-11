"""Production route wiring with synthetic fixtures; no external providers."""
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
from _market_summary_fixtures import CFG_SHA, DAY_4H, _card
from test_v6_unified_feishu_ingress import APP, RELAY
from test_v15_client05_sol import GATEWAY_KEY, _buttons, _text
from test_v15_v6_integrated_terminal import NOW, SENDER, SIGNING_KEY
from test_v15_v6_signed_gateway_route import _setup, interaction  # noqa: F401

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.facade import AgentFacade
from quant_agent_bridge.feishu_environment import (
    bind_actions,
    overview_binding,
)
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_agent_bridge.feishu_unified_ipc import json_bytes
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.market_summary_view import build_market_summary_view
from quant_agent_bridge.outbox import SummaryDeliveryOutbox
from quant_core.radar_runtime import radar_state_path
from quant_transport.routes import DAILY_USE_SYMBOLS


def production_fixture(private_state, interaction, monkeypatch):  # noqa: F811
    monkeypatch.syspath_prepend(str(RELAY))
    import run_feishu_gateway as runner
    view, _, _, reference, _, clock = _setup(private_state, interaction)
    (private_state / "decision.sqlite").touch()
    radar_state_path(private_state).mkdir(mode=0o700)
    workspace = private_state.parent / "production-workspace"
    policy = private_state.parent / "production-policy.json"
    policy.write_bytes(json_bytes({SENDER: {}}))
    policy.chmod(0o600)
    credentials = private_state.parent / "production-creds"
    credentials.mkdir(mode=0o700)
    for name, key in [("quant-feishu-gateway-key", GATEWAY_KEY), ("quant-feishu-action-key", SIGNING_KEY)]:
        path = credentials / name
        path.write_bytes(key)
        path.chmod(0o400)
    env = {"enabled": True, "state": str(private_state),
           "workspace_state": str(workspace), "pairing_policy": str(policy),
           "home_chat_id": HOME_CHAT, "recipient_open_id": SENDER, "layer2": {"enabled": False}}
    config = {"schema": runner.SCHEMA, "enabled": True, "app_id": APP,
              "environments": {"sandbox": {"enabled": False}, "production": env}}
    config_path = private_state.parent / "unified.json"
    config_path.write_bytes(json_bytes(config))
    config_path.chmod(0o600)
    def facade_factory(state, **kwargs):
        interaction.facade.public_history_path = kwargs["history_path"]
        return interaction.facade

    monkeypatch.setattr(runner, "ProductionPublicFacade", facade_factory)
    monkeypatch.setattr(interaction.facade, "market_context", interaction.market_context, raising=False)
    monkeypatch.setattr(runner, "SystemClock",
                        lambda: SimpleNamespace(sample=lambda: SimpleNamespace(wall_ms=clock[0])))
    return runner, view, reference, config, config_path, credentials, workspace


def test_production_real_route_assembly_and_ack(private_state, interaction, monkeypatch):  # noqa: F811
    runner, view, reference, config, config_path, credentials, workspace = production_fixture(
        private_state, interaction, monkeypatch)

    def serve(path, router, *, workspace_tick):
        assert router._enabled == {"production": True}
        gateway = router._gateways["production"]
        assert gateway.client05.environment_id == "production"
        assert gateway.client05.ledger.parent == workspace
        assert gateway.client05.interaction.facade.state == private_state
        assert gateway.client05.interaction.facade.public_history_path == private_state / "public_history_4h.json"
        assert gateway.allow_trade_callbacks is False
        assert gateway.client05.candidate_backend is None
        assert gateway.client05.update_transport is None
        assert callable(workspace_tick)
        gateway.client05.capture = reference.capture
        binder = bind_actions("overview", overview_binding(view), chat_id=HOME_CHAT,
                              sender_open_id=SENDER, signing_key=SIGNING_KEY)
        doc = {"schema": "2.0", "header": {"app_id": APP, "event_type": "card.action.trigger",
                                           "event_id": "evt_production", "create_time": str(NOW * 1000)},
               "event": {"operator": {"open_id": SENDER},
                         "context": {"open_chat_id": HOME_CHAT, "open_message_id": "om_fixture"},
                         "action": {"value": binder("center")}}}
        forged = copy.deepcopy(doc)
        forged["event"]["context"]["open_message_id"] = "om_unacknowledged"
        with pytest.raises(BridgeError, match="FEISHU_UNIFIED_ORIGINAL_CARD"):
            router.handle(json_bytes(forged))
        result = router.handle(json_bytes(doc))
        assert "机会中心" in _text(result["card"]["data"])
        with pytest.raises(BridgeError, match="FEISHU_GATEWAY_REPLAY"):
            router.handle(json_bytes(doc))
        doc["header"]["event_id"] += "_sandbox"
        doc["event"]["action"]["value"]["quant_environment"] = "sandbox"
        with pytest.raises(BridgeError, match="FEISHU_ENVIRONMENT_DEFAULT_OFF"):
            router.handle(json_bytes(doc))
        config_path.write_bytes(json_bytes(config | {"enabled": False}))
        assert not gateway.client05.authorized()

    monkeypatch.setattr(runner, "serve", serve)
    assert runner.main(["--profile", "production", "--transport", "ipc", "--config", str(config_path), "--socket", str(workspace / "socket"),
                        "--credentials-dir", str(credentials)]) == 0


@pytest.mark.parametrize("mutation", ["layer2", "overlap", "keys", "unpaired", "bad_patch"])
def test_production_rejects_invalid_wiring(private_state, interaction, monkeypatch, mutation):  # noqa: F811
    runner, _, _, cfg, path, creds, workspace = production_fixture(private_state, interaction, monkeypatch)
    env = cfg["environments"]["production"]
    if mutation == "layer2":
        env["layer2"] = {"enabled": True}
    elif mutation == "overlap":
        env["workspace_state"] = str(private_state)
    elif mutation == "keys":
        target = creds / "quant-feishu-action-key"
        target.chmod(0o600)
        target.write_bytes(GATEWAY_KEY)
        target.chmod(0o400)
    elif mutation == "unpaired":
        env["recipient_open_id"] = "ou_other_fixture"
    else:
        env["card_update"] = {"enabled": True}
    path.write_bytes(json_bytes(cfg))
    monkeypatch.setattr(runner, "serve", lambda *a, **k: pytest.fail("invalid config admitted"))
    assert runner.main(["--profile", "production", "--transport", "ipc", "--config", str(path), "--socket", str(workspace / "socket"),
                        "--credentials-dir", str(creds)]) == 2


def test_production_sender_real_ack_and_signed_v6_navigation(private_state, monkeypatch):
    config = {"app_id": "cli_v6_fixture", "app_secret": "fixture_only", "receive_id": HOME_CHAT,
              "receive_id_type": "chat_id"}
    path = private_state / "feishu.json"
    path.write_bytes(json_bytes(config))
    path.chmod(0o600)
    cards = [_card(s, DAY_4H, status="NO_SETUP") for s in DAILY_USE_SYMBOLS]
    view = build_market_summary_view(configured_symbols=DAILY_USE_SYMBOLS, tick_ms=DAY_4H,
                                     now_ms=DAY_4H + 18000, cards=cards, config_sha256=CFG_SHA)
    sent = []

    def post(host, port, context, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_production_fixture"}
        sent.append(body)
        return 200, {"code": 0, "data": {"message_id": "om_production_fixture"}}

    monkeypatch.setattr("quant_agent_bridge.feishu_sender.post_json", post)
    sender = FeishuSender(AgentFacade(private_state), client05=True, client05_v6_terminal=True,
                          client05_audience=SENDER, client05_signing_key=SIGNING_KEY)
    args = {"config_identity_sha256": CFG_SHA, "expected_receive_id": HOME_CHAT,
            "expected_config_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "authorized": lambda: True, "clock_ms": lambda: DAY_4H + 20000,
            "deadline_ms": DAY_4H + 240000}
    result = sender.send_market_summary(view, **args)
    assert result["status"] == "SENT" and result["message_id"] == "om_production_fixture"
    assert SummaryDeliveryOutbox(private_state).has_acknowledged_message(
        receive_id=HOME_CHAT, message_id="om_production_fixture")
    assert len(sent) == 1
    rendered = json.loads(sent[0]["content"])
    buttons = _buttons(rendered)
    assert {"center", "risk", "inspect"} <= set(buttons)
    assert buttons["center"]["quant_environment"] == "production"
    assert sender.send_market_summary(view, **args)["status"] == "ALREADY_SENT"
    assert len(sent) == 1


def test_bounded_reader_verified_genuine_card_and_tamper(private_state, write_card):
    import sqlite3

    from quant_agent_bridge.production_public import ProductionPublicFacade
    old = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE", stamp=NOW)
    new = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE", stamp=NOW + 1)
    facade = ProductionPublicFacade(private_state)
    assert facade.latest_cards() == [new]
    assert facade.card_detail(old["card_id"]) == old
    # Tampering with a fixture's immutable trigger is rejected at schema check.
    with sqlite3.connect(private_state / "decision.sqlite") as db:
        db.execute("DROP TRIGGER lock_cards_UPDATE")
    with pytest.raises(BridgeError, match="JOURNAL_WRONG_SCHEMA"):
        facade.latest_cards()


def test_bounded_reader_rejects_synthetic(private_state, write_card):
    from quant_agent_bridge.production_public import ProductionPublicFacade
    write_card(status="NO_SETUP")
    with pytest.raises(BridgeError, match="PRODUCTION_PUBLIC_GENUINE_REQUIRED"):
        ProductionPublicFacade(private_state).latest_cards()


@pytest.mark.parametrize("config_key", ["advisory", "event_advisory", "advisory_v3"])
@pytest.mark.parametrize("auto_enabled", [False, True])
def test_v3_enabled_route_assembles_without_provider_call(private_state, interaction, monkeypatch, auto_enabled, config_key):  # noqa: F811
    from pathlib import Path

    from quant_agent_bridge.advisory_v3 import TIER_LIMITS
    runner, _, _, cfg, path, creds, workspace = production_fixture(private_state, interaction, monkeypatch)
    import run_feishu_gateway as prod
    env = cfg["environments"]["production"]
    skill = Path(__file__).resolve().parents[2] / "packages/quant_agent_bridge/hermes_assets/skills/quant-advisory"
    env[config_key] = {"enabled":True,"provider":"fixture","fast_model":"local-test-fast",
                       "deep_model":"local-test-strong","v3":{"skill_directory":str(skill),"daily_call_cap":4,
                       "cooldown_seconds":900,
                       "auto":{"enabled":auto_enabled,"poll_interval_seconds":15,"periodic_enabled":True,"material_enabled":True},
                       "tiers":{k:dict(zip(("input_tokens","output_tokens","timeout_ms"),v))
                                for k,v in TIER_LIMITS.items()}}}
    path.write_bytes(json_bytes(cfg))
    constructed = []
    def build(credentials, provider, *, skill_directory):
        constructed.append((provider,skill_directory))
        return lambda *a,**kw: pytest.fail("unexpected provider invocation")
    monkeypatch.setattr(prod, "hermes_v3_backend", build)
    def serve(socket, router, *, workspace_tick):
        cl = router._gateways["production"].client05
        assert cl.v3_backend is not None and cl.candidate_backend is None and cl.market_backend is None
        assert cl.ledger == workspace / "client05_reviews_v3.sqlite"
        assert cl.policy.daily_call_cap == 4
        assert cl.policy.symbol_cooldown_seconds == 900
        assert cl.v3_auto_config["enabled"] is auto_enabled
        assert cl.v3_limits == TIER_LIMITS
        assert cl.update_transport is None
    monkeypatch.setattr(runner,"serve",serve)
    assert runner.main(["--profile", "production", "--transport", "ipc", "--config",str(path),"--socket",str(workspace/"socket"),
                        "--credentials-dir",str(creds)]) == 0
    assert constructed == [("fixture",skill)]
    assert interaction.facade.public_history_path == workspace / "public_history_4h.json"


def test_history_refresher_rebuilds_injected_workspace_projection_after_restart(tmp_path, monkeypatch):
    import quant_agent_bridge.production_history as history

    class InlineThread:
        def __init__(self, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(history, "Thread", InlineThread)
    state = tmp_path / "operator-state"
    workspace = tmp_path / "workspace"
    state.mkdir(mode=0o700)
    workspace.mkdir(mode=0o700)
    target = workspace / "public_history_4h.json"
    cards = [{
        "card_id": "a" * 64,
        "evaluation_receipt": {
            "source_scan_id": 7,
            "source_publication_sha256": "b" * 64,
            "bar_cutoff_venue_ms": 1_735_689_600_000,
            "source_published_venue_ms": 1_735_689_601_000,
        },
    }]
    facade = SimpleNamespace(
        state=state,
        public_history_path=target,
        latest_cards=lambda: cards,
    )
    writes = []

    def project(state_arg, cards_arg, target_arg):
        writes.append((state_arg, tuple(card["card_id"] for card in cards_arg), target_arg))
        target_arg.write_text(f"projection-{len(writes)}", encoding="utf-8")
        return 1

    monkeypatch.setattr(history, "project_publication", project)
    first = history.HistoryRefresher(facade, authorized=lambda: True, min_interval=0)
    first.tick()
    assert target.read_text(encoding="utf-8") == "projection-1"
    assert writes == [(state, ("a" * 64,), target)]

    # Same process skips an already materialized publication.
    first.last_check = 0.0
    first.tick()
    assert len(writes) == 1

    # A fresh process has no in-memory watermark and reconstructs the projection
    # from the durable publication into the same injected Workspace path.
    restarted = history.HistoryRefresher(facade, authorized=lambda: True, min_interval=0)
    restarted.tick()
    assert target.read_text(encoding="utf-8") == "projection-2"
    assert len(writes) == 2 and writes[-1][2] == workspace / "public_history_4h.json"
