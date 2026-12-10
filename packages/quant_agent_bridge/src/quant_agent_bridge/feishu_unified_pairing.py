"""Offline proof-of-possession for an explicitly verified Sandbox P2P target."""

from __future__ import annotations

import hmac
import secrets
import time
from threading import Lock

from ._primitives import BridgeError
from .feishu_unified_ingress import APP_ID, CHAT_ID
from .hermes_adapter import MESSAGE_ID, OPEN_ID


class SandboxPairing:
    """One ephemeral challenge per operator-verified target.

    The caller supplies the trusted P2P attestation and provider-acknowledged challenge message
    identity. The card callback cannot provide either of these inputs.
    """

    def __init__(self, *, app_id, chat_id, operator_open_id, verified_chat_type, ttl_seconds=120):
        if (
            not APP_ID.fullmatch(app_id) or not CHAT_ID.fullmatch(chat_id)
            or not OPEN_ID.fullmatch(operator_open_id) or verified_chat_type != "p2p"
            or type(ttl_seconds) is not int or not 0 < ttl_seconds <= 120
        ):
            raise BridgeError("FEISHU_UNIFIED_PAIRING_TARGET")
        self._target = app_id, chat_id, operator_open_id
        self._deadline = time.monotonic() + ttl_seconds
        self._token = secrets.token_urlsafe(32)
        self._message_id = None
        self._lock = Lock()

    def challenge(self):
        return {"quant_pairing": self._token, "quant_environment": "sandbox"}

    def bind_acknowledged_message(self, message_id):
        with self._lock:
            if (self._token is None or not MESSAGE_ID.fullmatch(message_id)
                    or self._message_id is not None or time.monotonic() >= self._deadline):
                raise BridgeError("FEISHU_UNIFIED_PAIRING_MESSAGE")
            self._message_id = message_id

    def consume(self, *, app_id, origin, value):
        """Consume only an authenticated callback projected by the verified Feishu ingress."""
        with self._lock:
            token = value.get("quant_pairing") if type(value) is dict else None
            if (
                self._token is None or self._message_id is None or time.monotonic() >= self._deadline
                or (app_id, origin.chat_id, origin.sender_open_id) != self._target
                or origin.message_id != self._message_id
                or type(token) is not str or not token.isascii() or len(token) != len(self._token)
                or value.keys() != {"quant_environment", "quant_pairing"}
                or value["quant_environment"] != "sandbox"
                or not hmac.compare_digest(token, self._token)
            ):
                raise BridgeError("FEISHU_UNIFIED_PAIRING_REJECTED")
            self._token = None
            return origin.sender_open_id
