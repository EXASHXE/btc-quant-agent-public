#!/usr/bin/env python3
"""Preview or send one explicitly approved sandbox V6 overview card."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from quant_agent_bridge import native_card_ui
from quant_agent_bridge.cli import product_facade
from quant_agent_bridge.client05_cards import render_overview
from quant_agent_bridge.client05_interaction import bind_actions, capture_latest, overview_binding
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_agent_bridge.hermes_adapter import paired_senders
from quant_transport.clock import SystemClock
from quant_transport.http_entity import json_body
from quant_transport.scope import absolute_path, protected_file


class SandboxFeishuSender(FeishuSender):
    @staticmethod
    def _native_radar_enabled(config):
        return True

    def send_market_summary(self, *args, **kwargs):
        from quant_agent_bridge import client05_cards, client05_interaction

        original_bind = client05_interaction.bind_actions
        original_render = client05_cards.render_overview

        def sandbox_bind(*bind_args, **bind_kwargs):
            bind_kwargs["environment_id"] = "sandbox"
            bind_kwargs["expected_chat_id"] = self.home_chat_id
            return original_bind(*bind_args, **bind_kwargs)

        def sandbox_render(*render_args, **render_kwargs):
            render_kwargs["center"] = True
            render_kwargs["risk"] = True
            render_kwargs["notice"] = "Sandbox · 交互验收 · 独立状态 · 行情快照只读"
            return original_render(*render_args, **render_kwargs)

        with (
            patch.object(client05_interaction, "bind_actions", sandbox_bind),
            patch.object(client05_cards, "render_overview", sandbox_render),
        ):
            return super().send_market_summary(*args, **kwargs)


def _read_secret(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
            or info.st_nlink != 1
        ):
            raise BridgeError("SANDBOX_CREDENTIAL_INVALID")
        data = os.read(fd, 4097)
        if len(data) != info.st_size or len(data) != 32:
            raise BridgeError("SANDBOX_CREDENTIAL_INVALID")
        return data
    finally:
        os.close(fd)


def provider_acknowledged(outcome: dict) -> bool:
    """Accept only a terminal provider-ACK result with its provider message ID."""
    return (
        type(outcome) is dict
        and outcome.get("status") in {"SENT", "ALREADY_SENT"}
        and outcome.get("delivery_status") == "SENT"
        and isinstance(outcome.get("message_id"), str)
        and bool(outcome["message_id"])
    )


def inspection_delivery_identity(config_sha, inspection_id=None):
    """Explicit Owner-approved resend, in the same Sandbox ACK ledger."""
    if inspection_id is None:
        return config_sha
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", inspection_id):
        raise BridgeError("SANDBOX_INSPECTION_ID_INVALID")
    return hashlib.sha256(
        f"QUANT_SANDBOX_OWNER_INSPECTION_V1:{config_sha}:{inspection_id}".encode()
    ).hexdigest()


def bind_sender_icon_registry(config_path):
    """Resolve the same sibling registry as unified ingress, for both preview and send."""
    registry = config_path.parent / "icons.json"
    if registry.is_file():
        os.environ[native_card_ui.ICON_REGISTRY_ENV] = str(registry)
    return native_card_ui.icon_registry_status()["ai"]["mode"]


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--feishu-config", type=Path, default=Path("/root/.quant-v080/feishu.json"))
    parser.add_argument(
        "--credentials-dir", type=Path, default=Path("/root/.quant-v6-sandbox/credentials")
    )
    parser.add_argument("--inspection-id", help="Explicit one-time Owner inspection request")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--send", action="store_true")
    args = parser.parse_args(argv)
    if args.preview == args.send:
        print("SELECT_EXACTLY_ONE_OF_PREVIEW_OR_SEND")
        return 2
    if os.environ.get("TRADE_MODE", "DISABLED") != "DISABLED" or os.environ.get("TRADE_API_KEY"):
        print("TRADE_BOUNDARY_INVALID")
        return 2

    config_path = absolute_path(str(args.config))
    config_raw = protected_file(config_path, root_owned=True)
    config = json_body(config_raw)
    bind_sender_icon_registry(config_path)
    if (
        config.get("schema")
        not in {"QUANT_FEISHU_DUAL_ENV_RELAY_V1", "QUANT_FEISHU_UNIFIED_INGRESS_V1"}
        or config.get("enabled") is not True
    ):
        print("SANDBOX_RELAY_DEFAULT_OFF")
        return 2
    env = config["environments"]["sandbox"]
    if (
        env.get("enabled") is not True
        or config["environments"]["production"].get("enabled") is not False
    ):
        print("SANDBOX_ENVIRONMENT_NOT_ISOLATED")
        return 2

    state = absolute_path(env["state"])
    source_state = absolute_path(env["source_market_state"])
    if state == source_state or state in source_state.parents or source_state in state.parents:
        print("SANDBOX_STATE_SEPARATION_INVALID")
        return 2
    policy_path = absolute_path(env["pairing_policy"])
    policy_raw = protected_file(policy_path, root_owned=True)
    if env["recipient_open_id"] not in paired_senders(policy_path):
        print("SANDBOX_OWNER_NOT_PAIRED")
        return 2
    action_key = _read_secret(absolute_path(str(args.credentials_dir)) / "feishu-action-key")
    feishu_path = absolute_path(str(args.feishu_config))
    feishu_raw = protected_file(feishu_path, root_owned=True)
    feishu = json_body(feishu_raw)
    if (
        feishu.get("receive_id_type") != "chat_id"
        or feishu.get("receive_id") != env["home_chat_id"]
        or (
            config.get("schema") == "QUANT_FEISHU_UNIFIED_INGRESS_V1"
            and feishu.get("app_id") != config.get("app_id")
        )
    ):
        print("SANDBOX_DESTINATION_MISMATCH")
        return 2

    source = product_facade(source_state)
    facade = SimpleNamespace(
        state=state,
        public_history_path=source_state / "public_history_4h.json",
        latest_cards=source.latest_cards,
        card_detail=source.card_detail,
        episode_history=source.episode_history,
    )
    capture_context = SimpleNamespace(facade=facade, market_context=source.market_context)
    captured = capture_latest(capture_context)
    view = captured.view
    binder = bind_actions(
        "overview",
        overview_binding(view),
        chat_id=env["home_chat_id"],
        sender_open_id=env["recipient_open_id"],
        signing_key=action_key,
        symbol=view.configured_symbols[0],
        environment_id="sandbox",
        expected_chat_id=env["home_chat_id"],
    )
    rendered = render_overview(
        view, action=binder, center=True, risk=True, notice="Sandbox · 交互验收 · 独立状态 · 行情快照只读"
    )
    evidence = state / "outbox" / "sandbox-overview-preview.json"
    evidence.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    evidence.write_text(
        json.dumps(rendered, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8"
    )
    os.chmod(evidence, 0o600)

    if args.preview:
        print(
            json.dumps(
                {
                    "status": "PREVIEW_READY",
                    "environment": "sandbox",
                    "card_sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                    "button_count": sum(1 for _ in _buttons(rendered)),
                    "preview_path": str(evidence),
                    "production_enabled": False,
                    "trade_mode": "DISABLED",
                },
                sort_keys=True,
            )
        )
        return 0

    config_sha = hashlib.sha256(config_raw).hexdigest()
    delivery_identity = inspection_delivery_identity(config_sha, args.inspection_id)
    policy_sha = hashlib.sha256(policy_raw).hexdigest()
    feishu_sha = hashlib.sha256(feishu_raw).hexdigest()

    def authorized():
        try:
            return (
                hashlib.sha256(protected_file(config_path, root_owned=True)).hexdigest()
                == config_sha
                and hashlib.sha256(protected_file(policy_path, root_owned=True)).hexdigest()
                == policy_sha
                and hashlib.sha256(protected_file(feishu_path, root_owned=True)).hexdigest()
                == feishu_sha
            )
        except (OSError, ValueError):
            return False

    clock = SystemClock()
    clock_ms = lambda: clock.sample().wall_ms
    sender = SandboxFeishuSender(
        facade,
        config_path=feishu_path,
        client05=True,
        client05_audience=env["recipient_open_id"],
        client05_signing_key=action_key,
    )
    sender.home_chat_id = env["home_chat_id"]
    outcome = sender.send_market_summary(
        view,
        config_identity_sha256=delivery_identity,
        expected_receive_id=env["home_chat_id"],
        expected_config_sha256=feishu_sha,
        authorized=authorized,
        clock_ms=clock_ms,
        deadline_ms=view.tick_ms + 4 * 60 * 60 * 1000,
    )
    message_id = outcome.get("message_id")
    delivery_status = outcome.get("delivery_status")
    provider_ack = provider_acknowledged(outcome)
    print(
        json.dumps(
            {
                "status": outcome.get("status"),
                "delivery_status": delivery_status,
                "provider_ack": provider_ack,
                "environment": "sandbox",
                "message_id_sha256": hashlib.sha256(message_id.encode()).hexdigest()
                if isinstance(message_id, str)
                else None,
                "trade_mode": "DISABLED",
                "native_card_patch": False,
                "hermes_ai": False,
                "production_enabled": False,
            },
            sort_keys=True,
        )
    )
    return 0 if provider_ack else 2


def _buttons(card):
    if isinstance(card, dict):
        if card.get("tag") == "button":
            yield card
        for value in card.values():
            yield from _buttons(value)
    elif isinstance(card, list):
        for value in card:
            yield from _buttons(value)


if __name__ == "__main__":
    raise SystemExit(main())
