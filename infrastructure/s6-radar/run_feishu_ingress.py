"""Receive authenticated Feishu v2 events from the local trusted gateway."""

import argparse
import json
import os
import re
import sqlite3
import ssl
import time
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from quant_agent_bridge.account_context_provider import readonly_risk_center_provider
from quant_agent_bridge.cli import product_facade
from quant_agent_bridge.client05_interaction import Client05Interaction
from quant_agent_bridge.event_llm_gate import EventAdvisoryPolicy
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_interaction import (
    GATEWAY_BODY_LIMIT,
    FeishuGatewayIngress,
    FeishuInteraction,
)
from quant_agent_bridge.feishu_sender import build_feishu_patch_transport
from quant_agent_bridge.hermes_adapter import OPEN_ID
from quant_agent_bridge.hermes_runs_client import (
    FEISHU_ACTION_KEY,
    FEISHU_GATEWAY_KEY,
    hermes_loopback_advisory_backend,
    hermes_market_review_backend,
    scoped_credential,
)
from quant_agent_bridge.manual_journal import JOURNAL_DB_NAME
from quant_agent_bridge.opportunity_watchlist import WATCHLIST_DB
from quant_agent_bridge.outbox import card_update_anchor_created_ms_lookup
from quant_agent_bridge.read_projection import PrivateReadProjectionV1
from quant_agent_bridge.trade_memory import TRADE_MEMORY_DB
from quant_core.exchange_history import EXCHANGE_HISTORY_DB
from quant_core.radar_runtime import radar_state_path
from quant_transport.clock import SystemClock
from quant_transport.http_entity import json_body
from quant_transport.layer2 import Layer2Policy
from quant_transport.routes import require
from quant_transport.scope import absolute_path, fields, protected_file

INGRESS_PATH = "/v1/feishu/events"
SIG_HEADERS = ("X-Quant-Gateway-Timestamp", "X-Quant-Gateway-Nonce", "X-Quant-Gateway-Signature")


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != INGRESS_PATH:
            self._respond(404, {"error": "NOT_FOUND"})
            return
        lengths = self.headers.get_all("Content-Length", [])
        signed = [self.headers.get_all(name, []) for name in SIG_HEADERS]
        if (len(lengths) != 1 or not re.fullmatch(r"[1-9][0-9]{0,4}", lengths[0])
                or int(lengths[0]) > GATEWAY_BODY_LIMIT or self.headers.get("Transfer-Encoding") is not None
                or any(len(values) != 1 for values in signed)
                or self.headers.get_content_type() != "application/json"):
            self._respond(400, {"error": "FEISHU_GATEWAY_ENVELOPE_INVALID"})
            return
        length = int(lengths[0])
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                self._respond(403, {"error": "FEISHU_GATEWAY_UNAUTHORIZED"})
                return
            if self.server.authorized() is not True:
                self._respond(503, {"error": "CONFIG_RELOAD_REQUIRED"})
                return
            result = self.server.ingress.handle(
                body, timestamp=signed[0][0], nonce=signed[1][0], signature=signed[2][0],
            )
        except BridgeError as exc:
            status = 409 if exc.code == "FEISHU_GATEWAY_REPLAY" else 403
            self._respond(status, {"error": exc.code})
        except (OSError, ValueError, sqlite3.Error):
            self._respond(503, {"error": "FEISHU_GATEWAY_UNAVAILABLE"})
        else:
            self._respond(200, result)

    def _respond(self, status, data):
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class IngressServer(HTTPServer):
    def __init__(self, port, *, ingress, tls, authorized, workspace_tick=None):
        self.ingress, self.tls, self.authorized = ingress, tls, authorized
        self.last_workspace_tick = 0.0
        self.workspace_tick = workspace_tick
        super().__init__(("127.0.0.1", port), _Handler)

    def service_actions(self):
        now = time.monotonic()
        if self.workspace_tick is not None and now - self.last_workspace_tick >= 0.5:
            self.last_workspace_tick = now
            self.workspace_tick()

    def get_request(self):
        stream, peer = super().get_request()
        try:
            stream.settimeout(5)
            return self.tls.wrap_socket(stream, server_side=True), peer
        except OSError:
            stream.close()
            raise

    def handle_error(self, *_):
        # Transport errors can contain request metadata.
        pass


def protected_config_current(config_path, raw, policy):
    """Keep the startup authority valid until the Owner restarts the service."""
    try:
        if protected_file(config_path, root_owned=True) != raw:
            return False
        if policy.enabled:
            approval = protected_file(absolute_path(policy.approval_path), root_owned=True)
            return sha256(approval).hexdigest() == policy.approval_sha256
    except (OSError, ValueError):
        return False
    return True




def _validate_client05_advisory_config(ai):
    optional = "".join(
        f" {key}" for key in ("max_hermes_session_tokens", "max_hermes_session_input_tokens")
        if type(ai) is dict and key in ai
    )
    return fields(ai, "provider fast_model deep_model" + optional, "FEISHU_GATEWAY_CONFIG")


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        config_path = absolute_path(str(args.config))
        raw = protected_file(config_path, root_owned=True)
        config = json_body(raw)
        require(type(config) is dict and type(config.get("enabled")) is bool, "FEISHU_GATEWAY_CONFIG")
        if not config["enabled"]:
            print("FEISHU_GATEWAY_DEFAULT_OFF")
            return 0
        required = "enabled port state pairing_policy recipient_open_id tls_certificate layer2"
        optional_fields = ("radar_state", "enable_unified_callbacks", "enable_client05", "client05_advisory",
                           "enable_client07_workspace", "feishu_card_update", "enable_v6_terminal")
        extras = "".join(f" {name}" for name in optional_fields if name in config)
        fields(config, required + extras, "FEISHU_GATEWAY_CONFIG")
        enable_unified_callbacks = config.get("enable_unified_callbacks", False)
        enable_client05 = config.get("enable_client05", False)
        require(type(enable_unified_callbacks) is bool and type(enable_client05) is bool,
                "FEISHU_GATEWAY_CONFIG")
        enable_workspace = config.get("enable_client07_workspace", False)
        require(type(enable_workspace) is bool and (not enable_workspace or enable_client05), "FEISHU_GATEWAY_CONFIG")
        enable_v6_terminal = config.get("enable_v6_terminal", False)
        require(type(enable_v6_terminal) is bool and (not enable_v6_terminal or enable_workspace),
                "FEISHU_GATEWAY_CONFIG")
        require("client05_advisory" not in config or enable_client05, "FEISHU_GATEWAY_CONFIG")
        port, recipient = config["port"], config["recipient_open_id"]
        require(type(port) is int and 1024 <= port <= 65535 and type(recipient) is str and OPEN_ID.fullmatch(recipient),
                "FEISHU_GATEWAY_CONFIG")
        state = absolute_path(config["state"])
        radar = absolute_path(config["radar_state"]) if "radar_state" in config else radar_state_path(state)
        policy = Layer2Policy.parse(config["layer2"])
        clock = SystemClock()
        def clock_ms():
            return clock.sample().wall_ms

        update_cfg = config.get("feishu_card_update")
        update_transport = update_config_path = update_config_sha256 = None
        if update_cfg is not None:
            require(enable_workspace and type(update_cfg) is dict and type(update_cfg.get("enabled")) is bool,
                    "FEISHU_GATEWAY_CONFIG")
            if update_cfg["enabled"]:
                fields(update_cfg, "enabled feishu_config_path feishu_config_sha256", "FEISHU_GATEWAY_CONFIG")
                update_config_path = absolute_path(update_cfg["feishu_config_path"])
                update_config_sha256 = update_cfg["feishu_config_sha256"]
                require(isinstance(update_config_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", update_config_sha256) is not None,
                        "FEISHU_GATEWAY_CONFIG")
                update_transport = build_feishu_patch_transport(
                    clock_ms=clock_ms,
                    original_created_ms_lookup=card_update_anchor_created_ms_lookup(state),
                )
            else:
                fields(update_cfg, "enabled", "FEISHU_GATEWAY_CONFIG")
        credentials = absolute_path(os.environ.get("CREDENTIALS_DIRECTORY", ""))
        facade = product_facade(state)
        projection = PrivateReadProjectionV1(
            authorized_recipient=recipient, account_cache_path=radar / "account_context.sqlite",
            exchange_history_path=radar / EXCHANGE_HISTORY_DB, manual_journal_path=radar / JOURNAL_DB_NAME,
            watchlist_path=radar / WATCHLIST_DB, scorecard_path=radar / "prospective_scorecard.sqlite",
            trade_memory_path=radar / TRADE_MEMORY_DB, layer2_policy=policy, clock=clock,
        )
        interaction = FeishuInteraction(
            policy=absolute_path(config["pairing_policy"]), facade=facade, watchlist=projection.watchlist,
            journal=projection.journal, memory=projection.memory, market_context=facade.market_context,
            private_projection=projection,
        )
        def authorized():
            return protected_config_current(config_path, raw, policy)

        client05 = None
        if enable_client05:
            ai = config.get("client05_advisory")
            candidate_backend = market_backend = None
            advisory_policy = EventAdvisoryPolicy(advisory_version="v2")
            if ai is not None:
                _validate_client05_advisory_config(ai)
                advisory_policy = EventAdvisoryPolicy(
                    enabled=True, advisory_version="v2", native_provider=ai["provider"],
                    model_requested=ai["fast_model"],
                    max_hermes_session_tokens=ai.get("max_hermes_session_tokens", 32_768),
                    max_hermes_session_input_tokens=ai.get("max_hermes_session_input_tokens"),
                    fast_model_requested=ai["fast_model"], strong_model_requested=ai["deep_model"],
                )
                candidate_backend = hermes_loopback_advisory_backend(credentials, ai["provider"])
                market_backend = hermes_market_review_backend(credentials, ai["provider"])
            risk_provider = readonly_risk_center_provider(
                radar / "account_context.sqlite",
                policy,
                clock=clock,
                authorized=authorized,
            )
            client05 = Client05Interaction(
                interaction, clock_ms=clock_ms, policy=advisory_policy, ledger=radar / "client05_reviews.sqlite",
                candidate_backend=candidate_backend, market_backend=market_backend, authorized=authorized,
                enable_workspace=enable_workspace, enable_v6_terminal=enable_v6_terminal,
                risk_provider=risk_provider,
                update_transport=update_transport, update_config_path=update_config_path,
                update_config_sha256=update_config_sha256,
            )
        ingress = FeishuGatewayIngress(
            interaction, nonce_store=radar / "feishu_gateway_nonces.sqlite",
            gateway_key=scoped_credential(credentials, FEISHU_GATEWAY_KEY),
            action_key=scoped_credential(credentials, FEISHU_ACTION_KEY), clock_ms=clock_ms,
            allow_unified_callbacks=enable_unified_callbacks, client05=client05,
        )
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(absolute_path(config["tls_certificate"]), credentials / "quant-feishu-ingress-tls-key")
        with IngressServer(
            port, ingress=ingress, tls=tls, authorized=authorized,
            workspace_tick=ingress.service_workspace if enable_workspace else None,
        ) as server:
            server.serve_forever()
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(getattr(exc, "code", "FEISHU_GATEWAY_UNAVAILABLE"))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
