"""Linux local callback protocol. This stdlib-only file is also staged beside Hermes' adapter."""

from __future__ import annotations

import json
import logging
import os
import socket
import stat
import struct
import time
from pathlib import Path

REQUEST_LIMIT = 16_384
RESPONSE_LIMIT = 128 * 1024
CALLBACK_TIMEOUT = 1.5
SOCKET_VARIABLE = "QUANT_FEISHU_UNIFIED_SOCKET"
EXPIRY = struct.Struct("!Q")
PEER = struct.Struct("3i")
LOG = logging.getLogger("hermes.feishu.quant_callback")


def _reserved_name(name):
    return isinstance(name, str) and name.strip().casefold().startswith(
        ("quant_", "quant.", "quant:", "quant-", "quant/")
    )


def is_quant_action(action):
    """Recognize reserved fields even when their values are missing or invalid."""
    value = getattr(action, "value", None)
    form = getattr(action, "form_value", None)
    return (
        _reserved_name(getattr(action, "name", None))
        or _reserved_name(getattr(action, "tag", None))
        or (isinstance(form, dict) and any(map(_reserved_name, form)))
        or (isinstance(value, dict) and (
            {"card_format", "action_id", "quant"} & value.keys()
            or {"snapshot", "surface"} <= value.keys()
            or any(map(_reserved_name, value))
        ))
    )


def callback_body(data):
    """Project SDK objects onto the local contract, discarding tokens and other identities."""
    header, event = data.header, data.event
    action = {"value": event.action.value}
    if event.action.option is not None:
        action["option"] = event.action.option
    return json_bytes({
        "schema": data.schema,
        "header": {
            "app_id": header.app_id, "event_type": header.event_type,
            "event_id": header.event_id, "create_time": header.create_time,
        },
        "event": {
            "operator": {"open_id": event.operator.open_id},
            "context": {
                "open_chat_id": event.context.open_chat_id,
                "open_message_id": event.context.open_message_id,
            },
            "action": action,
        },
    })


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def failure_response():
    return {"toast": {"type": "error", "content": "QUANT 操作不可用，请稍后重试。"}}


def response_bytes(response):
    if type(response) is not dict or not response or not response.keys() <= {"toast", "card"}:
        raise ValueError("FEISHU_UNIFIED_RESPONSE_INVALID")
    if "toast" in response:
        toast = response["toast"]
        if (type(toast) is not dict or toast.keys() != {"type", "content"}
                or toast["type"] not in ("info", "success", "warning", "error")
                or type(toast["content"]) is not str or not 0 < len(toast["content"]) <= 256):
            raise ValueError("FEISHU_UNIFIED_RESPONSE_INVALID")
    if "card" in response:
        card = response["card"]
        if (type(card) is not dict or card.keys() != {"type", "data"}
                or card["type"] != "raw" or type(card["data"]) is not dict):
            raise ValueError("FEISHU_UNIFIED_RESPONSE_INVALID")
    encoded = json_bytes(response)
    if len(encoded) > RESPONSE_LIMIT:
        raise ValueError("FEISHU_UNIFIED_RESPONSE_TOO_LARGE")
    return encoded


def protected_socket_path(path, *, check_socket):
    # The immediate parent must be private; resolved paths must contain no symlinks.
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("FEISHU_UNIFIED_SOCKET_PATH")
    parent = path.parent.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
            or stat.S_IMODE(parent.st_mode) != 0o700):
        raise ValueError("FEISHU_UNIFIED_SOCKET_DIRECTORY")
    if check_socket:
        info = path.lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("FEISHU_UNIFIED_SOCKET_MODE")


def check_peer(connection):
    pid, uid, _gid = PEER.unpack(connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEER.size))
    if pid <= 0 or uid != os.geteuid():
        raise PermissionError("FEISHU_UNIFIED_PEER")


def set_deadline(connection, deadline):
    remaining = (deadline - time.monotonic_ns()) / 1_000_000_000
    if remaining <= 0:
        raise TimeoutError("FEISHU_UNIFIED_DEADLINE")
    connection.settimeout(remaining)


def receive_packet(connection, limit):
    body, _, flags, _ = connection.recvmsg(limit)
    if not body or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        raise ValueError("FEISHU_UNIFIED_PACKET_INVALID")
    return body


def send_packet(connection, body):
    if connection.send(body) != len(body):
        raise ValueError("FEISHU_UNIFIED_PACKET_INVALID")


def request(path, body, *, deadline):
    if not 0 < len(body) <= REQUEST_LIMIT:
        raise ValueError("FEISHU_UNIFIED_REQUEST_SIZE")
    protected_socket_path(path, check_socket=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as connection:
        set_deadline(connection, deadline)
        connection.connect(str(path))
        check_peer(connection)
        set_deadline(connection, deadline)
        send_packet(connection, EXPIRY.pack(deadline) + body)
        set_deadline(connection, deadline)
        result = json.loads(receive_packet(connection, RESPONSE_LIMIT))
        response_bytes(result)
        return result


def forward_card_action(data, *, app_id, connection_mode, response_type):
    """Called exclusively for reserved actions, including when the local route is off."""
    started = time.monotonic_ns()
    endpoint = os.environ.get(SOCKET_VARIABLE)
    if not endpoint:
        LOG.warning("callback_forward_unavailable reason=socket_not_configured")
    elif connection_mode != "websocket":
        LOG.warning("callback_forward_unavailable reason=connection_mode")
    else:
        try:
            if not app_id or data.header.app_id != app_id:
                LOG.warning("callback_forward_unavailable reason=app_identity_mismatch")
                raise ValueError("FEISHU_UNIFIED_APP")
            result = request(
                Path(endpoint), callback_body(data),
                deadline=started + int(CALLBACK_TIMEOUT * 1_000_000_000),
            )
            LOG.info("callback_forwarded result=provider_response")
            return response_type(result)
        except (AttributeError, OSError, ValueError, TypeError, RecursionError) as exc:
            LOG.warning("callback_forward_unavailable reason=%s", type(exc).__name__)
    return response_type(failure_response())
