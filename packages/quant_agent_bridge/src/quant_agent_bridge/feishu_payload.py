"""Shared serialization and limits for Feishu interactive messages."""

import json


def request_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def interactive_request(card, receive_id, uuid):
    return {
        "receive_id": receive_id, "msg_type": "interactive", "uuid": uuid,
        "content": request_bytes(card).decode("utf-8"),
    }


def tagged_objects(value):
    if isinstance(value, dict):
        return ("tag" in value) + sum(tagged_objects(child) for child in value.values())
    if isinstance(value, list):
        return sum(map(tagged_objects, value))
    return 0


def native_payload_within_limits(card):
    # Leave room for any destination accepted by FeishuConfig and the full
    # UUID emitted by both delivery ledgers, including on callback re-render.
    envelope = interactive_request(card, "oc_" + "f" * 197, "qv080-" + "f" * 36)
    return len(request_bytes(envelope)) <= 30_000 and tagged_objects(card) <= 200
