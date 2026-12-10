"""Typed, paired-sender boundary for native Hermes tools."""

import json
import os
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE, S_ISREG

from quant_core.journal import MANUAL_ACTIONS

from . import feishu_environment
from ._primitives import (
    BridgeError,
    positive_timestamp,
    sha256_text,
)
from .facade import AgentFacade

HOME_CHAT = feishu_environment.HOME_CHAT
OPEN_ID = feishu_environment.OPEN_ID
MESSAGE_ID = re.compile(r"om_[A-Za-z0-9_-]{1,100}")
POLICY_MAX_BYTES = 128 * 1024
FEEDBACK_FIELDS = {"sender_open_id", "chat_id", "card_id", "action", "time_ms", "note"}


@dataclass(frozen=True, slots=True)
class FeishuOrigin:
    """Constructed by the trusted gateway integration, independently of tool arguments."""

    sender_open_id: str
    chat_id: str
    message_id: str
    time_ms: int


def paired_senders(path: Path) -> set[str]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not S_ISREG(info.st_mode) or S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
                raise BridgeError("HERMES_POLICY_UNAVAILABLE")
            data = stream.read(POLICY_MAX_BYTES + 1)
        if len(data) > POLICY_MAX_BYTES:
            raise BridgeError("HERMES_POLICY_UNAVAILABLE")
        records = json.loads(data)
    except (OSError, UnicodeError, ValueError) as exc:
        raise BridgeError("HERMES_POLICY_UNAVAILABLE") from exc
    if not isinstance(records, dict) or any(not isinstance(record, dict) for record in records.values()):
        raise BridgeError("HERMES_POLICY_UNAVAILABLE")
    return {sender for sender in records if OPEN_ID.fullmatch(sender)}


def authorize(origin: FeishuOrigin, policy: Path, *, home_chat_id=HOME_CHAT) -> None:
    if (not isinstance(origin, FeishuOrigin) or type(home_chat_id) is not str
            or not home_chat_id or origin.chat_id != home_chat_id
            or not isinstance(origin.sender_open_id, str) or not OPEN_ID.fullmatch(origin.sender_open_id)
            or not isinstance(origin.message_id, str) or not MESSAGE_ID.fullmatch(origin.message_id)
            or not positive_timestamp(origin.time_ms)):
        raise BridgeError("HERMES_ORIGIN_UNAUTHORIZED")
    if origin.sender_open_id not in paired_senders(policy):
        raise BridgeError("HERMES_SENDER_UNAUTHORIZED")


def record_feedback(facade: AgentFacade, origin: FeishuOrigin, payload: dict, policy: Path) -> dict:
    authorize(origin, policy)
    if not isinstance(payload, dict) or set(payload) != FEEDBACK_FIELDS:
        raise BridgeError("HERMES_FEEDBACK_INVALID")
    if (payload["sender_open_id"] != origin.sender_open_id or payload["chat_id"] != origin.chat_id
            or not positive_timestamp(payload["time_ms"]) or payload["time_ms"] != origin.time_ms):
        raise BridgeError("HERMES_ORIGIN_MISMATCH")
    if not sha256_text(payload["card_id"]):
        raise BridgeError("HERMES_FULL_CARD_ID_REQUIRED")
    if (not isinstance(payload["action"], str) or payload["action"] not in MANUAL_ACTIONS
            or not isinstance(payload["note"], str) or len(payload["note"]) > 2000):
        raise BridgeError("HERMES_FEEDBACK_INVALID")

    # Identify the person and the feedback event separately. The frozen journal deduplicates
    # by event identity, so two comments from the same verified sender can both be recorded.
    message_digest = sha256(origin.message_id.encode("ascii")).hexdigest()[:48]
    event = facade.record_manual_feedback(
        payload["card_id"], origin.sender_open_id, payload["action"], origin.time_ms, payload["note"],
        operator_event_id=f"{origin.sender_open_id}:{message_digest}",
    )
    return {**event, "card_id": payload["card_id"]}
