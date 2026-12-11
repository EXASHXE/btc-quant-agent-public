#!/usr/bin/env python3
"""Feishu gateway for production IPC and isolated sandbox callbacks."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import logging
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any

from relay_common import (
    _lock_single_consumer,
    _private_directory,
    _read_credential,
    _read_private_file,
    binding_current,
    load_config,
    read_app_identity,
)

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.account_context_provider import readonly_risk_center_provider
from quant_agent_bridge.advisory_types import EventAdvisoryPolicy, advisory_config
from quant_agent_bridge.cli import product_facade
from quant_agent_bridge.client05_interaction import ACTIONS, Client05Interaction
from quant_agent_bridge.feishu_interaction import (
    EnvironmentFeishuGatewayIngress,
    FeishuEnvironmentRouter,
    FeishuInteraction,
)
from quant_agent_bridge.feishu_unified_ingress import APP_ID, CHAT_ID, serve
from quant_agent_bridge.guardian_incidents import GuardianIncidentLedger
from quant_agent_bridge.hermes_adapter import OPEN_ID, paired_senders
from quant_agent_bridge.hermes_runs_client import (
    FEISHU_ACTION_KEY,
    FEISHU_GATEWAY_KEY,
    hermes_v3_backend,
)
from quant_agent_bridge.manual_journal import JOURNAL_DB_NAME
from quant_agent_bridge.opportunity_watchlist import WATCHLIST_DB
from quant_agent_bridge.production_history import HistoryRefresher
from quant_agent_bridge.production_public import ProductionPublicFacade
from quant_agent_bridge.publication_manifest import MANIFEST_DB_NAME
from quant_agent_bridge.read_projection import PrivateReadProjectionV1
from quant_agent_bridge.trade_memory import TRADE_MEMORY_DB
from quant_core.exchange_history import EXCHANGE_HISTORY_DB
from quant_core.radar_runtime import radar_state_path
from quant_transport.clock import SystemClock
from quant_transport.layer2 import Layer2Policy
from quant_transport.scope import absolute_path, fields

SCHEMA = "QUANT_FEISHU_UNIFIED_INGRESS_V1"
WS_SCHEMA = "QUANT_FEISHU_DUAL_ENV_RELAY_V1"
APP_IDENTITY_CREDENTIAL = "quant-feishu-app-identity"
SANDBOX_GATEWAY_CREDENTIAL = "quant-feishu-sandbox-gateway-key"
SANDBOX_ACTION_CREDENTIAL = "quant-feishu-sandbox-action-key"
LOG = logging.getLogger("quant.feishu.gateway")


class ReadOnlyMarketFacade:
    """Expose only immutable market-card reads while keeping all sandbox writes local."""

    __slots__ = ("_source", "_source_state", "public_history_path", "publication_manifest_path", "state")

    def __init__(self, source, sandbox_state: Path):
        self._source = source
        self.state = sandbox_state
        source_state = getattr(source, "state", None)
        self._source_state = Path(source_state) if source_state is not None else None
        self.public_history_path = self._source_state / "public_history_4h.json" if self._source_state else None
        self.publication_manifest_path = sandbox_state / MANIFEST_DB_NAME

    def public_snapshot_revision(self):
        """Cheap change detector for the staged, immutable public market source."""
        if self._source_state is None or getattr(self._source, "s9_gate", None) is not None:
            return None
        root = self._source_state
        context = root / "radar-v2" / "card-context"
        try:
            # Writable SQLite journals imply this is not a sealed snapshot.
            if any((root / ("decision.sqlite" + suffix)).exists()
                   for suffix in ("-wal", "-journal", "-shm")):
                return None
            paths = [root, root / "decision.sqlite", self.public_history_path, root / "radar-v2", context]
            if self.publication_manifest_path.parent == root:
                paths.append(self.publication_manifest_path)
            children = sorted(context.iterdir()) if context.is_dir() else []
            if len(children) > 32 or any(p.suffix != ".json" for p in children):
                return None
            revision = []
            for path in (*paths, *children):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    if path in (root, root / "decision.sqlite"):
                        return None
                    revision.append((str(path), None))
                    continue
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                    return None
                if stat.S_ISREG(info.st_mode) and info.st_mode & 0o222:
                    return None
                revision.append((str(path), info.st_dev, info.st_ino, info.st_size,
                                 info.st_mtime_ns, info.st_ctime_ns, info.st_mode))
            return tuple(revision)
        except OSError:
            return None

    def latest_cards(self, symbol=None):
        return self._source.latest_cards(symbol)

    def card_detail(self, card_id):
        return self._source.card_detail(card_id)

    def episode_history(self, episode_id, *, limit=50, before_ms=None, audit_history=False):
        return self._source.episode_history(
            episode_id, limit=limit, before_ms=before_ms, audit_history=audit_history,
        )


def _build_sandbox_gateway(env: dict[str, Any], *, credentials_dir: Path, clock: SystemClock,
                           config_path: Path, config_raw: bytes, unified_app_id: str | None = None,
                           canary=None, canary_worker=False):
    required = {
        "enabled", "state", "source_market_state", "pairing_policy", "home_chat_id",
        "recipient_open_id", "enable_client05", "enable_client07_workspace",
        "enable_v6_terminal", "enable_unified_callbacks", "layer2",
    }
    optional = {"radar_state", "advisory_v3", "event_advisory"}
    if canary is not None:
        if env != canary.env or unified_app_id != canary.app_id:
            raise BridgeError("SANDBOX_CANARY_INGRESS_BINDING")
        canary.require_sealed_snapshot()
        optional |= {"advisory", "card_update"}
    fields(env, " ".join(sorted(required)) + "".join(f" {x}" for x in optional if x in env),
           "FEISHU_RELAY_SANDBOX_CONFIG")
    if (
        env["enabled"] is not True
        or env["enable_client05"] is not True
        or env["enable_client07_workspace"] is not True
        or env["enable_v6_terminal"] is not True
        or env["enable_unified_callbacks"] is not False
        or "client05_advisory" in env
        or "feishu_card_update" in env
        or "enable_trade_callbacks" in env
        or env["layer2"] != {"enabled": False}
        or not OPEN_ID.fullmatch(env["recipient_open_id"])
        or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", env["home_chat_id"])
    ):
        raise BridgeError("FEISHU_RELAY_SANDBOX_POLICY_INVALID")

    if canary is None and advisory_config(env, default={"enabled": False}) != {"enabled": False}:
        raise BridgeError("FEISHU_RELAY_SANDBOX_POLICY_INVALID")

    state = _private_directory(absolute_path(env["state"]), create=True)
    source_state = absolute_path(env["source_market_state"])
    if not source_state.is_dir() or source_state == state or source_state in state.parents or state in source_state.parents:
        raise BridgeError("FEISHU_RELAY_STATE_SEPARATION_INVALID")
    radar = _private_directory(absolute_path(env.get("radar_state", str(state))), create=True)
    if radar != state and (radar == source_state or radar in source_state.parents or source_state in radar.parents):
        raise BridgeError("FEISHU_RELAY_STATE_SEPARATION_INVALID")

    pairing_policy = absolute_path(env["pairing_policy"])
    policy_raw = _read_private_file(pairing_policy)
    if env["recipient_open_id"] not in paired_senders(pairing_policy):
        raise BridgeError("FEISHU_RELAY_OWNER_NOT_PAIRED")
    policy_sha256 = hashlib.sha256(policy_raw).hexdigest()
    config_sha256 = hashlib.sha256(config_raw).hexdigest()

    gateway_key = _read_credential(credentials_dir, SANDBOX_GATEWAY_CREDENTIAL)
    action_key = _read_credential(credentials_dir, SANDBOX_ACTION_CREDENTIAL)
    if gateway_key == action_key:
        raise BridgeError("FEISHU_RELAY_KEYS_REUSED")

    layer2_policy = Layer2Policy.parse(env["layer2"])
    if layer2_policy.enabled:
        raise BridgeError("FEISHU_RELAY_LAYER2_MUST_REMAIN_OFF")

    # Always pass through the product facade so S9 activation and partial-state
    # checks remain enforced for both legacy and unified-app ingress.
    source = product_facade(source_state)
    facade = ReadOnlyMarketFacade(source, state)
    clock_ms = lambda: clock.sample().wall_ms
    projection = PrivateReadProjectionV1(
        authorized_recipient=env["recipient_open_id"],
        account_cache_path=radar / "account_context.sqlite",
        exchange_history_path=radar / EXCHANGE_HISTORY_DB,
        manual_journal_path=radar / JOURNAL_DB_NAME,
        watchlist_path=radar / WATCHLIST_DB,
        scorecard_path=radar / "prospective_scorecard.sqlite",
        trade_memory_path=radar / TRADE_MEMORY_DB,
        layer2_policy=layer2_policy,
        clock=clock,
    )
    interaction = FeishuInteraction(
        policy=pairing_policy,
        facade=facade,
        watchlist=projection.watchlist,
        journal=projection.journal,
        memory=projection.memory,
        market_context=source.market_context,
        private_projection=projection,
    )
    interaction.home_chat_id = env["home_chat_id"]
    interaction.environment_id = "sandbox"

    def authorized():
        return binding_current((config_path, config_sha256), (pairing_policy, policy_sha256)) and (
            canary is None or binding_current((canary.path, canary.config_sha))
        )

    client_type = Client05Interaction
    options = {}
    advisory_policy = EventAdvisoryPolicy(advisory_version="v2")
    if canary is not None:
        facade.publication_manifest_path = source_state / MANIFEST_DB_NAME
        advisory = env["advisory"]
        advisory_policy = EventAdvisoryPolicy(
            enabled=True, advisory_version="v2", daily_call_cap=1,
            native_provider=advisory["provider"], model_requested=advisory["model"],
            fast_model_requested=advisory["model"], strong_model_requested=advisory["model"],
            max_hermes_session_tokens=32_768,
        )

        from sandbox_canary import build_sandbox_canary_client_options

        client_type, options = build_sandbox_canary_client_options(
            canary, recipient_open_id=env["recipient_open_id"],
            advisory=advisory, credentials_dir=credentials_dir, clock_ms=clock_ms,
            authorized=authorized, canary_worker=canary_worker,
        )

    client05 = client_type(
        interaction,
        clock_ms=clock_ms,
        policy=advisory_policy,
        ledger=radar / "client05_reviews.sqlite" if canary is None else canary.ledger,
        candidate_backend=None,
        market_backend=None,
        authorized=authorized,
        enable_workspace=True,
        enable_v6_terminal=True,
        risk_provider=readonly_risk_center_provider(
            radar / "account_context.sqlite", layer2_policy, clock=clock, authorized=authorized,
        ),
        environment_id="sandbox",
        home_chat_id=env["home_chat_id"],
        **options,
    )
    unified_audience = None
    if unified_app_id is not None:
        def card_allowed(origin, value):
            if not authorized():
                return False
            if canary is not None:
                # Reuse the normal signed navigation handlers for the bound Sandbox card.
                surface, action = value.get("surface"), value.get("action")
                if surface == "candidate" or action not in ACTIONS.get(surface, ()):
                    return False
                capture = client05._capture_market()
                if (not client05._summary_anchor(origin) or not canary.ready(capture, clock_ms())
                        or not canary.matches_publication(capture)
                        or not client05.workspace.summary_current(origin, value, callback=True)):
                    return False
                if action in {"market_ai", "inspection_ai"}:
                    return client05._market_snapshot_current(origin, value)
                return True
            if value["surface"] == "candidate":
                card = facade.card_detail(value["snapshot"])
                return client05._candidate_anchor_current(origin, value, card=card)
            return client05._summary_anchor(origin)

        unified_audience = (unified_app_id, env["recipient_open_id"], card_allowed)
    gateway = EnvironmentFeishuGatewayIngress(
        interaction,
        home_chat_id=env["home_chat_id"],
        nonce_store=radar / "feishu_gateway_nonces.sqlite",
        gateway_key=gateway_key,
        action_key=action_key,
        clock_ms=clock_ms,
        allow_unified_callbacks=False,
        allow_trade_callbacks=False,
        client05=client05,
        unified_audience=unified_audience,
    )
    return gateway, gateway_key, env["home_chat_id"], env["recipient_open_id"]


def _trigger_radar_refresh(workspace, clock_ms):
    trigger = workspace / ".refresh_radar_trigger"
    trigger.write_text(f"{clock_ms()}\n", encoding="utf-8")
    return True


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _validate_advisory_config(advisory):
    if type(advisory) is not dict or type(advisory.get("enabled")) is not bool:
        raise BridgeError("FEISHU_PRODUCTION_ADVISORY_CONFIG")
    required = {"enabled", "provider", "fast_model", "deep_model", "v3"} if advisory["enabled"] else {"enabled"}
    optional = {"max_hermes_session_tokens", "max_hermes_session_input_tokens"} if advisory["enabled"] else set()
    if not required <= advisory.keys() <= required | optional:
        raise BridgeError("FEISHU_PRODUCTION_ADVISORY_CONFIG")


def build_production_gateway(env, *, credentials_dir, clock, config_path, config_raw, app_id, runtime_paths=None):
    required = {"enabled", "pairing_policy", "home_chat_id", "recipient_open_id", "layer2"}
    if runtime_paths is None:
        required |= {"state", "workspace_state"}
    optional = {"state", "workspace_state", "advisory", "advisory_v3", "event_advisory", "card_update"}
    if (type(env) is not dict or not required <= env.keys() or not env.keys() <= required | optional
            or env["enabled"] is not True or env["layer2"] != {"enabled": False}
            or type(env["recipient_open_id"]) is not str or not OPEN_ID.fullmatch(env["recipient_open_id"])
            or type(env["home_chat_id"]) is not str or not re.fullmatch(r"oc_[A-Za-z0-9_:-]+", env["home_chat_id"])):
        raise BridgeError("FEISHU_PRODUCTION_CONFIG")
    updates = env.get("card_update", {"enabled": False})
    if type(updates) is not dict or updates.keys() != {"enabled"} or updates["enabled"] is not False:
        raise BridgeError("FEISHU_PRODUCTION_UPDATE_CONFIG")
    advisory = advisory_config(env, default=env.get("advisory", {"enabled": False}))
    _validate_advisory_config(advisory)

    state = absolute_path(env["state"]) if "state" in env else runtime_paths.operator
    workspace = absolute_path(env["workspace_state"]) if "workspace_state" in env else runtime_paths.workspace
    pairing = absolute_path(env["pairing_policy"])
    radar = runtime_paths.radar if runtime_paths is not None else radar_state_path(state)
    if (any(x.resolve() != x for x in (state, workspace, pairing, radar))
            or not (state / "decision.sqlite").is_file()
            or not radar.is_dir() or workspace == state or workspace == radar
            or any(x.is_relative_to(workspace) or workspace.is_relative_to(x) for x in (state, radar))
            or pairing.parent != config_path.parent):
        raise BridgeError("FEISHU_PRODUCTION_STATE")
    _private_directory(state)
    _private_directory(radar)
    policy_raw = _read_private_file(pairing)
    if env["recipient_open_id"] not in paired_senders(pairing):
        raise BridgeError("FEISHU_PRODUCTION_OWNER")
    _private_directory(workspace, create=True)
    gateway_key = _read_credential(credentials_dir, FEISHU_GATEWAY_KEY)
    action_key = _read_credential(credentials_dir, FEISHU_ACTION_KEY)
    if gateway_key == action_key:
        raise BridgeError("FEISHU_PRODUCTION_KEY_REUSE")

    policy = Layer2Policy.parse(env["layer2"])
    clock_ms = lambda: clock.sample().wall_ms
    if runtime_paths is not None:
        history_path = runtime_paths.public_history
    else:
        history_path = (workspace if advisory["enabled"] else state) / "public_history_4h.json"
    facade = ProductionPublicFacade(state, history_path=history_path)
    projection = PrivateReadProjectionV1(
        authorized_recipient=env["recipient_open_id"],
        account_cache_path=workspace / "account_context.sqlite",
        exchange_history_path=workspace / EXCHANGE_HISTORY_DB,
        manual_journal_path=workspace / JOURNAL_DB_NAME,
        watchlist_path=workspace / WATCHLIST_DB,
        scorecard_path=workspace / "prospective_scorecard.sqlite",
        trade_memory_path=workspace / TRADE_MEMORY_DB,
        layer2_policy=policy, clock=clock,
    )
    interaction = FeishuInteraction(
        policy=pairing, facade=facade, watchlist=projection.watchlist,
        journal=projection.journal, memory=projection.memory,
        market_context=facade.market_context, private_projection=projection,
    )
    interaction.home_chat_id = env["home_chat_id"]
    interaction.environment_id = "production"
    config_hash, pairing_hash = _digest(config_raw), _digest(policy_raw)

    def authorized():
        return binding_current((config_path, config_hash), (pairing, pairing_hash))

    advisory_policy = EventAdvisoryPolicy(advisory_version="v2")
    v3_backend = v3_limits = None
    v3_auto_config = {"enabled": False, "poll_interval_seconds": 15,
                      "periodic_enabled": True, "material_enabled": True}
    if advisory["enabled"]:
        v3 = advisory.get("v3")
        options = {}
        from quant_agent_bridge.advisory_v3 import TIER_LIMITS
        required_v3 = {"skill_directory", "daily_call_cap", "tiers"}
        allowed_v3 = required_v3 | {"cooldown_seconds", "auto"}
        if (type(v3) is not dict or not required_v3 <= v3.keys() <= allowed_v3
                or type(v3["tiers"]) is not dict or set(v3["tiers"]) != set(TIER_LIMITS)):
            raise BridgeError("ADVISORY_V3_CONFIG")
        cooldown = v3.get("cooldown_seconds", 900)
        if type(cooldown) is not int or not 0 <= cooldown <= 86_400:
            raise BridgeError("ADVISORY_V3_COOLDOWN_CONFIG")
        auto = v3.get("auto", v3_auto_config)
        if (type(auto) is not dict
                or set(auto) != {"enabled", "poll_interval_seconds", "periodic_enabled", "material_enabled"}
                or type(auto["enabled"]) is not bool
                or type(auto["poll_interval_seconds"]) is not int
                or not 5 <= auto["poll_interval_seconds"] <= 300
                or type(auto["periodic_enabled"]) is not bool
                or type(auto["material_enabled"]) is not bool
                or (auto["enabled"] and not (auto["periodic_enabled"] or auto["material_enabled"]))):
            raise BridgeError("ADVISORY_V3_AUTO_CONFIG")
        v3_auto_config = dict(auto)
        v3_limits = {}
        for tier, ceilings in TIER_LIMITS.items():
            values = v3["tiers"][tier]
            if (type(values) is not dict or set(values) != {"input_tokens", "output_tokens", "timeout_ms"}):
                raise BridgeError("ADVISORY_V3_TIER_CONFIG")
            limits = tuple(values[k] for k in ("input_tokens", "output_tokens", "timeout_ms"))
            if any(type(v) is not int or not lo <= v <= hi
                   for v, lo, hi in zip(limits, (128, 128, 1), ceilings)):
                raise BridgeError("ADVISORY_V3_TIER_CONFIG")
            v3_limits[tier] = limits
        options = {
            "daily_call_cap": v3["daily_call_cap"],
            "symbol_cooldown_seconds": cooldown,
            "max_input_tokens": max(v[0] for v in v3_limits.values()),
            "max_output_tokens": max(v[1] for v in v3_limits.values()),
        }
        advisory_policy = EventAdvisoryPolicy(
            enabled=True, advisory_version="v2", native_provider=advisory["provider"],
            model_requested=advisory["fast_model"], fast_model_requested=advisory["fast_model"],
            strong_model_requested=advisory["deep_model"],
            max_hermes_session_tokens=advisory.get("max_hermes_session_tokens", 32_768),
            max_hermes_session_input_tokens=advisory.get("max_hermes_session_input_tokens"), **options,
        )
        v3_backend = hermes_v3_backend(
            credentials_dir, advisory["provider"], skill_directory=absolute_path(v3["skill_directory"]),
        )
    client = Client05Interaction(
        interaction, clock_ms=clock_ms, policy=advisory_policy,
        ledger=workspace / ("client05_reviews_v3.sqlite" if v3_backend else "client05_reviews.sqlite"), authorized=authorized,
        enable_workspace=True, enable_v6_terminal=True,
        risk_provider=readonly_risk_center_provider(
            workspace / "account_context.sqlite", policy, clock=clock, authorized=authorized),
        incident_ledger=GuardianIncidentLedger(workspace),
        environment_id="production", home_chat_id=env["home_chat_id"],
        v3_backend=v3_backend, v3_limits=v3_limits, v3_auto_config=v3_auto_config,
        summary_max_age_ms=960_000,
        on_refresh_request=lambda: _trigger_radar_refresh(workspace, clock_ms),
    )

    def card_allowed(origin, value):
        if not authorized():
            return False
        if value["surface"] == "candidate":
            return client._candidate_anchor_acknowledged(origin, value, card=facade.card_detail(value["snapshot"]))
        return client._summary_anchor(origin)

    refresher = HistoryRefresher(facade, authorized=authorized)

    class ProductionGateway(EnvironmentFeishuGatewayIngress):
        def service_workspace(self):
            super().service_workspace()
            refresher.tick()

    gateway = ProductionGateway(
        interaction, home_chat_id=env["home_chat_id"],
        nonce_store=workspace / "feishu_gateway_nonces.sqlite",
        gateway_key=gateway_key, action_key=action_key, clock_ms=clock_ms,
        allow_unified_callbacks=False, allow_trade_callbacks=False, client05=client,
        unified_audience=(app_id, env["recipient_open_id"], card_allowed),
    )
    return gateway, gateway_key


def _toast_response(response_type, *, message: str):
    return response_type({"toast": {"type": "error", "content": message}})


def _serve_ws(router, app_identity, lock_path):
    lark = importlib.import_module("lark_oapi")
    if lark.VERSION != "1.7.5":
        raise BridgeError("FEISHU_RELAY_SDK_VERSION_UNSUPPORTED")
    client_module = importlib.import_module("lark_oapi.ws.client")
    client_source = Path(client_module.__file__).read_text(encoding="utf-8")
    if "if message_type in (MessageType.EVENT, MessageType.CARD):" not in client_source:
        raise BridgeError("FEISHU_RELAY_SDK_CARD_FRAME_PATCH_REQUIRED")
    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        P2CardActionTriggerResponse,
    )
    from lark_oapi.event.dispatcher_handler import EventDispatcherHandler

    def on_card_action(event):
        started = time.monotonic()
        try:
            body = lark.JSON.marshal(event).encode("utf-8")
            result = router.handle(body)
            return P2CardActionTriggerResponse(result)
        except BridgeError as exc:
            LOG.warning("card_callback_rejected code=%s", exc.code)
            return _toast_response(P2CardActionTriggerResponse, message="未授权或验收环境已关闭")
        except Exception as exc:
            LOG.exception("card_callback_failed type=%s", type(exc).__name__, exc_info=False)
            return _toast_response(P2CardActionTriggerResponse, message="服务暂不可用，请稍后重试")
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            if duration_ms >= 2000:
                LOG.warning("card_callback_slow duration_ms=%d", duration_ms)

    dispatcher = (
        EventDispatcherHandler.builder("", "")
        .register_p2_card_action_trigger(on_card_action)
        .build()
    )
    lock_fd = _lock_single_consumer(lock_path)
    try:
        client = lark.ws.Client(
            app_identity["app_id"],
            app_identity["app_secret"],
            log_level=lark.LogLevel.WARNING,
            event_handler=dispatcher,
            auto_reconnect=True,
        )
        LOG.warning("feishu_relay_start environment=sandbox trade=disabled native_patch=disabled hermes_ai=disabled")
        client.start()
    finally:
        os.close(lock_fd)
    LOG.warning("feishu_relay_stopped")
    return 0


def _router(profile, gateway, key, clock):
    return FeishuEnvironmentRouter(
        gateways={profile: gateway}, gateway_keys={profile: key},
        enabled={profile: True}, clock_ms=lambda: clock.sample().wall_ms,
    )


def _ws_gateway(args, config_path, raw, config, sandbox, production):
    if production["enabled"]:
        raise BridgeError("FEISHU_RELAY_PRODUCTION_ACTIVATION_REQUIRES_SEPARATE_QA")
    if not sandbox["enabled"]:
        return 0
    if config.get("app_identity_credential", APP_IDENTITY_CREDENTIAL) != APP_IDENTITY_CREDENTIAL:
        raise BridgeError("FEISHU_RELAY_APP_CREDENTIAL_NAME_INVALID")
    credentials = absolute_path(args.credentials_dir or "")
    identity = read_app_identity(credentials, APP_IDENTITY_CREDENTIAL)
    if sandbox.get("home_chat_id") != identity.get("receive_id"):
        raise BridgeError("FEISHU_RELAY_HOME_CHAT_MISMATCH")
    clock = SystemClock()
    gateway, key, _, _ = _build_sandbox_gateway(
        sandbox, credentials_dir=credentials, clock=clock, config_path=config_path, config_raw=raw,
    )
    return _serve_ws(_router("sandbox", gateway, key, clock), identity, absolute_path(args.lock))


def _sandbox_canary(args, config_path, app_id, sandbox):
    if args.sandbox_canary_config is None:
        if args.sandbox_canary_worker:
            raise BridgeError("SANDBOX_CANARY_CONFIG")
        return None
    if os.environ.get("TRADE_MODE", "DISABLED") != "DISABLED" or "TRADE_API_KEY" in os.environ:
        raise BridgeError("SANDBOX_CANARY_TRADE_BOUNDARY")
    path = absolute_path(args.sandbox_canary_config)
    if config_path != path.with_name("ingress.json"):
        raise BridgeError("SANDBOX_CANARY_INGRESS_BINDING")
    from sandbox_canary import SandboxCanary

    canary = SandboxCanary.parse(path, _read_private_file(path))
    canary.match_ingress(app_id, sandbox)
    return canary


def _sandbox_paths(config_path, sandbox, route):
    if (type(sandbox.get("home_chat_id")) is not str
            or CHAT_ID.fullmatch(sandbox["home_chat_id"]) is None
            or sandbox.get("radar_state", sandbox.get("state")) != sandbox.get("state")):
        raise BridgeError("FEISHU_UNIFIED_SANDBOX_CONFIG")
    state = absolute_path(sandbox.get("state"))
    market = absolute_path(route.get("source_market_state"))
    pairing = absolute_path(sandbox.get("pairing_policy"))
    if (any(path.resolve() != path for path in (state, market, pairing, config_path))
            or pairing.parent != config_path.parent
            or state.is_relative_to(market) or market.is_relative_to(state)):
        raise BridgeError("FEISHU_UNIFIED_STATE_ISOLATION")
    return state, market


def _run_canary_worker(canary, gateway):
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


def _ipc_gateway(args, config_path, raw, app_id, sandbox, production, runtime_paths):
    profile = args.profile
    selected = production if profile == "production" else sandbox
    if not selected["enabled"]:
        LOG.warning("FEISHU_UNIFIED_DEFAULT_OFF profile=%s", profile)
        return 0
    socket_arg = args.socket
    if not socket_arg:
        if runtime_paths is None or runtime_paths.hermes is None:
            raise BridgeError("FEISHU_UNIFIED_SOCKET_MISSING")
        socket_arg = str(runtime_paths.hermes.callback_socket)
    socket_path = absolute_path(socket_arg)
    if type(app_id) is not str or APP_ID.fullmatch(app_id) is None:
        raise BridgeError("FEISHU_UNIFIED_APP")
    credentials = absolute_path(args.credentials_dir or "")
    clock = SystemClock()

    canary = _sandbox_canary(args, config_path, app_id, sandbox) if profile == "sandbox" else None
    sandbox_route = canary.env if canary is not None else sandbox
    if sandbox["enabled"]:
        sandbox_paths = _sandbox_paths(config_path, sandbox, sandbox_route)
        if production["enabled"]:
            prod_state = absolute_path(production["state"]) if "state" in production else (
                runtime_paths.operator if runtime_paths is not None else absolute_path(None)
            )
            prod_ws = absolute_path(production["workspace_state"]) if "workspace_state" in production else (
                runtime_paths.workspace if runtime_paths is not None else absolute_path(None)
            )
            prod_radar = runtime_paths.radar if runtime_paths is not None else radar_state_path(prod_state)
            if any(a.is_relative_to(b) or b.is_relative_to(a)
                   for a in sandbox_paths for b in (prod_state, prod_ws, prod_radar)):
                raise BridgeError("FEISHU_UNIFIED_STATE_ISOLATION")
    if profile == "production":
        gateway, key = build_production_gateway(
            production, credentials_dir=credentials, clock=clock, config_path=config_path,
            config_raw=raw, app_id=app_id, runtime_paths=runtime_paths,
        )
        serve(socket_path, _router(profile, gateway, key, clock), workspace_tick=gateway.service_workspace)
    else:
        gateway, key, _, _ = _build_sandbox_gateway(
            sandbox_route, credentials_dir=credentials, clock=clock, config_path=config_path,
            config_raw=raw, unified_app_id=app_id, canary=canary, canary_worker=args.sandbox_canary_worker,
        )
        if args.sandbox_canary_worker:
            return _run_canary_worker(canary, gateway)
        serve(socket_path, _router(profile, gateway, key, clock))
    return 0


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--profile", choices=("production", "sandbox"), required=True)
    parser.add_argument("--transport", choices=("ipc", "ws"), required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--socket")
    parser.add_argument("--lock", default="/run/quant-feishu-relay/azrael.lock")
    parser.add_argument("--runtime-config", default=os.environ.get("QUANT_RUNTIME_CONFIG"))
    parser.add_argument("--credentials-dir", default=os.environ.get("CREDENTIALS_DIRECTORY"))
    parser.add_argument("--sandbox-canary-config")
    parser.add_argument("--sandbox-canary-worker", action="store_true")
    args = parser.parse_args(argv)
    try:
        is_ws = args.transport == "ws"
        if args.profile == "production" and is_ws:
            raise BridgeError("FEISHU_PRODUCTION_REQUIRES_IPC")
        if (is_ws or args.profile == "production") and (args.sandbox_canary_config or args.sandbox_canary_worker):
            raise BridgeError("SANDBOX_CANARY_PROFILE")
        config_path = absolute_path(args.config)
        raw, config = load_config(config_path, WS_SCHEMA if is_ws else SCHEMA)
        envs = config["environments"]
        required = {"sandbox", "production"} if is_ws else {"sandbox"}
        if not required <= envs.keys() <= {"sandbox", "production"}:
            raise BridgeError("FEISHU_RELAY_ENVIRONMENTS_INVALID")
        if not is_ws and config.keys() != {"schema", "enabled", "app_id", "environments"}:
            raise BridgeError("FEISHU_UNIFIED_CONFIG")
        sandbox = envs["sandbox"]
        production = envs.get("production", {"enabled": False})
        if (type(sandbox) is not dict or type(sandbox.get("enabled")) is not bool
                or type(production) is not dict or type(production.get("enabled")) is not bool
                or (not production["enabled"] and production.keys() != {"enabled"})):
            raise BridgeError("FEISHU_RELAY_ENVIRONMENTS_INVALID")
        if not config["enabled"]:
            LOG.warning("FEISHU_RELAY_DEFAULT_OFF")
            return 0
        if is_ws:
            return _ws_gateway(args, config_path, raw, config, sandbox, production)

        runtime_paths = None
        if args.runtime_config:
            from quant_runtime import RuntimeConfig, RuntimePaths

            runtime_paths = RuntimePaths.from_config(RuntimeConfig.from_file(args.runtime_config))
        return _ipc_gateway(args, config_path, raw, config["app_id"], sandbox, production, runtime_paths)
    except (BridgeError, ValueError, OSError, sqlite3.Error, ImportError) as exc:
        LOG.error("FEISHU_GATEWAY_STARTUP_BLOCKED reason=%s", exc.code if isinstance(exc, BridgeError) else type(exc).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
