import json
import os
import ssl
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from loopback import running

from quant_agent_bridge import cli as bridge_cli
from quant_agent_bridge import feishu_sender
from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.facade import AgentFacade
from quant_agent_bridge.feishu_sender import FeishuConfig, FeishuSender
from quant_agent_bridge.outbox import DeliveryKey, Outbox
from quant_agent_bridge.v6_cards import render_guardian_alert_card
from quant_core.model import digest
from quant_core.position_guardian import PositionGuardian

APP_SECRET = "fixture-secret-only"
ACCESS_TOKEN = "t-fixture-token-only"
RECEIVER = "oc_fixture"


@contextmanager
def mock_feishu(certs, *, message_outcome=None):
    cert, key = certs
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get("Authorization"), body))
            if self.path == feishu_sender.TOKEN_PATH:
                outcome = {"code": 0, "tenant_access_token": ACCESS_TOKEN}
            else:
                outcome = {"code": 0, "data": {"message_id": "om_mock_123"}} if message_outcome is None else message_outcome
                if outcome == "disconnect":
                    self.close_connection = True
                    return
            response = json.dumps(outcome).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    with running(server):
        yield f"https://127.0.0.1:{server.server_address[1]}", calls


def config_file(state, mode=0o600, **overrides):
    data = {"app_id": "cli_fixture", "app_secret": APP_SECRET, "receive_id": RECEIVER, "receive_id_type": "chat_id"}
    data.update(overrides)
    path = state / "feishu.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream)
    return path


@pytest.fixture
def feishu_sender_tls(feishu_test_certs, monkeypatch):
    tls_context = feishu_sender.tls_context

    def trust_test_server():
        context = tls_context()
        assert context.minimum_version == ssl.TLSVersion.TLSv1_2
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        context.load_verify_locations(cafile=feishu_test_certs[0])
        return context

    monkeypatch.setattr(feishu_sender, "tls_context", trust_test_server)
    return feishu_test_certs


def test_config_requires_0600_and_redacts_secret(private_state):
    path = config_file(private_state, mode=0o644)
    with pytest.raises(BridgeError, match="^FEISHU_CONFIG_PERMISSIONS$"):
        FeishuConfig.load(path)
    path.chmod(0o600)
    config = FeishuConfig.load(path)
    assert config.app_secret == APP_SECRET and APP_SECRET not in repr(config)
    assert config.base_url == "https://open.feishu.cn"


@pytest.mark.parametrize("fields", [
    {"base_url": "http://127.0.0.1:1234"},
    {"base_url": "https://name:secret@127.0.0.1"},
    {"base_url": "https://127.0.0.1/messages"},
    {"receive_id_type": "union_id"},
])
def test_invalid_config_denied_without_echoing_values(private_state, fields):
    path = config_file(private_state, **fields)
    with pytest.raises(BridgeError, match="^FEISHU_CONFIG_INVALID$"):
        FeishuConfig.load(path)


def test_dry_run_neither_reads_config_nor_creates_outbox(private_state, write_card, monkeypatch):
    card = write_card()
    config_file(private_state, mode=0o644)

    def forbidden(*args, **kwargs):
        pytest.fail("dry-run reached the network client")

    monkeypatch.setattr(feishu_sender, "post_json", forbidden)
    result = FeishuSender(AgentFacade(private_state)).send(card["card_id"])
    assert result["status"] == "DRY_RUN" and result["card"]["header"]["template"] == "orange"
    assert not (private_state / "bridge_outbox.sqlite").exists()


def test_delivery_ack_is_idempotent_with_zero_calls_on_resend(private_state, write_card, feishu_sender_tls, capsys):
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    card_id = card["card_id"]
    with mock_feishu(feishu_sender_tls) as (url, calls):
        path = config_file(private_state, base_url=url)
        sender = FeishuSender(AgentFacade(private_state), config_path=path)
        assert sender.send(card_id, live_feishu=True) == {"status": "SENT", "card_id": card_id, "message_id": "om_mock_123"}
        result = FeishuSender(AgentFacade(private_state), config_path=path).send(card_id, live_feishu=True)
        assert result == {"status": "ALREADY_SENT", "card_id": card_id, "message_id": "om_mock_123"}

    assert len(calls) == 2
    assert calls[0] == (feishu_sender.TOKEN_PATH, None, {"app_id": "cli_fixture", "app_secret": APP_SECRET})
    target, authorization, payload = calls[1]
    assert target == "/open-apis/im/v1/messages?receive_id_type=chat_id"
    assert authorization == "Bearer " + ACCESS_TOKEN
    assert payload["msg_type"] == "interactive" and payload["receive_id"] == RECEIVER
    assert payload["uuid"] == DeliveryKey(card_id, RECEIVER, digest(card)).provider_uuid()
    assert len(payload["uuid"]) <= 50 and "GENUINE" in payload["content"]
    assert json.loads(payload["content"])["header"]["template"] == "grey"
    outbox = Outbox(private_state)
    with outbox._connection() as conn:
        assert conn.execute("SELECT state,message_id FROM delivery_events ORDER BY seq").fetchall() == [
            ("ATTEMPTED", None), ("PROVIDER_ACK", "om_mock_123"),
        ]
    assert stat.S_IMODE(outbox.path.stat().st_mode) == 0o600
    text = capsys.readouterr()
    for secret in (APP_SECRET, ACCESS_TOKEN):
        assert secret not in text.out + text.err
        assert secret.encode() not in outbox.path.read_bytes()


@pytest.fixture
def critical_guardian_alert():
    now = 1_735_689_720_000
    alerts = PositionGuardian(universe_symbols=("BTCUSDT",)).evaluate(
        now_ms=now, account=None, positions=(), open_orders=None,
    ).alerts
    alert, = (alert for alert in alerts if alert.severity == "CRITICAL")
    return alert, now


@pytest.mark.parametrize("receive_type,receive_id", [("open_id", "ou_fixture"), ("chat_id", "oc_placeholder_chat_id")])
def test_guardian_delivery_uses_bound_receiver_and_durable_identity(
    private_state, feishu_sender_tls, critical_guardian_alert, receive_type, receive_id,
):
    alert, now = critical_guardian_alert
    with mock_feishu(feishu_sender_tls) as (url, calls):
        path = config_file(private_state, base_url=url, receive_id_type=receive_type, receive_id=receive_id)
        binding = {"expected_receive_id": receive_id, "expected_config_sha256": sha256(path.read_bytes()).hexdigest(),
                       "authorized": lambda: True, "clock_ms": lambda: now}
        for expected in ("SENT", "ALREADY_SENT"):
            sender = FeishuSender(AgentFacade(private_state), config_path=path)
            assert sender.send_guardian_alert(alert, **binding) == {
                "alert_id": alert.alert_id, "status": expected, "delivery_status": "SENT",
            }
    assert len(calls) == 2
    target, authorization, payload = calls[1]
    assert target == f"/open-apis/im/v1/messages?receive_id_type={receive_type}"
    assert authorization == "Bearer " + ACCESS_TOKEN
    assert payload["receive_id"] == receive_id
    rendered = render_guardian_alert_card(alert, include_private_levels=False)
    key = DeliveryKey(alert.alert_id, receive_id, digest(rendered))
    assert payload["uuid"] == key.provider_uuid()
    assert Outbox(private_state).delivery_state(key) == "SENT"


@pytest.mark.parametrize("receive_type,expected_id,config_pin,error", [
    ("chat_id", "ou_other_fixture", True, "FEISHU_DESTINATION_MISMATCH"),
    ("chat_id", "oc_placeholder_chat_id", False, "FEISHU_CONFIG_BINDING_CHANGED"),
    ("user_id", "oc_placeholder_chat_id", True, "FEISHU_DESTINATION_MISMATCH"),
])
def test_guardian_rejects_mismatched_or_unbound_destinations(
    private_state, critical_guardian_alert, receive_type, expected_id, config_pin, error, monkeypatch,
):
    alert, now = critical_guardian_alert
    path = config_file(private_state, receive_id_type=receive_type, receive_id="oc_placeholder_chat_id")
    pin = sha256(path.read_bytes()).hexdigest() if config_pin else "0" * 64

    def forbidden(*args, **kwargs):
        pytest.fail("rejected Guardian destination must not perform a network request")

    monkeypatch.setattr(feishu_sender, "post_json", forbidden)
    sender = FeishuSender(AgentFacade(private_state), config_path=path)
    with pytest.raises(BridgeError, match=error):
        sender.send_guardian_alert(alert, expected_receive_id=expected_id, expected_config_sha256=pin,
                                   authorized=lambda: True, clock_ms=lambda: now)
    assert not (private_state / "bridge_outbox.sqlite").exists()


@pytest.mark.parametrize("outcome", [
    "disconnect",
    {"code": 0, "data": {"message_id": ACCESS_TOKEN}},
    {"code": 42, "msg": APP_SECRET + ACCESS_TOKEN},
], ids=["lost-response", "echoed-secret", "api-rejected"])
def test_message_post_is_never_retried(private_state, write_card, feishu_sender_tls, outcome, capsys):
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    expected = "FAILED" if isinstance(outcome, dict) and outcome["code"] else "UNKNOWN_DELIVERY"
    with mock_feishu(feishu_sender_tls, message_outcome=outcome) as (url, calls):
        config_file(private_state, base_url=url)
        sender = FeishuSender(AgentFacade(private_state))
        for _ in range(2):
            status = sender.send(card["card_id"], live_feishu=True)
            receipt = {"status": expected, "card_id": card["card_id"]}
            if expected == "UNKNOWN_DELIVERY":
                receipt |= {"delivery_status": "NOT_SENT", "confirmation_status": "AMBIGUOUS"}
            assert status == receipt
    assert len(calls) == 2
    captured = capsys.readouterr()
    outbox = Outbox(private_state)
    for secret in (APP_SECRET, ACCESS_TOKEN):
        assert secret not in captured.out + captured.err
        assert secret.encode() not in outbox.path.read_bytes()


def test_invalid_server_ca_blocks_attempt_before_message(private_state, write_card, feishu_test_certs):
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    with mock_feishu(feishu_test_certs) as (url, calls):
        config_file(private_state, base_url=url)
        with pytest.raises(BridgeError, match="^FEISHU_TOKEN_FAILED$"):
            FeishuSender(AgentFacade(private_state)).send(card["card_id"], live_feishu=True)
        assert calls == []
    with Outbox(private_state)._connection() as conn:
        assert conn.execute("SELECT count(*) FROM delivery_events").fetchone() == (0,)


@pytest.mark.parametrize("case", ["synthetic", "superseded", "expired", "missing-expiry", "blocked"])
def test_live_gate_rejects_unqualified_card_before_network(private_state, write_card, feishu_sender_tls, case):
    lane = "SYNTHETIC_QA_ONLY" if case == "synthetic" else "PERSONAL_PUBLIC_MARKET_GENUINE"
    stamp = time.time_ns() // 1_000_000 - 60_000
    episode = None
    if case == "expired":
        episode = {"episode_id": "ep-expired", "group_id": "old", "symbol": "BTCUSDT", "expires_at_ms": stamp + 1}
    status = {"expired": "WATCH", "missing-expiry": "EXECUTABLE", "blocked": "SOURCE_BLOCKED"}.get(case, "NO_SETUP")
    card = write_card(stamp=stamp, status=status, lane=lane, episode=episode)
    if case == "superseded":
        write_card(stamp=stamp + 1, status=status, lane=lane)
    code = {"synthetic": "SYNTHETIC_FEISHU_FORBIDDEN", "superseded": "STALE_CARD", "expired": "EXPIRED",
            "missing-expiry": "EXPIRY_UNKNOWN", "blocked": "SOURCE_BLOCKED"}[case]
    with mock_feishu(feishu_sender_tls) as (url, calls):
        config_file(private_state, base_url=url)
        with pytest.raises(BridgeError, match=f"^{code}$"):
            FeishuSender(AgentFacade(private_state)).send(card["card_id"], live_feishu=True)
        assert calls == []


def test_atomic_claim_fences_second_writer_and_crash_resume(private_state):
    outbox = Outbox(private_state)
    key = DeliveryKey("card1", "recipient", "a" * 64)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(outbox.claim, [key, key]))
    assert results.count(None) == 1
    pending = {"status": "UNKNOWN_DELIVERY", "card_id": "card1",
               "delivery_status": "NOT_SENT", "confirmation_status": "AMBIGUOUS"}
    assert pending in results
    reopened = Outbox(private_state)
    assert reopened.prior_result(key) == reopened.claim(key) == pending
    changed_card = DeliveryKey(key.card_id, key.receive_id, "b" * 64)
    assert reopened.claim(changed_card) is None


def test_sender_rechecks_core_after_fetching_token(private_state, write_card, feishu_sender_tls, monkeypatch):
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    real_post = feishu_sender.post_json

    def supersede_after_token(host, port, ctx, path, data, **kwargs):
        assert path == feishu_sender.TOKEN_PATH
        result = real_post(host, port, ctx, path, data, **kwargs)
        write_card(stamp=card["evaluated_ms"] + 1, status="SOURCE_BLOCKED", lane=card["evidence"])
        return result

    monkeypatch.setattr(feishu_sender, "post_json", supersede_after_token)
    with mock_feishu(feishu_sender_tls) as (url, calls):
        config_file(private_state, base_url=url)
        with pytest.raises(BridgeError, match="^STALE_CARD$"):
            FeishuSender(AgentFacade(private_state)).send(card["card_id"], live_feishu=True)
        assert [path for path, _, _ in calls] == [feishu_sender.TOKEN_PATH]
    with Outbox(private_state)._connection() as conn:
        assert conn.execute("SELECT count(*) FROM delivery_events").fetchone() == (0,)


def test_expected_receive_id_matching_proceeds(private_state, write_card, feishu_sender_tls):
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    with mock_feishu(feishu_sender_tls) as (url, calls):
        config_file(private_state, base_url=url)
        result = FeishuSender(AgentFacade(private_state)).send(
            card["card_id"], live_feishu=True, expected_receive_id=RECEIVER
        )
        assert result == {"status": "SENT", "card_id": card["card_id"], "message_id": "om_mock_123"}
    assert len(calls) == 2


@pytest.mark.parametrize("bad_expected", ["oc_other_destination", "", "bad destination", "ou_12345"])
def test_expected_receive_id_mismatch_blocks_before_outbox_or_network(
    private_state, write_card, feishu_sender_tls, bad_expected, capsys
):
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    with mock_feishu(feishu_sender_tls) as (url, calls):
        config_file(private_state, base_url=url)
        with pytest.raises(BridgeError, match="^FEISHU_DESTINATION_MISMATCH$"):
            FeishuSender(AgentFacade(private_state)).send(
                card["card_id"], live_feishu=True, expected_receive_id=bad_expected
            )
        assert calls == []
    assert not (private_state / "bridge_outbox.sqlite").exists()
    captured = capsys.readouterr()
    assert APP_SECRET not in captured.out + captured.err
    assert RECEIVER not in captured.out + captured.err


def test_expected_receive_id_requires_live_feishu(private_state, write_card):
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    with pytest.raises(BridgeError, match="^FEISHU_DESTINATION_REQUIRES_LIVE_FLAG$"):
        FeishuSender(AgentFacade(private_state)).send(
            card["card_id"], live_feishu=False, expected_receive_id=RECEIVER
        )
    assert not (private_state / "bridge_outbox.sqlite").exists()


def test_cli_send_expected_receive_id_contract(private_state, write_card, feishu_sender_tls, capsys):
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    card_id = card["card_id"]

    rc_dry = bridge_cli.main([
        "send", "--state", str(private_state), "--card-id", card_id, "--expected-receive-id", RECEIVER
    ])
    assert rc_dry == 2
    io_dry = capsys.readouterr()
    assert json.loads(io_dry.err) == {"error": "FEISHU_DESTINATION_REQUIRES_LIVE_FLAG"}

    with mock_feishu(feishu_sender_tls) as (url, calls):
        config_file(private_state, base_url=url)

        rc_bad = bridge_cli.main([
            "send", "--state", str(private_state), "--card-id", card_id,
            "--live-feishu", "--expected-receive-id", "oc_wrong_channel",
        ])
        assert rc_bad == 2
        io_bad = capsys.readouterr()
        assert json.loads(io_bad.err) == {"error": "FEISHU_DESTINATION_MISMATCH"}
        assert APP_SECRET not in io_bad.out + io_bad.err
        assert RECEIVER not in io_bad.out + io_bad.err
        assert calls == []
        assert not (private_state / "bridge_outbox.sqlite").exists()

        rc_ok = bridge_cli.main([
            "send", "--state", str(private_state), "--card-id", card_id,
            "--live-feishu", "--expected-receive-id", RECEIVER,
        ])
        assert rc_ok == 0
        io_ok = capsys.readouterr()
        assert json.loads(io_ok.out) == {
            "card_id": card_id, "message_id": "om_mock_123", "status": "SENT"
        }
        assert len(calls) == 2

        # Existing callers without --expected-receive-id remain backward-compatible.
        rc_compat = bridge_cli.main([
            "send", "--state", str(private_state), "--card-id", card_id, "--live-feishu"
        ])
        assert rc_compat == 0
        io_compat = capsys.readouterr()
        assert json.loads(io_compat.out) == {
            "card_id": card_id, "message_id": "om_mock_123", "status": "ALREADY_SENT"
        }
        assert len(calls) == 2


def test_delivery_invariance_outbox_uuid_and_secret_redaction_with_ux_cards(
    private_state, write_card, feishu_sender_tls, capsys
):
    stamp = time.time_ns() // 1_000_000 - 60_000
    episode = {
        "episode_id": "ep-ux-watch",
        "group_id": "grp-ux-watch",
        "symbol": "BTCUSDT",
        "expires_at_ms": stamp + 600_000,
    }
    card = write_card(
        status="WATCH", lane="PERSONAL_PUBLIC_MARKET_GENUINE", stamp=stamp, episode=episode
    )
    card_id = card["card_id"]
    expected_uuid = DeliveryKey(card_id, RECEIVER, digest(card)).provider_uuid()
    with mock_feishu(feishu_sender_tls) as (url, calls):
        path = config_file(private_state, base_url=url)
        sender = FeishuSender(AgentFacade(private_state), config_path=path)
        first = sender.send(card_id, live_feishu=True, expected_receive_id=RECEIVER)
        second = sender.send(card_id, live_feishu=True, expected_receive_id=RECEIVER)
        assert first == {"status": "SENT", "card_id": card_id, "message_id": "om_mock_123"}
        assert second == {"status": "ALREADY_SENT", "card_id": card_id, "message_id": "om_mock_123"}

    assert len(calls) == 2
    _, _, payload = calls[1]
    assert payload["uuid"] == expected_uuid
    rendered = json.loads(payload["content"])
    from quant_agent_bridge.v6_cards import render_opportunity
    from quant_agent_bridge.v6_opportunity_view import build_unified_opportunity_view

    assert rendered == render_opportunity(build_unified_opportunity_view(card), card)
    assert rendered["header"]["title"]["content"] == "BTCUSDT"
    assert '"behaviors"' not in payload["content"]
    text_blob = payload["content"]
    assert card_id in text_blob
    captured = capsys.readouterr()
    for secret in (APP_SECRET, ACCESS_TOKEN):
        assert secret not in captured.out + captured.err
        assert secret not in text_blob


def test_card_update_outbox_is_isolated_from_delivery_outbox_and_default_off(private_state):
    from quant_agent_bridge.outbox import CardUpdateKey, CardUpdateOutbox

    delivery_box = Outbox(private_state)
    update_box = delivery_box.card_updates()
    assert isinstance(update_box, CardUpdateOutbox)
    assert update_box.path != delivery_box.path
    assert stat.S_IMODE(update_box.path.stat().st_mode) == 0o600

    key_r1 = CardUpdateKey(
        original_message_id="om_mock_123",
        receive_id=RECEIVER,
        episode_id="ep-1",
        candidate_id="cand-1",
        source_publication_sha256="a" * 64,
        revision=1,
        lifecycle_status="WATCH",
        payload_digest="b" * 64,
    )
    assert update_box.claim(key_r1) is None
    assert update_box.finish(key_r1, "PROVIDER_ACK")["status"] == "UPDATED"
    assert update_box.claim(key_r1)["status"] == "ALREADY_UPDATED"
    # Stale revision or conflicting payload rejected
    conflict = CardUpdateKey(
        original_message_id="om_mock_123",
        receive_id=RECEIVER,
        episode_id="ep-1",
        candidate_id="cand-1",
        source_publication_sha256="a" * 64,
        revision=1,
        lifecycle_status="WATCH",
        payload_digest="c" * 64,
    )
    with pytest.raises(BridgeError, match="^CARD_UPDATE_REVISION_CONFLICT$"):
        update_box.claim(conflict)
    # Delivery outbox remains completely untouched
    with delivery_box._connection() as conn:
        assert conn.execute("SELECT count(*) FROM delivery_events").fetchone() == (0,)
