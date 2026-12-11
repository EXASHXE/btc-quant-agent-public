"""Run the CLI's real collector, journal, snapshot publisher, reader and sender offline."""

import json
from datetime import UTC

import pytest

from quant_agent_bridge import cli as bridge_cli
from quant_agent_bridge import feishu_sender
from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.facade import AgentFacade
from quant_core import cli
from quant_core.radar_runtime import radar_state_path


def test_opt_in_admits_fixture_and_delivers_only_to_dry_run(private_state, capsys):
    assert cli.main(["scan", "--state", str(private_state)]) == 0
    legacy = json.loads(capsys.readouterr().out)
    assert legacy["cards"] == 0 and "radar_v2" not in legacy
    assert not radar_state_path(private_state).exists()

    assert cli.main(["scan", "--radar-v2", "--state", str(private_state)]) == 0
    scan = json.loads(capsys.readouterr().out)
    assert scan["attempts"] == 39 and scan["total_weight"] == 57 and scan["retry"] == 0
    assert scan["radar_v2"]["scan"] == "PUBLISHED"
    for item in scan["radar_v2"]["cards"]:
        assert item["cache"] == "INGESTED", item
        assert item["context"] in {"PARTIAL", "UNAVAILABLE"}
        assert item["generation"] > 0
    card_id = scan["card_ids"][0]
    assert bridge_cli.main(["send", "--state", str(private_state), "--card-id", card_id, "--radar-v2"]) == 0
    delivery = json.loads(capsys.readouterr().out)
    assert delivery["status"] == "DRY_RUN"
    assert delivery["radar_v2"]["render"] == "V2"
    assert "模拟行情" in json.dumps(delivery, ensure_ascii=False)
    assert not (private_state / "bridge_outbox.sqlite").exists()


def test_mock_delivery_degraded_binding_and_format_independent_dedup(private_state, write_card, monkeypatch):
    stamp = 1_735_689_720_000
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE", stamp=stamp)
    monkeypatch.setattr(feishu_sender.time, "time_ns", lambda: stamp * 1_000_000)
    config = private_state / "feishu.json"
    config.write_text(json.dumps({"app_id": "fixture_app", "app_secret": "fixture-secret",
                                  "receive_id": "qa-room", "receive_id_type": "chat_id"}))
    config.chmod(0o600)
    posts = []

    def post(*args, **kwargs):
        posts.append(args[3])
        if args[3] == feishu_sender.TOKEN_PATH:
            return 200, {"code": 0, "tenant_access_token": "fixture-token"}
        rendered = json.loads(args[4]["content"])
        assert rendered["schema"] == "2.0"
        assert rendered["header"]["title"]["content"] == card["symbol"]
        return None, {}

    monkeypatch.setattr(feishu_sender, "post_json", post)
    monkeypatch.setattr(feishu_sender, "tls_context", lambda: None)
    sender = feishu_sender.FeishuSender(AgentFacade(private_state))
    with pytest.raises(BridgeError, match="DESTINATION_MISMATCH"):
        sender.send(card["card_id"], live_feishu=True, radar_v2=True, expected_receive_id="other")
    assert not posts
    result = sender.send(card["card_id"], live_feishu=True, radar_v2=True, expected_receive_id="qa-room")
    assert result["status"] == "UNKNOWN_DELIVERY"
    assert result["radar_v2"]["render"] == "V2_DEGRADED"
    assert result["radar_v2"]["context"] in {"CONTEXT_ABSENT", "SOURCE_UNAVAILABLE"}
    assert sender.send(card["card_id"], live_feishu=True)["status"] == "UNKNOWN_DELIVERY"
    assert len(posts) == 2


def test_live_entrypoints_with_injected_transport_and_mock_provider(private_state, capsys, monkeypatch):
    """Exercise the genuine contract shape with injected fixtures in temporary storage only."""
    from dataclasses import replace
    from hashlib import sha256

    from quant_core.fixtures import FixtureClock, FixtureTransport
    from quant_transport.budget import BudgetLedger
    from quant_transport.scope import SYSTEM_CA
    from quant_transport.transport_v3 import PROFILE, Reply

    tick = 1_735_689_600_000
    clock = FixtureClock(tick + 16_000)
    raw = b"{}"
    config_path = private_state / "config.json"
    config_path.write_bytes(raw)
    config_path.chmod(0o600)
    scope = cli.offline_scope("S3_PLAN_A", clock)
    scope = replace(scope, ca_bundle_sha256=SYSTEM_CA,
                    sha256=sha256(raw + b"\0" + scope.run_id.encode()).hexdigest())

    class SimulatedWire(FixtureTransport):
        def send(self, spend, deadline):
            spend.ledger.begin_wire(spend, scope)
            response = super().send(spend, deadline)
            return Reply(response.status, response.headers, response.body, {
                "profile": PROFILE, "mode": "DIRECT", "verification": "CERT_REQUIRED_AND_HOSTNAME",
                "sni": "fapi.binance.com", "ca_bundle_sha256": SYSTEM_CA, "tls_version": "TLSv1.3",
                "certificate_sha256": "1" * 64, "peer": "13.226.1.1", "peer_port": 443, "connect_target": None,
            })

    monkeypatch.setattr(cli, "state_path", lambda *_: private_state)
    monkeypatch.setattr(cli, "SystemClock", lambda: clock)
    monkeypatch.setattr(cli, "BudgetLedger", lambda path: BudgetLedger(path, clock=clock, boot="mock-wire"))
    monkeypatch.setattr(cli, "personal_scope", lambda *_: scope)
    monkeypatch.setattr(cli, "confirm_personal", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "TransportV3", lambda _: SimulatedWire(clock))
    assert cli.main(["scan", "--live", "--stage", "S3_PLAN_A", "--yes", "--radar-v2",
                     "--radar-tick-ms", str(tick), "--radar-config-sha256", sha256(raw).hexdigest()]) == 0
    scan = json.loads(capsys.readouterr().out)
    assert (scan["attempts"], scan["total_weight"], scan["retry"]) == (39, 57, 0)
    assert len(scan["radar_v2"]["cards"]) == 3
    card_id = scan["card_ids"][0]
    radar = scan["radar_v2"]["cards"][0]
    assert radar["cache"] == "INGESTED" and radar["context"] == "PARTIAL", radar
    monkeypatch.setattr(feishu_sender.time, "time_ns", lambda: (scan["as_of_ms"] + 2000) * 1_000_000)
    cfg = private_state / "feishu.json"
    cfg.write_text(json.dumps({"app_id": "mockapp", "app_secret": "mock-credential",
                               "receive_id": "test-room", "receive_id_type": "chat_id"}))
    cfg.chmod(0o600)
    posts = []

    def post(_host, _port, _context, route, data, **_):
        posts.append(route)
        if route == feishu_sender.TOKEN_PATH:
            return 200, {"code": 0, "tenant_access_token": "mock-token"}
        rendered = json.loads(data["content"])
        assert rendered["schema"] == "2.0"
        assert rendered["header"]["title"]["content"] == AgentFacade(private_state).card_detail(card_id)["symbol"]
        assert data["receive_id"] == "test-room"
        return 200, {"code": 0, "data": {"message_id": "mock-message"}}

    monkeypatch.setattr(feishu_sender, "post_json", post)
    monkeypatch.setattr(feishu_sender, "tls_context", lambda: None)
    send = ["send", "--state", str(private_state), "--card-id", card_id,
            "--live-feishu", "--expected-receive-id", "test-room"]
    assert bridge_cli.main(send + ["--radar-v2", "--expected-feishu-config-sha256", sha256(cfg.read_bytes()).hexdigest()]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "SENT" and result["radar_v2"]["render"] == "V2"
    assert bridge_cli.main(send) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ALREADY_SENT"
    assert len(posts) == 2


@pytest.fixture
def field_fixture(private_state, tmp_path, monkeypatch):
    import importlib.util
    import os
    import sys
    from datetime import datetime
    from hashlib import sha256
    from pathlib import Path
    from subprocess import CompletedProcess

    from quant_transport.scope import default_personal_config

    repo = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("manual_radar_fixture", repo / "infrastructure/s6-radar/run_radar.py")
    dispatch = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, dispatch)
    spec.loader.exec_module(dispatch)
    config = private_state / "config.json"
    config.write_text(json.dumps(default_personal_config() | {"transport_profile": {"mode": "DIRECT", "proxy_uri": None}}))
    config.chmod(0o600)
    feishu = private_state / "feishu.json"
    feishu.write_text(json.dumps({"app_id": "fixture_app", "app_secret": "fixture-private-value",
                                  "receive_id": "fixture-room", "receive_id_type": "chat_id"}))
    feishu.chmod(0o600)
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}")
    approval = tmp_path / "field.json"
    data = {
        "schema": "QUANT_S5_V2_FIELD_ONE_SHOT_V1", "approval_id": "a" * 64,
        "tick_utc": "2025-01-01T00:00:00Z", "valid_from_utc": "2025-01-01T00:00:12Z",
        "valid_until_utc": "2025-01-01T00:05:00Z", "approved_destination": "fixture-room",
        "config_sha256": sha256(config.read_bytes()).hexdigest(), "feishu_config_sha256": sha256(feishu.read_bytes()).hexdigest(),
        "release_manifest_sha256": sha256(manifest.read_bytes()).hexdigest(), "max_gets": 39, "max_weight": 57, "retry": 0,
        "demonstrate_no_setup": True, "enqueue_analysis": False, "revoked": False,
        "unit_states": dict.fromkeys(dispatch.FIELD_UNITS, "ABSENT"),
    }

    def save(**changes):
        approval.write_text(json.dumps(data | changes))
        approval.chmod(0o600)
    save()

    def unit_runner(argv, *, bad=None):
        assert argv[0:2] == ["systemctl", "show"]
        units = []
        for unit in dispatch.FIELD_UNITS:
            fields = {"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead",
                      "UnitFileState": "", "Job": "", "NeedDaemonReload": "no", "Id": unit}
            if unit == "quant-s6-radar.timer":
                fields.update(bad or {})
            units.append("\n".join(f"{key}={value}" for key, value in fields.items()))
        return CompletedProcess(argv, 0, "\n\n".join(units), "")

    return dispatch, save, {
        "systemd_runner": unit_runner, "state_dir": private_state, "approval_path": approval,
        "release_manifest_path": manifest, "expected_uid": os.geteuid(), "release_verifier": lambda *args: None,
        "now": datetime(2025, 1, 1, 0, 0, 35, tzinfo=UTC),
    }


@pytest.mark.parametrize("case", ["missing", "expired", "wrong_pin", "wrong_room", "active", "enabled", "budget", "wrong_tick"])
def test_manual_field_refuses_before_dispatch(field_fixture, case):
    from datetime import timedelta
    dispatch, save, params = field_fixture

    def call(*args):
        pytest.fail("unauthorized market dispatch")
    if case == "missing":
        params["approval_path"].unlink()
        error, message = OSError, None
    elif case == "expired":
        save(valid_until_utc="2025-01-01T00:00:30Z")
        error, message = dispatch.ApprovalError, "TIME_INVALID"
    elif case == "wrong_pin":
        save(release_manifest_sha256="b" * 64)
        error, message = dispatch.ApprovalError, "PIN_DRIFT"
    elif case == "wrong_room":
        save(approved_destination="different-room")
        error, message = dispatch.ApprovalError, "DESTINATION_BINDING_CHANGED"
    elif case == "budget":
        save(max_weight=53)
        assert dispatch.run_field(**params, call=call)["scan"] == "FIELD_BUDGET_BLOCKED"
        return
    elif case == "wrong_tick":
        params["now"] += timedelta(seconds=11)
        error, message = dispatch.ApprovalError, "TICK_WINDOW_CLOSED"
    else:
        original = params["systemd_runner"]
        change = ({"ActiveState": "active"} if case == "active"
                  else {"LoadState": "loaded", "UnitFileState": "enabled"})
        params["systemd_runner"] = lambda argv: original(argv, bad=change)
        error, message = dispatch.ApprovalError, "FIELD_SYSTEMD"
    with pytest.raises(error, match=message):
        dispatch.run_field(**params, call=call)


@pytest.mark.parametrize("effect", ["sent", "unknown", "no_demo", "no_data"])
def test_manual_field_actual_entrypoints_and_one_shot(field_fixture, monkeypatch, capsys, effect):
    from dataclasses import replace
    from hashlib import sha256

    from quant_core.fixtures import FixtureClock, FixtureTransport
    from quant_transport.budget import BudgetLedger
    from quant_transport.scope import SYSTEM_CA
    from quant_transport.transport_v3 import PROFILE, Reply

    dispatch, save, params = field_fixture
    state = params["state_dir"]
    tick = 1_735_689_600_000
    clock = FixtureClock(tick + 16_000)
    config = (state / "config.json").read_bytes()
    scope = cli.offline_scope("S3_PLAN_A", clock)
    scope = replace(scope, ca_bundle_sha256=SYSTEM_CA,
                    sha256=sha256(config + b"\0" + scope.run_id.encode()).hexdigest())
    gets, posts = [], []

    class Wire(FixtureTransport):
        def send(self, spend, deadline):
            gets.append(spend.request.route)
            spend.ledger.begin_wire(spend, scope)
            response = super().send(spend, deadline)
            return Reply(response.status, response.headers, response.body, {
                "profile": PROFILE, "mode": "DIRECT", "verification": "CERT_REQUIRED_AND_HOSTNAME",
                "sni": "fapi.binance.com", "ca_bundle_sha256": SYSTEM_CA, "tls_version": "TLSv1.3",
                "certificate_sha256": "1" * 64, "peer": "13.226.1.1", "peer_port": 443, "connect_target": None,
            })

    monkeypatch.setattr(cli, "state_path", lambda *_: state)
    monkeypatch.setattr(cli, "SystemClock", lambda: clock)
    monkeypatch.setattr(cli, "BudgetLedger", lambda path: BudgetLedger(path, clock=clock, boot="mock-field"))
    monkeypatch.setattr(cli, "personal_scope", lambda *_: scope)
    monkeypatch.setattr(cli, "confirm_personal", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "TransportV3", lambda _: Wire(clock))
    monkeypatch.setattr(feishu_sender.time, "time_ns", lambda: (tick + 35_000) * 1_000_000)
    if effect == "no_demo":
        save(demonstrate_no_setup=False)
    if effect == "no_data":
        read = cli.CausalAdapter._market

        def unavailable(adapter, *args, **kwargs):
            return replace(read(adapter, *args, **kwargs), warm=False)

        monkeypatch.setattr(cli.CausalAdapter, "_market", unavailable)

    def post(_host, _port, _context, route, data, **_):
        if route == feishu_sender.TOKEN_PATH:
            return 200, {"code": 0, "tenant_access_token": "mock-token"}
        posts.append(data["receive_id"])
        return (None, {}) if effect == "unknown" else (200, {"code": 0, "data": {"message_id": "mock-message"}})

    monkeypatch.setattr(feishu_sender, "post_json", post)
    monkeypatch.setattr(feishu_sender, "tls_context", lambda: None)

    def call(command, *args):
        tool = cli if command == "quant" else bridge_cli
        assert tool.main(list(args)) == 0, capsys.readouterr().err
        return json.loads(capsys.readouterr().out)

    monkeypatch.setattr(dispatch, "run_field", lambda: dispatch._run_v2(field=True, **params, call=call))
    assert dispatch.main(["--manual-v2-field"]) == (effect == "unknown")
    result = json.loads(capsys.readouterr().out)
    assert result["scan"] == "PUBLISHED" and result["purpose"] == "BOUNDED_FIELD_EVIDENCE"
    assert result["attempts"] == len(gets) == 39 and result["reservation"]["retry"] == 0
    assert result["analysis"] == "NOT_AUTHORIZED"
    if effect == "unknown":
        assert [entry["state"] for entry in result["delivery"]] == ["UNKNOWN_DELIVERY", "NOT_ATTEMPTED", "NOT_ATTEMPTED"]
        assert len(posts) == 1
    elif effect == "sent":
        assert len(posts) == 3
        assert all(entry["state"] == "SENT" and "FIELD_DEMONSTRATION" in entry["events"] for entry in result["delivery"])
    else:
        assert not result["delivery"] and not posts
    if effect == "no_data":
        assert result["decision"] == "SUPPRESSED_NO_QUALIFIED_DATA"
    assert dispatch.main(["--manual-v2-field"]) == 1
    assert json.loads(capsys.readouterr().out)["scan"] == "FIELD_APPROVAL_CONSUMED"
    assert len(gets) == 39
