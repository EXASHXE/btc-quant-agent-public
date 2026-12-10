#!/usr/bin/env python3
"""Local-only QUANT endpoint for Hermes' existing Feishu WebSocket."""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
from pathlib import Path

from run_feishu_long_connection import (
    _build_sandbox_gateway,
    _lock_single_consumer,
    _read_private_file,
)
from run_feishu_production_gateway import build_production_gateway
from sandbox_canary import SandboxCanary

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.feishu_interaction import FeishuEnvironmentRouter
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
    parser.add_argument("--socket", default=None)
    parser.add_argument("--runtime-config", default=os.environ.get("QUANT_RUNTIME_CONFIG"))
    parser.add_argument("--credentials-dir", default=os.environ.get("CREDENTIALS_DIRECTORY"))
    parser.add_argument("--sandbox-canary-config")
    parser.add_argument("--sandbox-canary-worker", action="store_true")
    args = parser.parse_args(argv)
    try:
        runtime_paths = None
        if args.runtime_config:
            from quant_runtime import RuntimeConfig, RuntimePaths
            runtime_paths = RuntimePaths.from_config(RuntimeConfig.from_file(args.runtime_config))
        socket_arg = args.socket
        if not socket_arg:
            if runtime_paths is not None and runtime_paths.hermes is not None:
                socket_arg = str(runtime_paths.hermes.callback_socket)
            else:
                raise BridgeError("FEISHU_UNIFIED_SOCKET_MISSING")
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
        if (type(production) is not dict or type(production.get("enabled")) is not bool
                or (not production["enabled"] and production.keys() != {"enabled"})):
            raise BridgeError("FEISHU_UNIFIED_PRODUCTION_CONFIG")
        sandbox = envs["sandbox"]
        if type(sandbox) is not dict or type(sandbox.get("enabled")) is not bool:
            raise BridgeError("FEISHU_UNIFIED_CONFIG")
        if not config["enabled"] or not (sandbox["enabled"] or production["enabled"]):
            LOG.warning("FEISHU_UNIFIED_DEFAULT_OFF")
            return 0
        if type(config["app_id"]) is not str or APP_ID.fullmatch(config["app_id"]) is None:
            raise BridgeError("FEISHU_UNIFIED_APP")
        clock = SystemClock()
        credentials = absolute_path(args.credentials_dir or "")
        gateways, keys = {}, {}
        canary = None
        if args.sandbox_canary_config:
            if os.environ.get("TRADE_MODE", "DISABLED") != "DISABLED" or "TRADE_API_KEY" in os.environ:
                raise BridgeError("SANDBOX_CANARY_TRADE_BOUNDARY")
            canary_path = absolute_path(args.sandbox_canary_config)
            if config_path != canary_path.with_name("ingress.json"):
                raise BridgeError("SANDBOX_CANARY_INGRESS_BINDING")
            canary = SandboxCanary.parse(canary_path, _read_private_file(canary_path))
            canary.match_ingress(config["app_id"], sandbox)
        elif args.sandbox_canary_worker:
            raise BridgeError("SANDBOX_CANARY_CONFIG")
        if sandbox["enabled"]:
            sandbox_route = canary.env if canary is not None else sandbox
            if (type(sandbox.get("home_chat_id")) is not str
                    or CHAT_ID.fullmatch(sandbox["home_chat_id"]) is None
                    or sandbox.get("radar_state", sandbox.get("state")) != sandbox.get("state")):
                raise BridgeError("FEISHU_UNIFIED_SANDBOX_CONFIG")
            state = absolute_path(sandbox.get("state"))
            market = absolute_path(sandbox_route.get("source_market_state"))
            pairing_policy = absolute_path(sandbox.get("pairing_policy"))
            if (any(path.resolve() != path for path in (state, market, pairing_policy, config_path))
                    or pairing_policy.parent != config_path.parent
                    or state.is_relative_to(market) or market.is_relative_to(state)):
                raise BridgeError("FEISHU_UNIFIED_STATE_ISOLATION")
            if production["enabled"]:
                # A live production journal and writable workspace cannot overlap Sandbox.
                sandbox_paths = [state, market]
                prod_state = absolute_path(production["state"]) if "state" in production else (runtime_paths.operator if runtime_paths is not None else absolute_path(None))
                prod_ws = absolute_path(production["workspace_state"]) if "workspace_state" in production else (runtime_paths.workspace if runtime_paths is not None else absolute_path(None))
                prod_paths = [prod_state, prod_ws]
                if canary is not None and runtime_paths is not None:
                    prod_paths.append(runtime_paths.radar)
                if any(a.is_relative_to(b) or b.is_relative_to(a) for a in sandbox_paths for b in prod_paths):
                    raise BridgeError("FEISHU_UNIFIED_STATE_ISOLATION")
            gateway, key, _, _ = _build_sandbox_gateway(
                sandbox_route, credentials_dir=credentials, clock=clock,
                config_path=config_path, config_raw=raw, unified_app_id=config["app_id"],
                canary=canary, canary_worker=args.sandbox_canary_worker,
            )
            if args.sandbox_canary_worker:
                canary.load_feishu()
                lock_fd = _lock_single_consumer(canary.ledger.with_suffix(".lock"))
                try:
                    client = gateway.client05
                    if not client.authorized() or not client.ledger.exists() or not client.workspace.has_work():
                        LOG.warning("SANDBOX_CANARY_NO_ADMITTED_WORK")
                        return 2
                    client.tick(signing_key=gateway._action_key)
                finally:
                    os.close(lock_fd)
                return 0
            gateways["sandbox"], keys["sandbox"] = gateway, key
        if production["enabled"]:
            gateway, key = build_production_gateway(
                production, credentials_dir=credentials, clock=clock,
                config_path=config_path, config_raw=raw, app_id=config["app_id"],
                runtime_paths=runtime_paths,
            )
            gateways["production"], keys["production"] = gateway, key
        all_keys = [value for gateway in gateways.values()
                    for value in (gateway._gateway_key, gateway._action_key)]
        if len(set(all_keys)) != len(all_keys):
            raise BridgeError("FEISHU_UNIFIED_KEYS_REUSED")
        router = FeishuEnvironmentRouter(
            gateways=gateways, gateway_keys=keys,
            enabled={name: True for name in gateways}, clock_ms=lambda: clock.sample().wall_ms,
        )
        if production["enabled"]:
            serve(Path(socket_arg), router, workspace_tick=gateways["production"].service_workspace)
        else:
            serve(Path(socket_arg), router)
        return 0
    except (BridgeError, ValueError, OSError, sqlite3.Error) as exc:
        LOG.error("FEISHU_UNIFIED_STARTUP_BLOCKED reason=%s", exc.code if isinstance(exc, BridgeError) else type(exc).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
