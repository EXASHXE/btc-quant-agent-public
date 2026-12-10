"""Explicit production V6 gateway assembly; public-market only, no trade routes."""
from __future__ import annotations

import hashlib
import re

from run_feishu_long_connection import _private_directory, _read_credential, _read_private_file

from quant_agent_bridge.account_context_provider import readonly_risk_center_provider
from quant_agent_bridge.client05_interaction import Client05Interaction
from quant_agent_bridge.event_llm_gate import EventAdvisoryPolicy
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_environment import EnvironmentFeishuGatewayIngress
from quant_agent_bridge.feishu_interaction import FeishuInteraction
from quant_agent_bridge.feishu_sender import build_feishu_patch_transport
from quant_agent_bridge.guardian_incidents import GuardianIncidentLedger
from quant_agent_bridge.hermes_adapter import OPEN_ID, paired_senders
from quant_agent_bridge.hermes_runs_client import (
    FEISHU_ACTION_KEY,
    FEISHU_GATEWAY_KEY,
    hermes_loopback_advisory_backend,
    hermes_market_review_backend,
    hermes_v3_backend,
)
from quant_agent_bridge.manual_journal import JOURNAL_DB_NAME
from quant_agent_bridge.opportunity_watchlist import WATCHLIST_DB
from quant_agent_bridge.outbox import SummaryDeliveryOutbox, card_update_anchor_created_ms_lookup
from quant_agent_bridge.production_history import HistoryRefresher
from quant_agent_bridge.production_public import ProductionPublicFacade
from quant_agent_bridge.read_projection import PrivateReadProjectionV1
from quant_agent_bridge.trade_memory import TRADE_MEMORY_DB
from quant_core.exchange_history import EXCHANGE_HISTORY_DB
from quant_core.radar_runtime import radar_state_path
from quant_transport.layer2 import Layer2Policy
from quant_transport.scope import absolute_path, protected_file


def _trigger_radar_refresh(workspace, clock_ms):
    trigger = workspace / ".refresh_radar_trigger"
    trigger.write_text(f"{clock_ms()}\n", encoding="utf-8")
    return True


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def build_production_gateway(env, *, credentials_dir, clock, config_path, config_raw, app_id, runtime_paths=None):
    required = {"enabled", "pairing_policy", "home_chat_id", "recipient_open_id", "layer2"}
    if runtime_paths is None:
        required |= {"state", "workspace_state"}
    optional = {"state", "workspace_state", "advisory", "card_update"}
    if (type(env) is not dict or not required <= env.keys() or not env.keys() <= required | optional
            or env["enabled"] is not True or env["layer2"] != {"enabled": False}
            or type(env["recipient_open_id"]) is not str or not OPEN_ID.fullmatch(env["recipient_open_id"])
            or type(env["home_chat_id"]) is not str or not re.fullmatch(r"oc_[A-Za-z0-9_:-]+", env["home_chat_id"])):
        raise BridgeError("FEISHU_PRODUCTION_CONFIG")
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
        history_path = (workspace if isinstance(env.get("advisory"), dict)
                        and env["advisory"].get("enabled") is True and "v3" in env["advisory"]
                        else state) / "public_history_4h.json"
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
    update_path = update_sha = transport = None
    update = env.get("card_update", {"enabled": False})
    if type(update) is not dict or type(update.get("enabled")) is not bool:
        raise BridgeError("FEISHU_PRODUCTION_UPDATE_CONFIG")
    if update["enabled"]:
        if set(update) != {"enabled", "feishu_config_path", "feishu_config_sha256"}:
            raise BridgeError("FEISHU_PRODUCTION_UPDATE_CONFIG")
        update_path = absolute_path(update["feishu_config_path"])
        update_sha = update["feishu_config_sha256"]
        from quant_agent_bridge.feishu_sender import FeishuConfig
        target = FeishuConfig.load(update_path, expected_sha256=update_sha)
        if (target.app_id != app_id or target.receive_id != env["home_chat_id"]
                or target.receive_id_type != "chat_id" or not target.enable_native_card_update):
            raise BridgeError("FEISHU_PRODUCTION_UPDATE_DESTINATION")
        candidate_created = card_update_anchor_created_ms_lookup(state)
        transport = build_feishu_patch_transport(
            clock_ms=clock_ms, original_created_ms_lookup=lambda message: (
                candidate_created(message) or SummaryDeliveryOutbox.read_anchor_created_ms(state, message)),
        )
    elif set(update) != {"enabled"}:
        raise BridgeError("FEISHU_PRODUCTION_UPDATE_CONFIG")

    def authorized():
        try:
            return (_digest(_read_private_file(config_path)) == config_hash
                    and _digest(_read_private_file(pairing)) == pairing_hash
                    and (update_path is None or _digest(protected_file(update_path)) == update_sha))
        except (OSError, ValueError, BridgeError):
            return False

    advisory = env.get("advisory", {"enabled": False})
    if type(advisory) is not dict or type(advisory.get("enabled")) is not bool:
        raise BridgeError("FEISHU_PRODUCTION_ADVISORY_CONFIG")
    advisory_policy = EventAdvisoryPolicy(advisory_version="v2")
    candidate_backend = market_backend = v3_backend = v3_limits = None
    v3_auto_config = {"enabled": False, "poll_interval_seconds": 15,
                      "periodic_enabled": True, "material_enabled": True}
    if advisory["enabled"]:
        if not {"enabled", "provider", "fast_model", "deep_model"} <= advisory.keys() or not advisory.keys() <= {
            "enabled", "provider", "fast_model", "deep_model", "max_hermes_session_tokens",
            "max_hermes_session_input_tokens", "v3"
        }:
            raise BridgeError("FEISHU_PRODUCTION_ADVISORY_CONFIG")
        v3 = advisory.get("v3")
        options = {}
        if v3 is not None:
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
            max_hermes_session_tokens=advisory.get("max_hermes_session_tokens", 32_768 if v3 is not None else None),
            max_hermes_session_input_tokens=advisory.get("max_hermes_session_input_tokens"), **options,
        )
        if v3 is not None:
            v3_backend = hermes_v3_backend(credentials_dir, advisory["provider"],
                                           skill_directory=absolute_path(v3["skill_directory"]))
        else:
            candidate_backend = hermes_loopback_advisory_backend(credentials_dir, advisory["provider"], public_only=True)
            market_backend = hermes_market_review_backend(credentials_dir, advisory["provider"])
    elif set(advisory) != {"enabled"}:
        raise BridgeError("FEISHU_PRODUCTION_ADVISORY_CONFIG")
    client = Client05Interaction(
        interaction, clock_ms=clock_ms, policy=advisory_policy,
        ledger=workspace / ("client05_reviews_v3.sqlite" if v3_backend else "client05_reviews.sqlite"), authorized=authorized,
        candidate_backend=candidate_backend, market_backend=market_backend,
        enable_workspace=True, enable_v6_terminal=True,
        risk_provider=readonly_risk_center_provider(
            workspace / "account_context.sqlite", policy, clock=clock, authorized=authorized),
        incident_ledger=GuardianIncidentLedger(workspace),
        update_transport=transport, update_config_path=update_path, update_config_sha256=update_sha,
        environment_id="production", home_chat_id=env["home_chat_id"],
        v3_backend=v3_backend, v3_limits=v3_limits, v3_auto_config=v3_auto_config,
        summary_max_age_ms=960_000,
        on_refresh_request=lambda: _trigger_radar_refresh(workspace, clock_ms),
    )

    def card_allowed(origin, value):
        if not authorized():
            return False
        if value["surface"] == "candidate":
            return client._candidate_anchor_current(origin, value, card=facade.card_detail(value["snapshot"]))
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
