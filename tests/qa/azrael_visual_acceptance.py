"""Owner-approved visual-only native card test, separate from production delivery.
Uses the existing Feishu configuration loader and transport; no config writes,
credential exports, action signing, callback changes, or production ledger writes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from pathlib import Path
from urllib.parse import urlencode

from build_v6_visual_sandbox import CASES, _card_sets, validate_preview, ROOT
from quant_agent_bridge.feishu_payload import interactive_request
from quant_agent_bridge.feishu_sender import (
    FeishuConfig, TOKEN_PATH, MESSAGES_PATH, TOKEN, IDENTIFIER, endpoint,
    post_json, tls_context, DEFAULT_BASE_URL,
)

sys.path.insert(0, str(ROOT / "infrastructure" / "s6-radar"))


def cards_for_live_visual():
    source = _card_sets()
    for index, name in enumerate(CASES, 1):
        card = source[name]
        title = card["header"]["title"]
        title["content"] = f"【V6 UI测试 {index}/6】" + title["content"]
        validate_preview(card)
        yield name, card


def status_row(status, outcome):
    code = outcome.get("code")
    data = outcome.get("data")
    message = data.get("message_id") if isinstance(data, dict) else None
    ok = status == 200 and type(code) is int and code == 0 and isinstance(message, str) and IDENTIFIER.fullmatch(message)
    result = {"http": status, "provider_code": code if type(code) is int else None,
              "status": "PROVIDER_ACK" if ok else "REJECTED" if status == 200 and type(code) is int and code != 0 or status in {400, 401, 403, 404} else "UNKNOWN_DELIVERY"}
    if ok:
        result["message_id_sha256"] = hashlib.sha256(message.encode()).hexdigest()
    else:
        msg = str(outcome.get("msg", "")).lower()
        result["diagnostic"] = next((x for x in ("padding", "color", "icon", "chart", "schema", "permission", "invalid") if x in msg), "UNCLASSIFIED")
    return result


def run(out):
    from run_radar import validate_approval
    approval = validate_approval(expected_cadence="15m-5m")
    config = FeishuConfig.load(Path("/root/.quant-v080/feishu.json"), expected_sha256=approval.feishu_config_sha256)
    if config.receive_id != approval.approved_destination or config.base_url.rstrip("/") != DEFAULT_BASE_URL:
        raise ValueError("DESTINATION_OR_PROVIDER_MISMATCH")
    cards = list(cards_for_live_visual())
    out.mkdir(mode=0o700, parents=False, exist_ok=False)
    host, port = endpoint(config.base_url)
    context = tls_context()
    status, auth = post_json(host, port, context, TOKEN_PATH, {"app_id": config.app_id, "app_secret": config.app_secret})
    token = auth.get("tenant_access_token")
    if status != 200 or auth.get("code") != 0 or not isinstance(token, str) or not TOKEN.fullmatch(token):
        print("AUTH_NOT_ACCEPTED", flush=True)
        return 2
    rows = []
    for index, (name, card) in enumerate(cards, 1):
        if validate_approval(expected_cadence="15m-5m") != approval:
            print("APPROVAL_CHANGED", flush=True)
            return 2
        current = FeishuConfig.load(Path("/root/.quant-v080/feishu.json"), expected_sha256=approval.feishu_config_sha256)
        if current != config:
            print("CONFIG_CHANGED", flush=True)
            return 2
        delivery_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, "quant-v6-azrael-live-visual-20261207-" + name))
        attempt = out / f"{index:02d}-{name}.json"
        with attempt.open("x") as f:
            json.dump({"case": name, "status": "ATTEMPTED", "uuid": delivery_uuid}, f)
            f.flush()
            import os
            os.fsync(f.fileno())
        status, outcome = post_json(host, port, context, MESSAGES_PATH + "?" + urlencode({"receive_id_type": config.receive_id_type}),
                                    interactive_request(card, config.receive_id, delivery_uuid), token=token)
        row = {"case": name, **status_row(status, outcome)}
        attempt.write_text(json.dumps(row, indent=2) + "\n")
        rows.append(row)
        print(json.dumps(row), flush=True)
        if row["status"] != "PROVIDER_ACK":
            break
    report = {"attempts": len(rows), "provider_acks": sum(r["status"] == "PROVIDER_ACK" for r in rows),
              "callback": "NOT_RUN", "patch": "NOT_RUN", "mobile_visual": "PENDING", "cases": rows}
    (out / "LIVE_VISUAL_RECEIPT.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["provider_acks"] == 6 else 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-visual-only", action="store_true", required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        sys.exit(run(args.out_dir))
    except Exception as exc:
        print("BLOCKED:", type(exc).__name__, flush=True)
        sys.exit(2)
