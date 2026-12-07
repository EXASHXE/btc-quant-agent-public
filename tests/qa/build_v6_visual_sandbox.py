"""Build a six-card, isolated V6 visual acceptance bundle.
No credentials, provider calls, runtime configuration, or production state.
Card Builder preview is an explicit operator action, not production delivery.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from build_v6_gallery import _card_sets, GALLERY_TEMPLATE, ROOT
from quant_agent_bridge.feishu_payload import native_payload_within_limits, tagged_objects

CASES = (
    "market_overview", "long_opportunity", "short_opportunity",
    "v6_center", "risk_center_partial", "mtf_regime_full",
)
CONTROLS = {"button", "select_static", "select_person", "select_multi_static",
            "input", "picker_time", "picker_date", "picker_datetime", "overflow"}
UNSAFE = {"behaviors", "actions", "url", "multi_url", "open_url", "action_id", "callback"}


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def validate_preview(card):
    if card.get("schema") != "2.0" or not native_payload_within_limits(card):
        raise ValueError("INVALID_NATIVE_PAYLOAD")
    if "模拟行情" not in json.dumps(card, ensure_ascii=False):
        raise ValueError("SIMULATION_MARKER_MISSING")
    for node in walk(card):
        if UNSAFE.intersection(node):
            raise ValueError("ACTIVE_ROUTING_FORBIDDEN")
        if node.get("tag") in CONTROLS and node.get("disabled") is not True:
            raise ValueError("ACTIVE_CONTROL_FORBIDDEN")


def build(out: Path):
    out.mkdir(parents=True, exist_ok=False)
    previews = out / "card-builder-previews"
    previews.mkdir()
    all_cards = _card_sets()
    cards = {name: all_cards[name] for name in CASES}
    index = []
    for i, (name, card) in enumerate(cards.items(), 1):
        validate_preview(card)
        file = previews / f"{i:02d}-{name}.json"
        raw = (json.dumps(card, ensure_ascii=False, indent=2) + "\n").encode()
        file.write_bytes(raw)
        index.append({"case": name, "file": str(file.relative_to(out)),
                      "sha256": hashlib.sha256(raw).hexdigest(),
                      "tagged_objects": tagged_objects(card),
                      "provider_ack": None, "mobile_visual": "NOT_RUN",
                      "live_callback": "NOT_RUN", "live_patch": "NOT_RUN"})
    (out / "SIMULATED_NON_SENDABLE.json").write_text(json.dumps({
        "artifact": "QUANT_V6_VISUAL_SANDBOX",
        "synthetic_only": True, "non_sendable": True,
        "trade_mode": "DISABLED", "cards": cards,
    }, ensure_ascii=False, indent=2) + "\n")
    encoded = json.dumps(cards, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    (out / "gallery.html").write_text(GALLERY_TEMPLATE.replace("__CARDS__", encoded))
    (out / "ACCEPTANCE_MATRIX.json").write_text(json.dumps({
        "mode": "OFFLINE_AND_OPERATOR_CARD_BUILDER_PREVIEW",
        "automated_sends": 0, "max_manual_previews": 6,
        "provider_ack_count": 0, "mobile_acceptance": "PENDING",
        "test_app": "NOT_PROVISIONED", "cases": index,
    }, ensure_ascii=False, indent=2) + "\n")
    print(f"SANDBOX_READY cases={len(index)} provider_sends=0")
    return index


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", type=Path, required=True)
    build(parser.parse_args().out_dir)
