#!/usr/bin/env python3
"""Single Feishu long-connection consumer with isolated QUANT sandbox routing."""

from __future__ import annotations

import argparse
import fcntl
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

from quant_agent_bridge.account_context_provider import readonly_risk_center_provider
from quant_agent_bridge.cli import product_facade
from quant_agent_bridge.client05_interaction import ACTIONS, Client05Interaction
from quant_agent_bridge.advisory_types import EventAdvisoryPolicy
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_environment import (
    EnvironmentFeishuGatewayIngress,
    FeishuEnvironmentRouter,
)
from quant_agent_bridge.feishu_interaction import FeishuInteraction
from quant_agent_bridge.feishu_sender import build_feishu_patch_transport
from quant_agent_bridge.hermes_adapter import OPEN_ID, paired_senders
from quant_agent_bridge.hermes_runs_client import hermes_v3_backend
from quant_agent_bridge.manual_journal import JOURNAL_DB_NAME
from quant_agent_bridge.market_summary_view import SUMMARY_MAX_AGE_MS
from quant_agent_bridge.opportunity_watchlist import WATCHLIST_DB
from quant_agent_bridge.publication_manifest import MANIFEST_DB_NAME
from quant_agent_bridge.read_projection import PrivateReadProjectionV1
from quant_agent_bridge.trade_memory import TRADE_MEMORY_DB
from quant_core.exchange_history import EXCHANGE_HISTORY_DB
from quant_transport.clock import SystemClock
from quant_transport.http_entity import json_body
from quant_transport.layer2 import Layer2Policy
from quant_transport.scope import absolute_path, fields

SCHEMA = "QUANT_FEISHU_DUAL_ENV_RELAY_V1"
APP_IDENTITY_CREDENTIAL = "quant-feishu-app-identity"
SANDBOX_GATEWAY_CREDENTIAL = "quant-feishu-sandbox-gateway-key"
SANDBOX_ACTION_CREDENTIAL = "quant-feishu-sandbox-action-key"
MAX_CONFIG_BYTES = 32_768
MAX_CREDENTIAL_BYTES = 16_384
LOG = logging.getLogger("quant.feishu.relay")


class ReadOnlyMarketFacade:
    """Expose only immutable market-card reads while keeping all sandbox writes local."""

    __slots__ = ("_source", "public_history_path", "publication_manifest_path", "state")

    def __init__(self, source, sandbox_state: Path):
        self._source = source
        self.state = sandbox_state
        self.public_history_path = source.state / "public_history_4h.json"
        self.publication_manifest_path = sandbox_state / MANIFEST_DB_NAME

    def public_snapshot_revision(self):
        """Cheap change detector for the staged, immutable public market source."""
        if getattr(self._source, "s9_gate", None) is not None:
            return None
        root = self._source.state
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


def _read_private_file(path: Path, *, max_bytes=MAX_CONFIG_BYTES) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or info.st_size > max_bytes
        ):
            raise BridgeError("FEISHU_RELAY_PRIVATE_FILE_INVALID")
        data = os.read(fd, max_bytes + 1)
        if len(data) > max_bytes:
            raise BridgeError("FEISHU_RELAY_PRIVATE_FILE_INVALID")
        return data
    finally:
        os.close(fd)


def _read_credential(directory: Path, name: str) -> bytes:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,95}", name):
        raise BridgeError("FEISHU_RELAY_CREDENTIAL_NAME_INVALID")
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        dinfo = os.fstat(dfd)
        if not stat.S_ISDIR(dinfo.st_mode) or dinfo.st_uid != 0 or stat.S_IMODE(dinfo.st_mode) not in (0o500, 0o700):
            raise BridgeError("FEISHU_RELAY_CREDENTIAL_DIRECTORY_INVALID")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                or info.st_nlink != 1
                or not 32 <= info.st_size <= MAX_CREDENTIAL_BYTES
            ):
                raise BridgeError("FEISHU_RELAY_CREDENTIAL_INVALID")
            data = os.read(fd, MAX_CREDENTIAL_BYTES + 1)
            if len(data) != info.st_size:
                raise BridgeError("FEISHU_RELAY_CREDENTIAL_INVALID")
            return data
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


def _private_directory(path: Path, *, create=False) -> Path:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise BridgeError("FEISHU_RELAY_STATE_DIRECTORY_INVALID")
    return path


def _load_config(path: Path) -> tuple[bytes, dict[str, Any]]:
    raw = _read_private_file(path)
    config = json_body(raw)
    if (
        type(config) is not dict
        or config.get("schema") != SCHEMA
        or type(config.get("enabled")) is not bool
        or type(config.get("environments")) is not dict
    ):
        raise BridgeError("FEISHU_RELAY_CONFIG_INVALID")
    return raw, config


def _build_sandbox_gateway(env: dict[str, Any], *, credentials_dir: Path, clock: SystemClock,
                           config_path: Path, config_raw: bytes, unified_app_id: str | None = None,
                           canary=None, canary_worker=False):
    required = {
        "enabled", "state", "source_market_state", "pairing_policy", "home_chat_id",
        "recipient_open_id", "enable_client05", "enable_client07_workspace",
        "enable_v6_terminal", "enable_unified_callbacks", "layer2",
    }
    optional = {"radar_state"}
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
        try:
            return (
                hashlib.sha256(_read_private_file(config_path)).hexdigest() == config_sha256
                and hashlib.sha256(_read_private_file(pairing_policy)).hexdigest() == policy_sha256
                and (canary is None or hashlib.sha256(_read_private_file(canary.path)).hexdigest()
                     == canary.config_sha)
            )
        except (OSError, ValueError, BridgeError):
            return False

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

        def anchor_created(message_id):
            anchor = canary.anchor()
            if (anchor is not None and anchor["message_id"] == message_id
                    and 0 <= clock_ms() - anchor["created_ms"] < SUMMARY_MAX_AGE_MS):
                return anchor["created_ms"]
            return None

        class SandboxCanaryClient(Client05Interaction):
            def _summary_anchor(self, origin):
                return (origin.chat_id == env["home_chat_id"]
                        and origin.sender_open_id == env["recipient_open_id"]
                        and anchor_created(origin.message_id) is not None)

            def _market_snapshot_current(self, origin, value):
                capture = self._capture_market()
                return (canary.ready(capture, clock_ms()) and canary.matches_publication(capture)
                        and super()._market_snapshot_current(origin, value))

        patch = build_feishu_patch_transport(clock_ms=clock_ms, original_created_ms_lookup=anchor_created)

        def transport(message_id, card, key, config):
            if (not canary_worker or not authorized() or key.revision < 2
                    or anchor_created(message_id) is None or config != canary.load_feishu()):
                raise BridgeError("SANDBOX_CANARY_PATCH_NOT_AUTHORIZED")
            return patch(message_id, card, key, config)

        client_type = SandboxCanaryClient
        options = {
            "v3_backend": hermes_v3_backend(
                credentials_dir, advisory["provider"],
                skill_directory=absolute_path(advisory["skill_directory"]), session_scope=canary.delivery_identity,
            ),
            "update_transport": transport, "update_config_path": canary.feishu_path,
            "update_config_sha256": canary.feishu_sha,
            "summary_patch_receipts": True,
        }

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


def _lock_single_consumer(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if stat.S_IMODE(path.parent.stat().st_mode) != 0o700 or path.parent.stat().st_uid != 0:
        raise BridgeError("FEISHU_RELAY_LOCK_DIRECTORY_INVALID")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        os.close(fd)
        raise BridgeError("FEISHU_RELAY_LOCK_FILE_INVALID")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise BridgeError("FEISHU_RELAY_ALREADY_RUNNING") from exc
    return fd


def _toast_response(response_type, *, message: str):
    return response_type({"toast": {"type": "error", "content": message}})


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--credentials-dir", type=Path, default=None)
    parser.add_argument("--lock", type=Path, default=Path("/run/quant-feishu-relay/azrael.lock"))
    args = parser.parse_args(argv)
    try:
        logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
        config_path = absolute_path(str(args.config))
        config_raw, config = _load_config(config_path)
        if config["enabled"] is not True:
            print("FEISHU_RELAY_DEFAULT_OFF")
            return 0
        envs = config["environments"]
        if set(envs) != {"sandbox", "production"} or type(envs["sandbox"]) is not dict or type(envs["production"]) is not dict:
            raise BridgeError("FEISHU_RELAY_ENVIRONMENTS_INVALID")
        if envs["production"].get("enabled") is not False:
            raise BridgeError("FEISHU_RELAY_PRODUCTION_ACTIVATION_REQUIRES_SEPARATE_QA")
        if config.get("app_identity_credential", APP_IDENTITY_CREDENTIAL) != APP_IDENTITY_CREDENTIAL:
            raise BridgeError("FEISHU_RELAY_APP_CREDENTIAL_NAME_INVALID")
        credentials_dir = absolute_path(str(args.credentials_dir or os.environ.get("CREDENTIALS_DIRECTORY", "")))
        clock = SystemClock()
        app_raw = _read_credential(credentials_dir, APP_IDENTITY_CREDENTIAL)
        app_identity = json_body(app_raw)
        if (
            type(app_identity) is not dict
            or type(app_identity.get("app_id")) is not str
            or not app_identity["app_id"].startswith("cli_")
            or type(app_identity.get("app_secret")) is not str
            or not app_identity["app_secret"]
            or app_identity.get("receive_id_type") != "chat_id"
        ):
            raise BridgeError("FEISHU_RELAY_APP_IDENTITY_INVALID")
        sandbox = envs["sandbox"]
        if sandbox.get("home_chat_id") != app_identity.get("receive_id"):
            raise BridgeError("FEISHU_RELAY_HOME_CHAT_MISMATCH")

        gateway, gateway_key, _, _ = _build_sandbox_gateway(
            sandbox, credentials_dir=credentials_dir, clock=clock,
            config_path=config_path, config_raw=config_raw,
        )
        router = FeishuEnvironmentRouter(
            gateways={"sandbox": gateway},
            gateway_keys={"sandbox": gateway_key},
            enabled={"sandbox": True},
            clock_ms=lambda: clock.sample().wall_ms,
        )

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
            except Exception as exc:  # noqa: BLE001 - SDK callback must always receive a safe response.
                LOG.error("card_callback_failed type=%s", type(exc).__name__)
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
        lock_fd = _lock_single_consumer(absolute_path(str(args.lock)))
        _ = lock_fd  # Keep the exclusive lock alive until the SDK client exits.
        client = lark.ws.Client(
            app_identity["app_id"],
            app_identity["app_secret"],
            log_level=lark.LogLevel.WARNING,
            event_handler=dispatcher,
            auto_reconnect=True,
        )
        LOG.warning("feishu_relay_start environment=sandbox trade=disabled native_patch=disabled hermes_ai=disabled")
        client.start()
        LOG.warning("feishu_relay_stopped")
        return 0
    except BridgeError as exc:
        LOG.error("feishu_relay_blocked code=%s", exc.code)
        return 2
    except (OSError, ValueError, sqlite3.Error, ImportError) as exc:
        LOG.error("feishu_relay_failed type=%s", type(exc).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
