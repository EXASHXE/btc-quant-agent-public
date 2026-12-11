"""Sandbox-only QUANT endpoint for the authenticated Hermes Unix socket."""

from __future__ import annotations

import hashlib
import logging
import re
import socket
import time
from contextlib import contextmanager, suppress

from quant_transport.http_entity import json_body
from quant_transport.routes import SourceBlocked

from ._primitives import BridgeError
from .feishu_unified_ipc import (
    CALLBACK_TIMEOUT,
    EXPIRY,
    REQUEST_LIMIT,
    check_peer,
    failure_response,
    protected_socket_path,
    receive_packet,
    response_bytes,
    send_packet,
    set_deadline,
)

APP_ID = re.compile(r"cli_[A-Za-z0-9_-]{1,64}")
CHAT_ID = re.compile(r"oc_[A-Za-z0-9_-]{1,100}")
EVENT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
SOURCE_BLOCKED_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,95}")
LOG = logging.getLogger("quant.feishu.unified")
OPTIONAL_ACTION_FIELDS = {
    "symbol",
    "market_symbol",
    "history_tf",
    "reason",
    "page",
    "episode",
    "lifecycle",
    "attention",
    "source",
    "incident",
}
CORE_ACTION_FIELDS = {
    "card_format",
    "surface",
    "snapshot",
    "revision",
    "action",
    "action_id",
    "quant_environment",
}


def _fields(value, fields):
    if type(value) is not dict or value.keys() != fields:
        raise ValueError("FEISHU_UNIFIED_SCHEMA")
    return value


def validate_callback(body):
    if type(body) is not bytes or not 0 < len(body) <= REQUEST_LIMIT:
        raise ValueError("FEISHU_UNIFIED_SCHEMA")
    doc = _fields(json_body(body), {"schema", "header", "event"})
    head = _fields(doc["header"], {"app_id", "event_id", "event_type", "create_time"})
    event = _fields(doc["event"], {"operator", "context", "action"})
    _fields(event["operator"], {"open_id"})
    _fields(event["context"], {"open_chat_id", "open_message_id"})
    action = event["action"]
    if type(action) is not dict or action.keys() not in ({"value"}, {"value", "option"}):
        raise ValueError("FEISHU_UNIFIED_SCHEMA")
    if "option" in action and (
        type(action["option"]) is not str or not 0 < len(action["option"]) <= 128
    ):
        raise ValueError("FEISHU_UNIFIED_SCHEMA")
    value = action["value"]
    if (
        doc["schema"] != "2.0"
        or head["event_type"] != "card.action.trigger"
        or type(head["app_id"]) is not str
        or APP_ID.fullmatch(head["app_id"]) is None
        or type(head["event_id"]) is not str
        or EVENT_ID.fullmatch(head["event_id"]) is None
        or type(value) is not dict
        or not CORE_ACTION_FIELDS <= value.keys() <= CORE_ACTION_FIELDS | OPTIONAL_ACTION_FIELDS
        or any(
            type(field) is not str or not 0 < len(field) <= 128
            for key, field in value.items()
            if key not in {"page", "revision"}
        )
        or type(value["revision"]) is not int
        or ("page" in value and type(value["page"]) is not int)
    ):
        raise ValueError("FEISHU_UNIFIED_SCHEMA")
    return doc


@contextmanager
def local_listener(path):
    protected_socket_path(path, check_socket=False)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        # bind fails on an existing path. Own and remove only the inode we created.
        listener.bind(str(path))
        identity = path.lstat()
        try:
            path.chmod(0o600)
            protected_socket_path(path, check_socket=True)
            listener.listen(4)
            yield listener
        finally:
            with suppress(FileNotFoundError):
                current = path.lstat()
                if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    path.unlink()


def _event_age_ms(stamp, received_ms):
    """Normalize accepted SDK timestamp units for telemetry only."""
    if type(stamp) is int:
        stamp = str(stamp)
    if type(stamp) is not str or re.fullmatch(r"[1-9][0-9]{9}(?:[0-9]{3}){0,2}", stamp) is None:
        return None
    digits = len(stamp)
    stamp_ms = int(stamp) // 1000 if digits == 16 else int(stamp) * (1000 if digits == 10 else 1)
    return received_ms - stamp_ms


def serve_connection(connection, router):
    started_ns = time.monotonic_ns()
    server_deadline = started_ns + int(CALLBACK_TIMEOUT * 1_000_000_000)
    deadline = server_deadline
    try:
        check_peer(connection)
    except OSError:
        LOG.warning("callback_peer_rejected")
        return
    try:
        set_deadline(connection, deadline)
        packet = receive_packet(connection, REQUEST_LIMIT + EXPIRY.size)
        if len(packet) <= EXPIRY.size:
            raise ValueError("FEISHU_UNIFIED_PACKET_INVALID")
        deadline = min(deadline, EXPIRY.unpack_from(packet)[0])
        body = packet[EXPIRY.size :]
        doc = validate_callback(body)
        received_ms = time.time_ns() // 1_000_000
        set_deadline(connection, deadline)
        result = router.handle(body)
        response = response_bytes(result)
        event_hash = hashlib.sha256(doc["header"]["event_id"].encode()).hexdigest()[:16]
        value = doc["event"]["action"]["value"]
        # Only successful application responses; IDs and signed payloads stay out of logs.
        from .client05_interaction import ACTIONS

        surface, action = value["surface"], value["action"]
        if surface in ACTIONS and action in ACTIONS[surface]:
            LOG.info(
                "callback_handled event=%s surface=%s action=%s result=%s local_ms=%.1f event_age_ms=%s",
                event_hash,
                surface,
                action,
                "card" if "card" in result else "toast",
                (time.monotonic_ns() - started_ns) / 1_000_000,
                _event_age_ms(doc["header"]["create_time"], received_ms),
            )
    except SourceBlocked as exc:
        code = exc.code
        if type(code) is not str or SOURCE_BLOCKED_CODE.fullmatch(code) is None:
            code = "INVALID_CODE"
        LOG.warning("callback_rejected reason=SourceBlocked code=%s", code)
        response = response_bytes(failure_response())
    except (BridgeError, ValueError) as exc:
        reason = exc.code if isinstance(exc, BridgeError) else type(exc).__name__
        LOG.warning("callback_rejected reason=%s", reason)
        response = response_bytes(failure_response())
    except Exception:
        LOG.exception("callback_unavailable", exc_info=False)
        response = response_bytes(failure_response())
    try:
        set_deadline(connection, deadline)
        send_packet(connection, response)
    except (OSError, ValueError):
        LOG.warning("callback_reply_unavailable")


def serve(path, router, *, workspace_tick=None):
    with local_listener(path) as listener:
        if workspace_tick is not None:
            listener.settimeout(0.5)
        last_tick = 0.0
        while True:
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                connection = None
            if connection is not None:
                with connection:
                    serve_connection(connection, router)
            now = time.monotonic()
            if workspace_tick is not None and now - last_tick >= 0.5:
                last_tick = now
                workspace_tick()
