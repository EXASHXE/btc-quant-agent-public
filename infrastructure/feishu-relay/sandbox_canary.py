"""Binding shared by the supported sender, callback admission and one-shot worker."""

import hashlib
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from quant_agent_bridge._primitives import (
    BridgeError,
    sha256_text,
)
from quant_agent_bridge.feishu_sender import DEFAULT_BASE_URL, FeishuConfig
from quant_agent_bridge.hermes_runs_client import IDENTITY
from quant_agent_bridge.market_summary_view import SUMMARY_CADENCE_MS, SUMMARY_MAX_AGE_MS
from quant_agent_bridge.outbox import SummaryDeliveryOutbox
from quant_agent_bridge.publication_manifest import MANIFEST_DB_NAME
from quant_transport.http_entity import json_body
from quant_transport.scope import absolute_path, protected_file

SANDBOX_FEISHU_CONFIG = "sandbox-canary-feishu.json"
SCHEMA = "QUANT_FEISHU_UNIFIED_INGRESS_V1"


def inspection_delivery_identity(config_sha, inspection_id=None):
    """Explicit Owner-approved resend, in the same Sandbox ACK ledger."""
    if inspection_id is None:
        return config_sha
    if type(inspection_id) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", inspection_id):
        raise BridgeError("SANDBOX_INSPECTION_ID_INVALID")
    return hashlib.sha256(
        f"QUANT_SANDBOX_OWNER_INSPECTION_V1:{config_sha}:{inspection_id}".encode()
    ).hexdigest()


@dataclass(frozen=True)
class SandboxCanary:
    path: Path
    config_sha: str
    env: dict
    app_id: str

    @classmethod
    def parse(cls, path, raw):
        config = json_body(raw)
        if (type(config) is not dict or set(config) != {"schema", "enabled", "app_id", "environments"}
                or config["schema"] != SCHEMA or config["enabled"] is not True
                or type(config["app_id"]) is not str or not config["app_id"].startswith("cli_")
                or type(config["environments"]) is not dict
                or set(config["environments"]) != {"sandbox", "production"}
                or config["environments"]["production"] != {"enabled": False}):
            raise BridgeError("SANDBOX_CANARY_ISOLATION")
        env = config["environments"]["sandbox"]
        if (type(env) is not dict or env.get("enabled") is not True
                or env.get("layer2") != {"enabled": False}
                or env.get("enable_unified_callbacks") is not False
                or "enable_trade_callbacks" in env
                or env.get("radar_state", env.get("state")) != env.get("state")):
            raise BridgeError("SANDBOX_CANARY_ISOLATION")
        advisory = env.get("advisory")
        update = env.get("card_update")
        if (type(advisory) is not dict or set(advisory) != {
                "enabled", "inspection_id", "tick_ms", "manifest_sha256", "provider", "model", "skill_directory"}
                or advisory["enabled"] is not True
                or type(advisory["tick_ms"]) is not int or advisory["tick_ms"] <= 0
                or advisory["tick_ms"] % SUMMARY_CADENCE_MS
                or not sha256_text(advisory["manifest_sha256"])
                or any(type(advisory[k]) is not str or not IDENTITY.fullmatch(advisory[k])
                       for k in ("provider", "model"))
                or type(update) is not dict or set(update) != {"enabled", "feishu_config_sha256"}
                or update["enabled"] is not True or not sha256_text(update["feishu_config_sha256"])):
            raise BridgeError("SANDBOX_CANARY_CONFIG")
        path = absolute_path(str(path))
        directories = [absolute_path(env[k]) for k in ("state", "source_market_state")]
        pairing = absolute_path(env["pairing_policy"])
        skill = absolute_path(advisory["skill_directory"])
        state, market = directories
        if (any(p.resolve() != p for p in (path, state, market, pairing, skill))
                or pairing.parent != path.parent or skill.is_relative_to(state)
                or state.is_relative_to(market) or market.is_relative_to(state)):
            raise BridgeError("SANDBOX_CANARY_STATE")
        canary = cls(path, hashlib.sha256(raw).hexdigest(), env, config["app_id"])
        inspection_delivery_identity(canary.config_sha, canary.inspection_id)
        return canary

    @property
    def inspection_id(self):
        return self.env["advisory"]["inspection_id"]

    @property
    def delivery_identity(self):
        return inspection_delivery_identity(self.config_sha, self.inspection_id)

    @property
    def feishu_path(self):
        return self.path.with_name(SANDBOX_FEISHU_CONFIG)

    @property
    def feishu_sha(self):
        return self.env["card_update"]["feishu_config_sha256"]

    @property
    def ledger(self):
        return Path(self.env["state"]) / f"client05_canary_{self.inspection_id}.sqlite"

    def match_ingress(self, app_id, sandbox):
        if (app_id != self.app_id or type(sandbox) is not dict or sandbox.get("enabled") is not True
                or any(self.env.get(k) != sandbox.get(k) for k in (
                    "state", "pairing_policy", "recipient_open_id", "home_chat_id"))):
            raise BridgeError("SANDBOX_CANARY_INGRESS_BINDING")

    def load_feishu(self):
        raw = protected_file(self.feishu_path, root_owned=True)
        target = FeishuConfig.from_bytes(raw, expected_sha256=self.feishu_sha)
        if (target.app_id != self.app_id or target.receive_id != self.env["home_chat_id"]
                or target.receive_id_type != "chat_id" or target.base_url != DEFAULT_BASE_URL
                or target.enable_native_card_update is not True):
            raise BridgeError("SANDBOX_CANARY_PATCH_DESTINATION")
        return target

    def anchor(self):
        return SummaryDeliveryOutbox.read_inspection_anchor(
            self.env["state"], receive_id=self.env["home_chat_id"],
            tick_ms=self.env["advisory"]["tick_ms"], config_sha256=self.delivery_identity,
        )

    def ready(self, capture, now):
        manifest = capture.publication_manifest or {}
        view = capture.view
        return (
            manifest.get("status") == "READY"
            and manifest.get("manifest_sha256") == self.env["advisory"]["manifest_sha256"]
            and view.tick_ms == self.env["advisory"]["tick_ms"]
            and view.deliverable_publication_ready
            and any(row.latest_price is not None for row in view.rows)
            and view.as_of_ms is not None and 0 <= now - view.as_of_ms < SUMMARY_MAX_AGE_MS
        )

    def require_sealed_snapshot(self):
        root = Path(self.env["source_market_state"])
        for name in ("decision.sqlite", MANIFEST_DB_NAME):
            try:
                info = (root / name).lstat()
            except OSError as exc:
                raise BridgeError("SANDBOX_CANARY_SNAPSHOT_NOT_SEALED") from exc
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o222
                    or info.st_nlink != 1):
                raise BridgeError("SANDBOX_CANARY_SNAPSHOT_NOT_SEALED")

    def matches_publication(self, capture):
        anchor = self.anchor()
        return (anchor is not None and anchor["summary_id"] == capture.view.summary_id
                and anchor["source_publication_sha256"] == capture.view.source_publication_sha256)
