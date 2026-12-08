"""Strict single-consumer routing for isolated Feishu callback environments."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections.abc import Callable, Mapping

from quant_core.review_storage import review_db
from quant_transport.http_entity import json_body

from .facade import BridgeError
from .feishu_card import encode
from .feishu_interaction import (
    _GATEWAY_APP_ID,
    _GATEWAY_NONCE,
    _GATEWAY_SCHEMA,
    _GATEWAY_SIGNATURE,
    GATEWAY_BODY_LIMIT,
    GATEWAY_WINDOW_MS,
    FeishuGatewayIngress,
)
from .hermes_adapter import OPEN_ID, authorize

LOG = logging.getLogger("quant.feishu.unified")

ENVIRONMENT_IDS = frozenset({"sandbox", "production"})
CLIENT05_CARD_FORMAT = "CLIENT05_SOL_V52"


def review_action_id_for_environment(payload, *, chat_id, sender_open_id, signing_key, expected_chat_id):
    """Sign a V6 action against an explicitly configured environment chat."""
    if (
        type(signing_key) is not bytes
        or len(signing_key) < 32
        or type(chat_id) is not str
        or not chat_id
        or type(expected_chat_id) is not str
        or not hmac.compare_digest(chat_id, expected_chat_id)
        or type(sender_open_id) is not str
        or OPEN_ID.fullmatch(sender_open_id) is None
    ):
        raise BridgeError("REVIEW_CALLBACK_AUDIENCE_INVALID")
    return hmac.digest(
        signing_key,
        encode(["QUANT_FEISHU_ACTION_V1", chat_id, sender_open_id, payload]).encode(),
        "sha256",
    ).hex()


_GATEWAY_TIMESTAMP = re.compile(r"[1-9][0-9]{12}")


class FeishuEnvironmentRouter:
    """Route one SDK-authenticated Feishu callback to exactly one environment.

    The environment marker is part of the action payload and must also be covered
    by the environment-specific action HMAC checked by that environment's gateway.
    Unknown, missing, disabled, or unconfigured environments fail closed.
    """

    def __init__(
        self,
        *,
        gateways: Mapping[str, object],
        gateway_keys: Mapping[str, bytes],
        enabled: Mapping[str, bool],
        clock_ms: Callable[[], int],
        nonce_factory: Callable[[bytes, dict], str] | None = None,
    ) -> None:
        names = set(gateways)
        if (
            not names
            or names != set(gateway_keys)
            or names != set(enabled)
            or not names <= ENVIRONMENT_IDS
            or not callable(clock_ms)
            or (nonce_factory is not None and not callable(nonce_factory))
        ):
            raise BridgeError("FEISHU_ENVIRONMENT_ROUTER_CONFIG")
        for name in names:
            key = gateway_keys[name]
            if (
                type(key) is not bytes
                or len(key) < 32
                or type(enabled[name]) is not bool
                or gateways[name] is None
            ):
                raise BridgeError("FEISHU_ENVIRONMENT_ROUTER_CONFIG")
        if len({gateway_keys[name] for name in names}) != len(names):
            raise BridgeError("FEISHU_ENVIRONMENT_KEYS_REUSED")
        self._gateways = dict(gateways)
        self._gateway_keys = dict(gateway_keys)
        self._enabled = dict(enabled)
        self._clock_ms = clock_ms
        self._nonce_factory = nonce_factory or self._stable_nonce

    @staticmethod
    def environment_for_event(body: bytes) -> str:
        if type(body) is not bytes or not 0 < len(body) <= GATEWAY_BODY_LIMIT:
            raise BridgeError("FEISHU_ENVIRONMENT_EVENT_INVALID")
        try:
            document = json_body(body)
            if document.get("schema") != "2.0":
                raise ValueError
            header = document["header"]
            event = document["event"]
            if header["event_type"] != "card.action.trigger":
                raise ValueError
            value = event["action"]["value"]
            environment_id = value["quant_environment"]
            if (
                value.get("card_format") != CLIENT05_CARD_FORMAT
                or not {"surface", "snapshot", "revision", "action", "action_id"} <= value.keys()
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise BridgeError("FEISHU_ENVIRONMENT_REQUIRED") from exc
        if type(environment_id) is not str or environment_id not in ENVIRONMENT_IDS:
            raise BridgeError("FEISHU_ENVIRONMENT_REQUIRED")
        return environment_id

    @staticmethod
    def _stable_nonce(body: bytes, document: dict) -> str:
        header = document.get("header") if isinstance(document, dict) else None
        event_id = header.get("event_id") if isinstance(header, dict) else None
        seed = event_id if isinstance(event_id, str) and event_id else hashlib.sha256(body).hexdigest()
        return "feishu_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:48]

    def handle(self, body: bytes):
        environment_id = self.environment_for_event(body)
        if environment_id not in self._gateways or not self._enabled[environment_id]:
            raise BridgeError("FEISHU_ENVIRONMENT_DEFAULT_OFF")
        document = json_body(body)
        timestamp = str(self._clock_ms())
        nonce = self._nonce_factory(body, document)
        if _GATEWAY_TIMESTAMP.fullmatch(timestamp) is None or _GATEWAY_NONCE.fullmatch(nonce) is None:
            raise BridgeError("FEISHU_ENVIRONMENT_CLOCK_OR_NONCE_INVALID")
        signed = (
            b"QUANT_FEISHU_GATEWAY_V1\n"
            + timestamp.encode("ascii")
            + b"\n"
            + nonce.encode("ascii")
            + b"\n"
            + body
        )
        signature = hmac.new(self._gateway_keys[environment_id], signed, hashlib.sha256).hexdigest()
        return self._gateways[environment_id].handle(
            body, timestamp=timestamp, nonce=nonce, signature=signature,
        )


class EnvironmentFeishuGatewayIngress(FeishuGatewayIngress):
    """V6-only gateway that binds authorization to the selected environment chat."""

    def __init__(self, interaction, *, home_chat_id, unified_audience=None, **kwargs):
        if type(home_chat_id) is not str or not home_chat_id:
            raise BridgeError("HERMES_HOME_CHAT_INVALID")
        super().__init__(interaction, **kwargs)
        self.home_chat_id = home_chat_id
        self._unified_audience = unified_audience

    def _unified_event(self, body, now):
        """Normalize only the SDK-authenticated Sandbox event timestamp.

        Keep the original body for gateway HMAC, audience and replay checks.
        Accept Feishu card callback epoch microseconds and compatible seconds or
        milliseconds, including JSON integer encodings.
        Allow at most five seconds of provider clock lead, never extend old-event TTL.
        """
        document = json_body(body)
        header = document["header"]
        stamp = header.get("create_time")
        if type(stamp) is int:
            stamp = str(stamp)
        if type(stamp) is not str or re.fullmatch(r"[1-9][0-9]{9}(?:[0-9]{3}){0,2}", stamp) is None:
            LOG.warning("callback_timestamp_invalid type=%s length=%s",
                        type(stamp).__name__, len(stamp) if isinstance(stamp, str) else None)
            raise BridgeError("FEISHU_UNIFIED_EVENT_TIME_FORMAT")
        digits = len(stamp)
        # Card callbacks use microseconds; ordinary message events use milliseconds.
        stamp_ms = int(stamp) // 1000 if digits == 16 else int(stamp) * (1000 if digits == 10 else 1)
        if not -5000 <= now - stamp_ms <= GATEWAY_WINDOW_MS:
            LOG.warning("callback_timestamp_outside_window digits=%d", digits)
            raise BridgeError("FEISHU_UNIFIED_EVENT_TIME_WINDOW")
        LOG.info("callback_timestamp_normalized digits=%d", digits)
        header["create_time"] = str(stamp_ms)
        return self._event(encode(document).encode(), max(now, stamp_ms))

    def handle(self, body, *, timestamp, nonce, signature):
        now = self.clock_ms()
        if (
            type(body) is not bytes
            or not 0 < len(body) <= GATEWAY_BODY_LIMIT
            or type(timestamp) is not str
            or re.fullmatch(r"[1-9][0-9]{12}", timestamp) is None
            or abs(now - int(timestamp)) > GATEWAY_WINDOW_MS
            or type(nonce) is not str
            or _GATEWAY_NONCE.fullmatch(nonce) is None
            or type(signature) is not str
            or _GATEWAY_SIGNATURE.fullmatch(signature) is None
        ):
            raise BridgeError("FEISHU_GATEWAY_SIGNATURE_INVALID")
        signed = b"QUANT_FEISHU_GATEWAY_V1\n" + timestamp.encode() + b"\n" + nonce.encode() + b"\n" + body
        if not hmac.compare_digest(signature, hmac.digest(self._gateway_key, signed, "sha256").hex()):
            raise BridgeError("FEISHU_GATEWAY_SIGNATURE_INVALID")
        if self._unified_audience is not None and self.client05 is not None and self.client05.environment_id == "sandbox":
            origin, kind, value, option = self._unified_event(body, now)
        else:
            origin, kind, value, option = self._event(body, now)
        if (
            kind != "card.action.trigger"
            or not isinstance(value, dict)
            or value.get("card_format") != CLIENT05_CARD_FORMAT
        ):
            raise BridgeError("FEISHU_CLIENT05_ONLY")
        authorize(origin, self.interaction.policy, home_chat_id=self.home_chat_id)
        if self._unified_audience is not None:
            if self.client05 is None:
                raise BridgeError("FEISHU_CLIENT05_DEFAULT_OFF")
            app_id, owner, card_allowed = self._unified_audience
            if json_body(body)["header"]["app_id"] != app_id or origin.sender_open_id != owner:
                raise BridgeError("FEISHU_UNIFIED_AUDIENCE")
            expected = review_action_id_for_environment(
                {name: item for name, item in value.items() if name != "action_id"},
                chat_id=origin.chat_id, sender_open_id=origin.sender_open_id,
                signing_key=self._action_key, expected_chat_id=self.home_chat_id,
            )
            if (value.get("quant_environment") != self.client05.environment_id
                    or type(value.get("action_id")) is not str
                    or re.fullmatch(r"[a-f0-9]{64}", value["action_id"]) is None
                    or not hmac.compare_digest(value["action_id"], expected)):
                raise BridgeError("FEISHU_UNIFIED_ACTION")
            if not card_allowed(origin, value):
                raise BridgeError("FEISHU_UNIFIED_ORIGINAL_CARD")
        with review_db(self.nonce_store, _GATEWAY_APP_ID, schema=_GATEWAY_SCHEMA) as db:
            db.execute("DELETE FROM nonces WHERE expires_ms<?", (now,))
            if db.execute(
                "INSERT OR IGNORE INTO nonces VALUES (?,?)",
                (nonce, int(timestamp) + GATEWAY_WINDOW_MS),
            ).rowcount != 1:
                raise BridgeError("FEISHU_GATEWAY_REPLAY")
        if self.client05 is None:
            raise BridgeError("FEISHU_CLIENT05_DEFAULT_OFF")
        return self.client05.handle(origin, value, signing_key=self._action_key, option=option)
