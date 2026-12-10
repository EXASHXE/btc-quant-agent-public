#!/usr/bin/env python3
"""Preview or send one explicitly approved sandbox V6 overview card."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox_canary import SandboxCanary, inspection_delivery_identity

from quant_agent_bridge import v6_ui as native_card_ui
from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.cli import product_facade
from quant_agent_bridge.client05_interaction import capture_latest
from quant_agent_bridge.feishu_environment import (
    bind_actions,
    overview_binding,
)
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_agent_bridge.hermes_adapter import paired_senders
from quant_agent_bridge.market_summary_view import SUMMARY_MAX_AGE_MS
from quant_agent_bridge.publication_manifest import MANIFEST_DB_NAME
from quant_agent_bridge.v6_cards import render_overview
from quant_core.cli import state_path
from quant_transport.clock import SystemClock
from quant_transport.http_entity import json_body
from quant_transport.scope import absolute_path, protected_file


class SandboxFeishuSender(FeishuSender):
    canary = False

    @staticmethod
    def _native_radar_enabled(config):
        return True

    def send_market_summary(self, *args, **kwargs):
        from quant_agent_bridge import feishu_environment, v6_cards

        original_bind = feishu_environment.bind_actions
        original_render = v6_cards.render_overview

        def sandbox_bind(*bind_args, **bind_kwargs):
            bind_kwargs["environment_id"] = "sandbox"
            bind_kwargs["expected_chat_id"] = self.home_chat_id
            return original_bind(*bind_args, **bind_kwargs)

        def sandbox_render(*render_args, **render_kwargs):
            render_kwargs["center"] = True
            render_kwargs["risk"] = True
            render_kwargs["notice"] = "Sandbox · 交互验收 · 独立状态 · 行情快照只读"
            render_kwargs["compact_patch_receipts"] = self.canary
            return original_render(*render_args, **render_kwargs)

        with (
            patch.object(feishu_environment, "bind_actions", sandbox_bind),
            patch.object(v6_cards, "render_overview", sandbox_render),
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


def bind_sender_icon_registry(config_path):
    """Resolve the same sibling registry as unified ingress, for both preview and send."""
    registry = config_path.parent / "icons.json"
    if registry.is_file():
        os.environ[native_card_ui.ICON_REGISTRY_ENV] = str(registry)
    return native_card_ui.icon_registry_status()["ai"]["mode"]


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--feishu-config", type=Path, default=state_path() / "feishu.json")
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
    canary = None
    ingress_path = ingress_sha = None
    if "advisory" in env or "card_update" in env:
        if "TRADE_API_KEY" in os.environ:
            print("TRADE_BOUNDARY_INVALID")
            return 2
        canary = SandboxCanary.parse(config_path, config_raw)
        if args.inspection_id != canary.inspection_id:
            print("SANDBOX_INSPECTION_ID_MISMATCH")
            return 2
        ingress_path = config_path.with_name("ingress.json")
        ingress_raw = protected_file(ingress_path, root_owned=True)
        ingress = json_body(ingress_raw)
        if (type(ingress) is not dict or ingress.get("schema") != config["schema"]
                or ingress.get("enabled") is not True or type(ingress.get("environments")) is not dict):
            raise BridgeError("SANDBOX_CANARY_INGRESS_BINDING")
        canary.match_ingress(ingress.get("app_id"), ingress["environments"].get("sandbox"))
        ingress_sha = hashlib.sha256(ingress_raw).hexdigest()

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
    if canary is not None and args.send and (anchor := canary.anchor()) is not None:
        return print_outcome({"status": "ALREADY_SENT", "delivery_status": "SENT",
                              "message_id": anchor["message_id"]})
    if canary is not None:
        canary.require_sealed_snapshot()
    action_key = _read_secret(absolute_path(str(args.credentials_dir)) / (
        "quant-feishu-sandbox-action-key" if canary is not None else "feishu-action-key"))
    feishu_path = canary.feishu_path if canary is not None else absolute_path(str(args.feishu_config))
    feishu_raw = protected_file(feishu_path, root_owned=True)
    feishu = json_body(feishu_raw)
    if canary is not None:
        canary.load_feishu()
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
        publication_manifest_path=(source_state if canary is not None else state) / MANIFEST_DB_NAME,
        latest_cards=source.latest_cards,
        card_detail=source.card_detail,
        episode_history=source.episode_history,
    )
    capture_context = SimpleNamespace(facade=facade, market_context=source.market_context)
    captured = capture_latest(capture_context)
    view = captured.view
    clock = SystemClock()
    clock_ms = lambda: clock.sample().wall_ms
    if canary is not None and not canary.ready(captured, clock_ms()):
        print("SANDBOX_CANARY_SNAPSHOT_NOT_READY_OR_STALE")
        return 2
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
        view, action=binder, center=True, risk=True, notice="Sandbox · 交互验收 · 独立状态 · 行情快照只读",
        sandbox_canary=canary is not None,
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
                and (ingress_path is None or hashlib.sha256(
                    protected_file(ingress_path, root_owned=True)).hexdigest() == ingress_sha)
            )
        except (OSError, ValueError):
            return False

    sender = SandboxFeishuSender(
        facade,
        config_path=feishu_path,
        client05=True,
        client05_audience=env["recipient_open_id"],
        client05_signing_key=action_key,
    )
    sender.home_chat_id = env["home_chat_id"]
    sender.canary = canary is not None
    outcome = sender.send_market_summary(
        view,
        config_identity_sha256=delivery_identity,
        expected_receive_id=env["home_chat_id"],
        expected_config_sha256=feishu_sha,
        authorized=authorized,
        clock_ms=clock_ms,
        deadline_ms=(view.as_of_ms + SUMMARY_MAX_AGE_MS if canary is not None
                     else view.tick_ms + 4 * 60 * 60 * 1000),
    )
    return print_outcome(outcome)


def print_outcome(outcome):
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
