#!/usr/bin/env python3
"""Local-only QUANT endpoint for Hermes' existing Feishu WebSocket."""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
from pathlib import Path

from run_feishu_long_connection import _build_sandbox_gateway, _read_private_file

from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_environment import FeishuEnvironmentRouter
from quant_agent_bridge.feishu_unified_ingress import APP_ID, CHAT_ID, serve
from quant_transport.clock import SystemClock
from quant_transport.http_entity import json_body
from quant_transport.scope import absolute_path

SCHEMA = "QUANT_FEISHU_UNIFIED_INGRESS_V1"
LOG = logging.getLogger("quant.feishu.unified")


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--config", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--credentials-dir", default=os.environ.get("CREDENTIALS_DIRECTORY"))
    args = parser.parse_args(argv)
    try:
        config_path = absolute_path(args.config)
        raw = _read_private_file(config_path)
        config = json_body(raw)
        if (type(config) is not dict
                or config.keys() != {"schema", "enabled", "app_id", "environments"}
                or config["schema"] != SCHEMA or type(config["enabled"]) is not bool):
            raise BridgeError("FEISHU_UNIFIED_CONFIG")
        envs = config["environments"]
        if type(envs) is not dict or not {"sandbox"} <= envs.keys() <= {"sandbox", "production"}:
            raise BridgeError("FEISHU_UNIFIED_CONFIG")
        production = envs.get("production", {"enabled": False})
        if type(production) is not dict or production.keys() != {"enabled"} or production["enabled"] is not False:
            raise BridgeError("FEISHU_UNIFIED_PRODUCTION_OFF")
        sandbox = envs["sandbox"]
        if type(sandbox) is not dict or type(sandbox.get("enabled")) is not bool:
            raise BridgeError("FEISHU_UNIFIED_CONFIG")
        if not config["enabled"] or not sandbox["enabled"]:
            LOG.warning("FEISHU_UNIFIED_DEFAULT_OFF")
            return 0
        if (
            type(config["app_id"]) is not str or APP_ID.fullmatch(config["app_id"]) is None
            or type(sandbox.get("home_chat_id")) is not str
            or CHAT_ID.fullmatch(sandbox["home_chat_id"]) is None
            or sandbox.get("radar_state", sandbox.get("state")) != sandbox.get("state")
        ):
            raise BridgeError("FEISHU_UNIFIED_SANDBOX_CONFIG")
        state = absolute_path(sandbox.get("state"))
        market = absolute_path(sandbox.get("source_market_state"))
        pairing_policy = absolute_path(sandbox.get("pairing_policy"))
        if (
            any(path.resolve() != path for path in (state, market, pairing_policy, config_path))
            or pairing_policy.parent != config_path.parent
            or state.is_relative_to(market) or market.is_relative_to(state)
        ):
            raise BridgeError("FEISHU_UNIFIED_STATE_ISOLATION")
        clock = SystemClock()
        gateway, gateway_key, _, _ = _build_sandbox_gateway(
            sandbox,
            credentials_dir=absolute_path(args.credentials_dir or ""),
            clock=clock,
            config_path=config_path,
            config_raw=raw,
            unified_app_id=config["app_id"],
        )
        router = FeishuEnvironmentRouter(
            gateways={"sandbox": gateway},
            gateway_keys={"sandbox": gateway_key},
            enabled={"sandbox": True},
            clock_ms=lambda: clock.sample().wall_ms,
        )
        serve(Path(args.socket), router)
        return 0
    except (BridgeError, ValueError, OSError, sqlite3.Error) as exc:
        LOG.error("FEISHU_UNIFIED_STARTUP_BLOCKED reason=%s", exc.code if isinstance(exc, BridgeError) else type(exc).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
