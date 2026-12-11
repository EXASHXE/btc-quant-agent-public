"""Owner-approved visual-only native card test, separate from production delivery.
Uses the existing Feishu configuration loader and transport; no config writes,
credential exports, action signing, callback changes, or production ledger writes.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlencode

from build_v6_gallery import ROOT
from build_v6_visual_sandbox import CASES, _card_sets, validate_preview, walk

from quant_agent_bridge import v6_ui as ui
from quant_agent_bridge.feishu_payload import interactive_request
from quant_agent_bridge.feishu_sender import (
    DEFAULT_BASE_URL,
    IDENTIFIER,
    MESSAGES_PATH,
    TOKEN,
    TOKEN_PATH,
    FeishuConfig,
    endpoint,
    post_json,
    tls_context,
)

sys.path.insert(0, str(ROOT / "infrastructure" / "s6-radar"))


def cards_for_live_visual():
    source = _card_sets()
    for index, name in enumerate(CASES, 1):
        card = source[name]
        title = card["header"]["title"]
        title["content"] = f"[测{index}/6] " + title["content"]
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


def round_uuid(round_id, candidate, name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"quant-v6-azrael:{round_id}:{candidate}:{name}"))


def upload_icon(host, port, context, token, asset):
    raw = asset.read_bytes()
    if not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) > 1024 * 1024:
        raise ValueError("INVALID_ICON_ASSET")
    boundary = "quant-" + uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image_type"\r\n\r\nmessage\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{asset.name}"\r\n'
            'Content-Type: image/png\r\n\r\n').encode() + raw + f"\r\n--{boundary}--\r\n".encode()
    conn = http.client.HTTPSConnection(host, port=port, timeout=15, context=context)
    try:
        conn.request("POST", "/open-apis/im/v1/images", body, {
            "Authorization": "Bearer " + token,
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "Accept": "application/json",
        })
        with conn.getresponse() as response:
            status = response.status
            result = json.loads(response.read(65537))
    finally:
        conn.close()
    data = result.get("data")
    key = data.get("image_key") if isinstance(data, dict) else None
    code = result.get("code")
    if status != 200 or code != 0 or not isinstance(key, str) or not ui._IMAGE_KEY.fullmatch(key):
        print(f"ICON_UPLOAD_REJECTED http={status} code={code if type(code) is int else None}", flush=True)
        raise ValueError("ICON_UPLOAD_REJECTED")
    return key


def run(out, *, upload_icons=False):

    from run_radar import validate_approval
    approval = validate_approval(expected_cadence="15m-5m")
    config = FeishuConfig.load(Path("/root/.quant-v080/feishu.json"), expected_sha256=approval.feishu_config_sha256)
    if config.receive_id != approval.approved_destination or config.base_url.rstrip("/") != DEFAULT_BASE_URL:
        raise ValueError("DESTINATION_OR_PROVIDER_MISMATCH")
    candidate = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    out.mkdir(mode=0o700, parents=False, exist_ok=False)
    host, port = endpoint(config.base_url)
    context = tls_context()
    status, auth = post_json(host, port, context, TOKEN_PATH, {"app_id": config.app_id, "app_secret": config.app_secret})
    token = auth.get("tenant_access_token")
    if status != 200 or auth.get("code") != 0 or not isinstance(token, str) or not TOKEN.fullmatch(token):
        print("AUTH_NOT_ACCEPTED", flush=True)
        return 2
    if upload_icons:
        icons = {}
        registry = out / "icon_registry.json"
        for role, meta in ui.ICON_ASSET_MANIFEST.items():
            if validate_approval(expected_cadence="15m-5m") != approval:
                raise ValueError("APPROVAL_CHANGED")
            if FeishuConfig.load(Path("/root/.quant-v080/feishu.json"), expected_sha256=approval.feishu_config_sha256) != config:
                raise ValueError("CONFIG_CHANGED")
            asset = Path(ui.__file__).parent / meta["png"]
            key = upload_icon(host, port, context, token, asset)
            if key in icons.values():
                raise ValueError("DUPLICATE_IMAGE_KEY")
            icons[role] = key
            # Persist each returned key before proceeding, even if a later upload fails.
            pending = out / "icon_registry.next"
            with open(pending, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
                json.dump({"icons": icons}, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            pending.replace(registry)
            print("ICON_UPLOAD_ACK", role, flush=True)
        # Only this visual-only subprocess uses the new registry.
        os.environ[ui.ICON_REGISTRY_ENV] = str(registry)
        for env_name in ui._IMAGE_ENV.values():
            os.environ.pop(env_name, None)
        if not all(ui.icon_registry_status()[role]["mode"] == "CUSTOM_KEY_BOUND" for role in ui.ICON_ASSET_MANIFEST):
            raise ValueError("ICON_BINDING_FAILED")
    cards = list(cards_for_live_visual())
    custom_icon_counts = {name: sum(node.get("tag") == "custom_icon" for node in walk(card)) for name, card in cards}
    if upload_icons:
        counts = custom_icon_counts
        used = {node.get("img_key") for _, card in cards for node in walk(card) if node.get("tag") == "custom_icon"}
        if used != set(icons.values()) or not all(counts[name] for name in ("market_overview", "long_opportunity", "short_opportunity", "mtf_regime_full")):
            raise ValueError("ICON_COVERAGE_FAILED")
        print("ICON_BOUND", json.dumps(counts), flush=True)
    rows = []
    for index, (name, card) in enumerate(cards, 1):
        if validate_approval(expected_cadence="15m-5m") != approval:
            print("APPROVAL_CHANGED", flush=True)
            return 2
        current = FeishuConfig.load(Path("/root/.quant-v080/feishu.json"), expected_sha256=approval.feishu_config_sha256)
        if current != config:
            print("CONFIG_CHANGED", flush=True)
            return 2
        delivery_uuid = round_uuid(out.name, candidate, name)
        attempt = out / f"{index:02d}-{name}.json"
        with attempt.open("x") as f:
            json.dump({"case": name, "status": "ATTEMPTED", "uuid": delivery_uuid}, f)
            f.flush()
            os.fsync(f.fileno())
        status, outcome = post_json(host, port, context, MESSAGES_PATH + "?" + urlencode({"receive_id_type": config.receive_id_type}),
                                    interactive_request(card, config.receive_id, delivery_uuid), token=token)
        row = {"case": name, "uuid": delivery_uuid, "payload_sha256": hashlib.sha256(json.dumps(card, ensure_ascii=False, sort_keys=True).encode()).hexdigest(), **status_row(status, outcome)}
        attempt.write_text(json.dumps(row, indent=2) + "\n")
        rows.append(row)
        print(json.dumps(row), flush=True)
        if row["status"] != "PROVIDER_ACK":
            break
    report = {"candidate": candidate, "round": out.name, "custom_icons": bool(any(custom_icon_counts.values())), "icon_uploads_this_round": upload_icons, "custom_icon_counts": custom_icon_counts, "attempts": len(rows), "provider_acks": sum(r["status"] == "PROVIDER_ACK" for r in rows),
              "callback": "NOT_RUN", "patch": "NOT_RUN", "mobile_visual": "PENDING", "cases": rows}
    (out / "LIVE_VISUAL_RECEIPT.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["provider_acks"] == 6 else 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-visual-only", action="store_true", required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--upload-icons", action="store_true")
    args = parser.parse_args()
    try:
        sys.exit(run(args.out_dir, upload_icons=args.upload_icons))
    except Exception as exc:  # noqa: BLE001 - QA entrypoint reports a redacted error class
        print("BLOCKED:", type(exc).__name__, flush=True)
        sys.exit(2)
