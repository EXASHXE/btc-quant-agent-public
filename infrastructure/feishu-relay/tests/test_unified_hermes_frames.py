"""Offline behavioral tests running pinned Hermes and SDK source, without starting either."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

lark = pytest.importorskip("lark_oapi")
pytest.importorskip("plugins.platforms.feishu")
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger
from lark_oapi.ws.client import Client
from lark_oapi.ws.const import (
    HEADER_MESSAGE_ID,
    HEADER_SEQ,
    HEADER_SUM,
    HEADER_TRACE_ID,
    HEADER_TYPE,
)
from lark_oapi.ws.enum import FrameType, MessageType
from lark_oapi.ws.pb.pbbp2_pb2 import Frame
from plugins.platforms.feishu import adapter as hermes
from plugins.platforms.feishu import feishu_unified_ipc as hermes_ipc

from quant_agent_bridge.feishu_environment import FeishuEnvironmentRouter
from quant_agent_bridge.feishu_unified_ingress import local_listener, serve_connection
from quant_agent_bridge.feishu_unified_ipc import EXPIRY, SOCKET_VARIABLE, json_bytes, send_packet

pytest_plugins = ("test_v6_unified_feishu_ingress",)

APP = "cli_u1_test"
CHAT = "oc_u1_test"
OWNER = "ou_u1_test"
STAMP = 1_800_000_000_000
CARD = {
    "card_format": "CLIENT05_SOL_V52", "quant_environment": "sandbox", "surface": "overview",
    "snapshot": "a" * 64, "revision": 1, "action": "center", "action_id": "b" * 64,
}


@pytest.fixture
def adapter(monkeypatch):
    stage = Path(os.environ["QUANT_U1_FIXTURES"]).resolve()
    assert Path(hermes.__file__).is_relative_to(stage / "hermes")
    assert Path(inspect.getfile(Client)).is_relative_to(stage / "sdk")
    assert lark.VERSION == "1.7.5" and hermes._load_lark_oapi()
    assert hermes.FeishuWSClient is Client
    monkeypatch.delenv(SOCKET_VARIABLE, raising=False)
    adapter = hermes.FeishuAdapter.__new__(hermes.FeishuAdapter)
    adapter._encrypt_key = ""
    adapter._verification_token = ""
    adapter._app_id = APP
    adapter._connection_mode = "websocket"
    adapter._loop = Mock(is_closed=Mock(return_value=False))
    adapter._admins = set()
    adapter._allowed_group_users = {OWNER}
    adapter._get_cached_sender_name = lambda _: "Test Owner"
    adapter._init_choice_card_state()
    adapter.config = SimpleNamespace(extra={})
    adapter._approval_state = {}
    adapter._update_prompt_state = {}
    scheduled = []

    def schedule(_loop, coroutine):
        scheduled.append(coroutine)
        return True

    adapter._submit_on_loop = Mock(side_effect=schedule)
    adapter._test_scheduled = scheduled
    yield adapter
    for coroutine in scheduled:
        coroutine.close()


def callback(value=None, *, sender=OWNER, chat=CHAT, app=APP, **action):
    return {
        "schema": "2.0",
        "header": {
            "event_type": "card.action.trigger", "event_id": "evt_u1_sdk_frame",
            "create_time": str(STAMP), "app_id": app, "token": "not-forwarded-header",
        },
        "event": {
            "token": "not-forwarded-event",
            "operator": {"open_id": sender, "user_id": "not-forwarded-user"},
            "context": {"open_chat_id": chat, "open_message_id": "om_u1_test"},
            "action": {"value": value, **action},
        },
    }


def dispatch(adapter, payload, frame_type=MessageType.EVENT):
    return asyncio.run(_dispatch(adapter, payload, frame_type))


async def _dispatch(adapter, payload, frame_type):
    client = Client(APP, "synthetic", log_level=lark.LogLevel.ERROR,
                    event_handler=adapter._build_event_handler())
    client._write_message = AsyncMock()
    frame = Frame(SeqID=0, LogID=0, service=1, method=FrameType.DATA.value)
    for key, value in {
        HEADER_MESSAGE_ID: "synthetic-message", HEADER_TRACE_ID: "synthetic-trace",
        HEADER_SUM: "1", HEADER_SEQ: "0", HEADER_TYPE: frame_type.value,
    }.items():
        frame.headers.add(key=key, value=value)
    frame.payload = json_bytes(payload)
    await client._handle_message(frame.SerializeToString())
    client._write_message.assert_awaited_once()
    reply = Frame()
    reply.ParseFromString(client._write_message.await_args.args[0])
    response = json.loads(reply.payload)
    assert response["code"] == 200
    return json.loads(base64.b64decode(response["data"])) if "data" in response else None


@pytest.fixture
def socket_path(tmp_path):
    # Keep the pathname below AF_UNIX's 108-byte Linux limit.
    path = tmp_path / "u1.sock"
    assert len(os.fsencode(path)) < 108
    tmp_path.chmod(0o700)
    return path


def _accept_once(listener, router):
    listener.settimeout(3)
    with listener.accept()[0] as connection:
        serve_connection(connection, router)


@pytest.mark.parametrize("frame_type", [MessageType.EVENT, MessageType.CARD])
def test_quant_frames_route_once_to_ipc_without_generic_callback(
    adapter, monkeypatch, socket_path, frame_type
):
    monkeypatch.setenv(SOCKET_VARIABLE, str(socket_path))
    result = {"card": {"type": "raw", "data": {"schema": "2.0", "body": {"elements": []}}}}
    gateway = Mock()
    gateway.handle.return_value = result
    router = FeishuEnvironmentRouter(
        gateways={"sandbox": gateway}, gateway_keys={"sandbox": b"k" * 32},
        enabled={"sandbox": True}, clock_ms=lambda: STAMP,
    )
    with local_listener(socket_path) as listener, ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(_accept_once, listener, router)
        assert dispatch(adapter, callback(CARD), frame_type) == result
        task.result(timeout=3)
    gateway.handle.assert_called_once()
    body = gateway.handle.call_args.args[0]
    assert b"not-forwarded" not in body
    assert json.loads(body)["event"]["action"]["value"] == CARD
    adapter._submit_on_loop.assert_not_called()
    assert not socket_path.exists()


@pytest.mark.parametrize("value", [
    {"quant_environment": None, "hermes_action": "allow_once"},
    {"quant_env": "sandbox"},
    {"card_format": False},
    {"action_id": ""},
    {"surface": "overview", "snapshot": None},
    {"quant_pairing": "synthetic"},
    CARD,
])
def test_reserved_values_never_fall_back_when_endpoint_is_off(adapter, value):
    response = dispatch(adapter, callback(value), MessageType.CARD)
    assert response["toast"]["type"] == "error"
    adapter._submit_on_loop.assert_not_called()


@pytest.mark.parametrize(("value", "fields"), [
    (None, {"name": "quant:future"}),
    (None, {"form_value": {"quant_environment": "sandbox"}}),
    ({"hermes_action": "allow_once"}, {"tag": "quant_callback"}),
])
def test_partial_reservation_in_other_sdk_action_fields(adapter, value, fields):
    assert dispatch(adapter, callback(value, **fields))["toast"]["type"] == "error"
    adapter._submit_on_loop.assert_not_called()


def test_wrong_app_and_webhook_never_open_ipc(adapter, monkeypatch, socket_path):
    monkeypatch.setenv(SOCKET_VARIABLE, str(socket_path))
    try_request = Mock(side_effect=AssertionError("IPC must not run"))
    monkeypatch.setattr(hermes_ipc, "request", try_request)
    assert dispatch(adapter, callback(CARD, app="cli_wrong"))["toast"]["type"] == "error"
    adapter._connection_mode = "webhook"
    assert dispatch(adapter, callback(CARD))["toast"]["type"] == "error"
    try_request.assert_not_called()
    adapter._submit_on_loop.assert_not_called()


def test_missing_endpoint_and_timeout_have_bounded_native_failure(
    adapter, monkeypatch, socket_path
):
    monkeypatch.setenv(SOCKET_VARIABLE, str(socket_path))
    assert dispatch(adapter, callback(CARD))["toast"]["type"] == "error"

    def stall(listener):
        listener.settimeout(3)
        with listener.accept()[0] as connection:
            connection.settimeout(3)
            assert connection.recv(16_392)
            # Client closes after returning a toast, so no sleep is needed.
            assert connection.recv(1) == b""

    with local_listener(socket_path) as listener, ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(stall, listener)
        started = time.monotonic()
        assert dispatch(adapter, callback(CARD), MessageType.CARD)["toast"]["type"] == "error"
        assert 1.2 <= time.monotonic() - started < 2.5
        task.result(timeout=3)
    adapter._submit_on_loop.assert_not_called()


@pytest.mark.parametrize("fault", ["peer", "expired", "oversize"])
def test_endpoint_drops_unauthorized_expired_or_oversize_packets(
    monkeypatch, socket_path, fault
):
    router = Mock()
    if fault == "peer":
        monkeypatch.setattr(
            "quant_agent_bridge.feishu_unified_ingress.check_peer",
            Mock(side_effect=PermissionError("synthetic foreign uid")),
        )
    with (
        local_listener(socket_path) as listener,
        ThreadPoolExecutor(max_workers=1) as executor,
        socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as connection,
    ):
        connection.settimeout(2)
        connection.connect(str(socket_path))
        deadline = time.monotonic_ns() + (-1 if fault == "expired" else 1_500_000_000)
        sdk_event = lark.JSON.unmarshal(json.dumps(callback(CARD)), P2CardActionTrigger)
        body = b"x" * 20_000 if fault == "oversize" else hermes_ipc.callback_body(sdk_event)
        send_packet(connection, EXPIRY.pack(deadline) + body)
        task = executor.submit(_accept_once, listener, router)
        task.result(timeout=3)
    router.handle.assert_not_called()


def test_protected_socket_rejects_permissive_mode(adapter, monkeypatch, socket_path):
    monkeypatch.setenv(SOCKET_VARIABLE, str(socket_path))
    with local_listener(socket_path):
        socket_path.chmod(0o666)
        assert dispatch(adapter, callback(CARD))["toast"]["type"] == "error"
    adapter._submit_on_loop.assert_not_called()


@pytest.mark.parametrize("frame_type", [MessageType.EVENT, MessageType.CARD])
def test_unrelated_card_keeps_hermes_command_and_admission(adapter, frame_type):
    payload = callback({"ordinary": "value"}, tag="button")
    adapter._is_card_action_duplicate = Mock(return_value=False)
    adapter._synthetic_chat_type = AsyncMock(return_value="p2p")
    adapter._admit = Mock(return_value=None)
    adapter._dispatch_synthetic_event = AsyncMock()
    assert dispatch(adapter, payload, frame_type) == {}
    adapter._submit_on_loop.assert_called_once()
    asyncio.run(adapter._test_scheduled.pop())
    adapter._admit.assert_called_once()
    assert adapter._admit.call_args.kwargs == {"require_mention": False}
    assert adapter._dispatch_synthetic_event.call_args.kwargs["text"] == (
        '/card button {"ordinary": "value"}'
    )

    adapter._admit.return_value = "dm_policy_rejected"
    adapter._dispatch_synthetic_event.reset_mock()
    dispatch(adapter, payload, frame_type)
    asyncio.run(adapter._test_scheduled.pop())
    adapter._dispatch_synthetic_event.assert_not_called()


def test_approval_preserves_native_authz_and_schedules_only_authorized_tap(adapter):
    value = {"hermes_action": "allow_once", "approval_id": 12}
    adapter._approval_state[12] = {"chat_id": CHAT, "session_key": "fixture", "body": "Test"}
    assert dispatch(adapter, callback(value, sender="ou_wrong"), MessageType.CARD) == {}
    assert dispatch(adapter, callback(value, chat="oc_wrong"), MessageType.CARD) == {}
    adapter._submit_on_loop.assert_not_called()
    assert dispatch(adapter, callback(value), MessageType.CARD)["card"]["type"] == "raw"
    assert adapter._test_scheduled[0].cr_code.co_name == "_resolve_approval"


def test_picker_uses_native_state_and_authz(adapter):
    value = {"hermes_choice_picker_action": "0", "picker_id": "p1"}
    adapter._choice_picker_state["p1"] = {
        "chat_id": CHAT, "on_choice_selected": AsyncMock(),
        "choices": [{"label": "A", "value": "a"}], "header": "Pick", "body": "Test",
    }
    assert dispatch(adapter, callback(value, sender="ou_wrong"), MessageType.CARD) == {}
    adapter._submit_on_loop.assert_not_called()
    assert dispatch(adapter, callback(value), MessageType.CARD)["card"]["type"] == "raw"
    assert adapter._test_scheduled[0].cr_code.co_name == "_apply_choice_picker_selection"
    assert "p1" not in adapter._choice_picker_state


def test_clarify_uses_native_state_and_authz(adapter):
    from tools import clarify_gateway

    value = {"hermes_clarify_action": "0", "clarify_id": "c1"}
    entry = clarify_gateway.register("c1", "fixture", "Pick", ["A"], authority={})
    adapter._clarify_state["c1"] = {"session_key": "fixture", "chat_id": CHAT, "question": "Pick"}
    assert dispatch(adapter, callback(value, sender="ou_wrong"), MessageType.CARD) == {}
    assert not entry.event.is_set()
    assert dispatch(adapter, callback(value), MessageType.CARD)["card"]["type"] == "raw"
    assert entry.event.is_set()


@pytest.mark.parametrize(("kind", "event", "coroutine"), [
    ("im.message.receive_v1", {"message": {"message_id": "om_fixture"}},
     "_handle_message_event_data"),
    ("im.message.reaction.created_v1", {"operator_type": "user", "message_id": "om_fixture"},
     "_handle_reaction_event"),
    ("im.message.reaction.deleted_v1", {"operator_type": "user", "message_id": "om_fixture"},
     "_handle_reaction_event"),
])
def test_message_and_reaction_events_keep_original_dispatch(adapter, kind, event, coroutine):
    payload = {"schema": "2.0", "header": {"event_type": kind}, "event": event}
    assert dispatch(adapter, payload) is None
    adapter._submit_on_loop.assert_called_once()
    assert adapter._test_scheduled[0].cr_code.co_name == coroutine
    if "reaction" in kind:
        event["operator_type"] = "app"
        dispatch(adapter, payload)
        adapter._submit_on_loop.assert_called_once()


@pytest.fixture
def private_state(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    return state


def test_real_v6_card_frame_and_event_retry_share_one_local_ingress(
    adapter, callbacks, monkeypatch, socket_path,
):
    router, _, doc, _ = callbacks
    adapter._app_id = doc["header"]["app_id"]
    monkeypatch.setenv(SOCKET_VARIABLE, str(socket_path))

    with local_listener(socket_path) as listener, ThreadPoolExecutor(max_workers=1) as executor:
        for frame_type in (MessageType.CARD, MessageType.EVENT):
            task = executor.submit(_accept_once, listener, router)
            response = dispatch(adapter, doc, frame_type)
            task.result(timeout=3)
            if frame_type is MessageType.CARD:
                assert response["card"]["type"] == "raw"
                assert "机会中心" in json.dumps(response, ensure_ascii=False)
            else:
                assert response["toast"]["type"] == "error"
    adapter._submit_on_loop.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"quant_environment": "production"},
    {"quant_environment": "unknown"},
    {"hermes_clarify_action": "0"},
])
def test_disabled_or_invalid_reserved_callback_replies_without_hermes_fallback(
    adapter, callbacks, monkeypatch, socket_path, changes,
):
    router, _, doc, _ = callbacks
    adapter._app_id = doc["header"]["app_id"]
    doc["event"]["action"]["value"].update(changes)
    monkeypatch.setenv(SOCKET_VARIABLE, str(socket_path))
    with local_listener(socket_path) as listener, ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(_accept_once, listener, router)
        assert dispatch(adapter, doc, MessageType.CARD)["toast"]["type"] == "error"
        task.result(timeout=3)
    adapter._submit_on_loop.assert_not_called()
