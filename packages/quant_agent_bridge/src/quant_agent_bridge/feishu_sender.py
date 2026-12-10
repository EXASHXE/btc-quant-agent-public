"""One Feishu sender. Authenticated POST is reachable only through explicit delivery."""

import hashlib
import hmac
import http.client
import logging
import re
import ssl
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from quant_core.cli import private_state
from quant_core.model import digest
from quant_core.monitoring_contracts import utc_milliseconds
from quant_core.position_guardian import GuardianAlertV1
from quant_core.radar_runtime import radar_feishu_config, radar_state_path
from quant_transport.http_entity import json_body
from quant_transport.routes import SourceBlocked
from quant_transport.scope import protected_file, reject_environment

from .advisory_policy import require_advisory_metadata_binding
from .analysis_card import freshness, read_analysis, render_analysis
from .candidate_events import require_event_card_binding
from .context_reader import read_card_context
from .event_advisory import DELIVERY_LABEL_FALLBACK, EventAdvisoryV2, validate_event_advisory_v2
from .facade import BridgeError, card_evidence, positive_timestamp, sha256_text, source_as_of
from .feishu_card import (
    label_deterministic_fallback,
    render_card,
    render_event_advisory_v2,
    render_event_cards_v2,
    render_guardian_alert_card,
    render_market_summary_card,
    render_opportunity_candidate,
    with_review_buttons,
    with_unified_review_buttons,
)
from .feishu_payload import interactive_request, patch_card_request, request_bytes
from .hermes_adapter import OPEN_ID, FeishuOrigin, authorize
from .hermes_runs_client import FEISHU_ACTION_KEY, FEISHU_CREDENTIAL_NAME, scoped_credential
from .market_summary_view import SUMMARY_CADENCE_MS, MarketSummaryViewV1
from .outbox import (
    CardUpdateKey,
    CardUpdateOutbox,
    DeliveryKey,
    Outbox,
    SummaryDeliveryKey,
    SummaryDeliveryOutbox,
)
from .s9_publication import S9PublicationGate, build_dual_delivery_identity
from .trade_cards import DEFAULT_TRADE_MODE, TRADE_CARD_TYPES, normalize_trade_mode
from .unified_opportunity_view import (
    RENDER_MODE_DUAL_CARD,
    RENDER_MODE_UNIFIED_PREMIUM_V4,
    RENDER_MODES,
)

LOG = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://open.feishu.cn"
TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
MESSAGES_PATH = "/open-apis/im/v1/messages"
NATIVE_CARD_UPDATE_VERIFICATION_STATUS = "NOT_VERIFIED"
NATIVE_CARD_UPDATE_DEFAULT_ENABLED = False
PROPOSED_MESSAGE_UPDATE_PATH_TEMPLATE = "/open-apis/im/v1/messages/{message_id}"
FEISHU_PATCH_MESSAGE_ID = re.compile(r"om_[A-Za-z0-9_.:-]{1,197}")
FEISHU_PATCH_MAX_AGE_MS = 14 * 86_400_000
RECEIVER_TYPES = {"open_id", "chat_id", "user_id"}


OFFICIAL_FEISHU_PATCH_API_CONTRACT_V1 = {
    "schema": "QUANT_FEISHU_PATCH_API_CONTRACT_V1",
    "docs_verification_status": "DOCS_VERIFIED_LIVE_UNVERIFIED",
    "live_verification_status": NATIVE_CARD_UPDATE_VERIFICATION_STATUS,
    "default_enabled": NATIVE_CARD_UPDATE_DEFAULT_ENABLED,
    "method": "PATCH",
    "path_template": PROPOSED_MESSAGE_UPDATE_PATH_TEMPLATE,
    "official_docs_urls": (
        "https://open.feishu.cn/document/server-docs/im-v1/message-card/patch",
        "https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/patch",
        "https://open.larksuite.com/document/server-docs/im-v1/message-card/patch",
    ),
    "required_headers": ("Authorization", "Content-Type"),
    "request_body_keys": ("content",),
    "requires_update_multi": True,
    "max_body_bytes": 30_000,
    "max_elements": 200,
    "max_message_age_days": 14,
    "single_message_qps_limit": 5,
    "required_scopes_any_of": ("im:message", "im:message:send_as_bot", "im:message:update"),
    "supported_message_id_prefix": "om_",
    "unsupported_message_id_prefixes": ("bm_",),
}


@dataclass(frozen=True, slots=True)
class FeishuCardUpdateContractV1:
    """Integration contract for Feishu in-place card updates (default-off, NOT_VERIFIED)."""

    schema: str = "QUANT_FEISHU_CARD_UPDATE_CONTRACT_V1"
    verification_status: str = NATIVE_CARD_UPDATE_VERIFICATION_STATUS
    default_enabled: bool = NATIVE_CARD_UPDATE_DEFAULT_ENABLED
    proposed_method: str = "PATCH"
    proposed_path_template: str = PROPOSED_MESSAGE_UPDATE_PATH_TEMPLATE
    requires_owner_live_verification: bool = True
    offline_mock_transport_only: bool = True
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
TOKEN = re.compile(r"[A-Za-z0-9_.~+/=-]{1,4096}")
RESPONSE_LIMIT = 65_536
REQUEST_TIMEOUT = 8


def endpoint(base_url):
    if not isinstance(base_url, str) or not base_url.isascii() or any(ch.isspace() for ch in base_url):
        raise BridgeError("FEISHU_CONFIG_INVALID")
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        raise BridgeError("FEISHU_CONFIG_INVALID") from None
    if (parts.scheme != "https" or not parts.hostname or not re.fullmatch(r"[A-Za-z0-9.-]+", parts.hostname)
            or parts.username is not None or parts.password is not None or parts.path not in ("", "/")
            or parts.query or parts.fragment or (port is not None and not 1 <= port <= 65535)):
        raise BridgeError("FEISHU_CONFIG_INVALID")
    return parts.hostname, port


@dataclass(frozen=True)
class FeishuConfig:
    app_id: str
    app_secret: str = field(repr=False)
    receive_id: str
    receive_id_type: str
    base_url: str = DEFAULT_BASE_URL
    native_radar_cards: bool = False
    native_guardian_alerts: bool = False
    enable_native_card_update: bool = False

    def __post_init__(self):
        if (type(self.native_radar_cards) is not bool
                or type(self.native_guardian_alerts) is not bool
                or type(self.enable_native_card_update) is not bool):
            raise BridgeError("FEISHU_CONFIG_INVALID")

    @classmethod
    def load(cls, path, *, expected_sha256=None):
        try:
            raw = protected_file(Path(path).absolute())
        except SourceBlocked as exc:
            code = "FEISHU_CONFIG_PERMISSIONS" if "PERMISSIONS" in exc.code else "FEISHU_CONFIG_UNAVAILABLE"
            raise BridgeError(code) from None
        return cls.from_bytes(raw, expected_sha256=expected_sha256)

    @classmethod
    def from_bytes(cls, raw, *, expected_sha256=None):
        if expected_sha256 is not None and not hmac.compare_digest(
            hashlib.sha256(raw).hexdigest(), expected_sha256
        ):
            raise BridgeError("FEISHU_CONFIG_BINDING_CHANGED")
        try:
            data = json_body(raw)
        except SourceBlocked:
            raise BridgeError("FEISHU_CONFIG_INVALID") from None
        required = {"app_id", "app_secret", "receive_id", "receive_id_type"}
        flags = {"native_radar_cards", "native_guardian_alerts", "enable_native_card_update"}
        if (type(data) is not dict or not required <= data.keys() <= required | {"base_url"} | flags
                or not all(isinstance(data[key], str) for key in data.keys() - flags)
                or not IDENTIFIER.fullmatch(data["app_id"]) or not IDENTIFIER.fullmatch(data["receive_id"])
                or not 1 <= len(data["app_secret"]) <= 4096 or data["app_secret"] != data["app_secret"].strip()
                or not data["app_secret"].isprintable() or data["app_secret"] in data["receive_id"]
                or data["receive_id_type"] not in RECEIVER_TYPES):
            raise BridgeError("FEISHU_CONFIG_INVALID")
        config = cls(**data)
        endpoint(config.base_url)
        return config


def tls_context():
    reject_environment()
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.hostname_checks_common_name = False
    return context


def post_json(host, port, context, path, body, *, token=None):
    return _request_json("POST", host, port, context, path, body, token=token)


def patch_json(host, port, context, path, body, *, token=None):
    return _request_json("PATCH", host, port, context, path, body, token=token)


def _request_json(method, host, port, context, path, body, *, token=None):
    headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    connection = http.client.HTTPSConnection(host, port=port, timeout=REQUEST_TIMEOUT, context=context)
    try:
        connection.request(method, path, request_bytes(body), headers)
        with connection.getresponse() as response:
            status = response.status
            if status != 200:
                return status, {}
            payload = response.read(RESPONSE_LIMIT + 1)
        if len(payload) <= RESPONSE_LIMIT:
            result = json_body(payload)
            if type(result) is dict:
                return status, result
    except (OSError, http.client.HTTPException, SourceBlocked, ValueError):
        pass
    finally:
        with suppress(OSError):
            connection.close()
    return None, {}


def build_feishu_patch_transport(
    *,
    http_request=None,
    token_provider=None,
    clock_ms=None,
    original_created_ms_lookup=None,
    require_config_flag: bool = True,
):
    """Build a default-off Feishu PATCH /open-apis/im/v1/messages/{message_id} adapter seam.

    Uses injected HTTP, token provider, and clock abstractions so offline tests never
    issue real network requests or read live tokens.
    """
    if clock_ms is not None and not callable(clock_ms):
        raise BridgeError("CARD_UPDATE_TRANSPORT_INVALID")
    if token_provider is not None and not callable(token_provider):
        raise BridgeError("CARD_UPDATE_TRANSPORT_INVALID")
    if http_request is not None and not callable(http_request):
        raise BridgeError("CARD_UPDATE_TRANSPORT_INVALID")
    if original_created_ms_lookup is not None and not callable(original_created_ms_lookup):
        raise BridgeError("CARD_UPDATE_TRANSPORT_INVALID")

    def _default_token(config: FeishuConfig) -> str:
        host, port = endpoint(config.base_url)
        context = tls_context()
        _, credential = post_json(
            host, port, context, TOKEN_PATH,
            {"app_id": config.app_id, "app_secret": config.app_secret},
        )
        token = credential.get("tenant_access_token")
        if (type(credential.get("code")) is not int or credential["code"] != 0
                or not isinstance(token, str) or not TOKEN.fullmatch(token)):
            raise BridgeError("FEISHU_TOKEN_FAILED")
        return token

    def _default_http(method, path, headers, body_bytes, timeout_s, config):
        host, port = endpoint(config.base_url)
        context = tls_context()
        token = headers["Authorization"].removeprefix("Bearer ")
        return patch_json(host, port, context, path, json_body(body_bytes), token=token)

    def transport(original_message_id: str, rendered_card: dict, update_key: CardUpdateKey, config: FeishuConfig):
        if type(config) is not FeishuConfig:
            raise BridgeError("FEISHU_CONFIG_INVALID")
        if require_config_flag and config.enable_native_card_update is not True:
            raise BridgeError("CARD_UPDATE_DEFAULT_OFF_NOT_VERIFIED")
        if (type(original_message_id) is not str
                or FEISHU_PATCH_MESSAGE_ID.fullmatch(original_message_id) is None
                or update_key.original_message_id != original_message_id
                or not hmac.compare_digest(update_key.receive_id, config.receive_id)):
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        if original_created_ms_lookup is not None:
            created_ms = original_created_ms_lookup(original_message_id)
            if created_ms is None or not positive_timestamp(created_ms):
                raise BridgeError("CARD_UPDATE_MESSAGE_AGE_UNKNOWN")
            now = clock_ms() if clock_ms is not None else time.time_ns() // 1_000_000
            if not positive_timestamp(now) or now < created_ms:
                raise BridgeError("CARD_UPDATE_MESSAGE_AGE_UNKNOWN")
            if now - created_ms > FEISHU_PATCH_MAX_AGE_MS:
                raise BridgeError("CARD_UPDATE_MESSAGE_EXPIRED_14D")
        try:
            body = patch_card_request(rendered_card)
            body_bytes = request_bytes(body)
        except ValueError as exc:
            raise BridgeError(str(exc)) from None
        token = (token_provider(config) if token_provider is not None else _default_token(config))
        if (not isinstance(token, str) or not TOKEN.fullmatch(token)
                or config.app_secret in token):
            raise BridgeError("FEISHU_TOKEN_FAILED")
        path = PROPOSED_MESSAGE_UPDATE_PATH_TEMPLATE.format(message_id=original_message_id)
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        }
        try:
            if http_request is not None:
                status, outcome = http_request("PATCH", path, headers, body_bytes, REQUEST_TIMEOUT)
            else:
                status, outcome = _default_http("PATCH", path, headers, body_bytes, REQUEST_TIMEOUT, config)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("FEISHU_PATCH_TRANSPORT_FAILURE exception_type=%s", type(exc).__name__)
            return None, {}
        if type(status) is not int or type(outcome) is not dict:
            return None, {}
        if status == 200 and type(outcome.get("code")) is int:
            return 200, outcome
        if status in {400, 401, 403, 404}:
            return status, outcome
        # 429 / 5xx / malformed JSON / unexpected status are ambiguous -> UNKNOWN_UPDATE.
        return None, {}

    return transport


def resolve_client05_sender_credentials(
    callback_config,
    *,
    approved_destination: str,
    credentials_directory: str | Path | None,
):
    """Resolve explicit default-off CLIENT05 callback credentials for Radar senders.

    Renderer opt-in alone never activates interactive controls. Requires:
    - explicit boolean `enabled: True`
    - protected `pairing_policy` file authorizing `(audience_open_id, approved_destination)`
    - existing `FEISHU_ACTION_KEY` read via `scoped_credential` (never printed or generated).
    """
    if callback_config is None:
        return None, None
    if type(callback_config) is not dict:
        raise BridgeError("CLIENT05_CALLBACK_CONFIG_INVALID")
    allowed = {"enabled", "pairing_policy", "audience_open_id", "enable_v6_terminal"}
    if "enabled" not in callback_config or not callback_config.keys() <= allowed or type(callback_config["enabled"]) is not bool:
        raise BridgeError("CLIENT05_CALLBACK_CONFIG_INVALID")
    if type(callback_config.get("enable_v6_terminal", False)) is not bool:
        raise BridgeError("CLIENT05_CALLBACK_CONFIG_INVALID")
    if callback_config["enabled"] is False:
        if callback_config.get("enable_v6_terminal", False):
            raise BridgeError("CLIENT05_CALLBACK_CONFIG_INVALID")
        return None, None
    if not {"enabled", "pairing_policy", "audience_open_id"} <= callback_config.keys():
        raise BridgeError("CLIENT05_CALLBACK_CONFIG_INVALID")
    audience = callback_config["audience_open_id"]
    policy_path = callback_config["pairing_policy"]
    if (type(audience) is not str or OPEN_ID.fullmatch(audience) is None
            or type(policy_path) is not str or not policy_path.startswith("/")
            or type(approved_destination) is not str or not IDENTIFIER.fullmatch(approved_destination)
            or not credentials_directory):
        raise BridgeError("CLIENT05_CALLBACK_CONFIG_INVALID")
    if callback_config.get("enable_v6_terminal", False):
        authorize(FeishuOrigin(audience, approved_destination, "om_sender_pair_check", 1),
                  Path(policy_path), home_chat_id=approved_destination)
    else:
        authorize(FeishuOrigin(audience, approved_destination, "om_sender_pair_check", 1), Path(policy_path))
    signing_key = scoped_credential(Path(credentials_directory), FEISHU_ACTION_KEY)
    return audience, signing_key


def require_deliverable(facade, card, *, radar_v2=False):
    if card_evidence(card) != "GENUINE":
        raise BridgeError("SYNTHETIC_FEISHU_FORBIDDEN")
    latest = facade.latest_cards(symbol=card["symbol"])
    if not latest or digest(latest[0]) != digest(card):
        raise BridgeError("STALE_CARD")
    terminal_risk = (radar_v2 and card.get("episode_id")
                     and card.get("episode_state") == "INVALID"
                     and card.get("reasons") in (["STRUCTURAL_INVALIDATION"], ["OPPOSING_4H_REGIME"], ["MISSED_NO_CHASE"]))
    if card["market_status"] == "SOURCE_BLOCKED" or (card["market_status"] == "INVALID" and not terminal_risk):
        raise BridgeError("SOURCE_BLOCKED")
    now = time.time_ns() // 1_000_000
    evaluated = card.get("evaluated_ms")
    if not positive_timestamp(evaluated) or not source_as_of(card) <= evaluated <= now:
        raise BridgeError("CARD_CLOCK_UNVERIFIED")
    if radar_v2 and now - source_as_of(card) > 240_000:
        raise BridgeError("STALE_CARD")
    expires = (card.get("episode") or {}).get("expires_at_ms")
    if card["market_status"] in {"WATCH", "EXECUTABLE"} and not positive_timestamp(expires):
        raise BridgeError("EXPIRY_UNKNOWN")
    if positive_timestamp(expires) and now >= expires:
        raise BridgeError("EXPIRED")


def radar_card_context(facade, card, *, legacy=False):
    root = radar_state_path(facade.state)
    if legacy and not root.exists():
        return facade.query("market_context", card_id=card["card_id"])
    return read_card_context(root, card, card_lane=card_evidence(card))


class FeishuSender:
    def __init__(self, facade, *, config_path=None, credentials_directory=None,
                 client05=False, client05_audience=None, client05_signing_key=None, client05_v6_terminal=False):
        self.facade = facade
        self.config_path = config_path if config_path is not None else radar_feishu_config(facade.state) if facade else None
        self.credentials_directory = credentials_directory

        if (client05_audience is None) != (client05_signing_key is None):
            raise BridgeError("REVIEW_CALLBACK_AUDIENCE_INVALID")
        if (type(client05) is not bool or type(client05_v6_terminal) is not bool
                or (client05_v6_terminal and (not client05 or client05_audience is None))):
            raise BridgeError("FEISHU_CONFIG_INVALID")
        self.client05_v6_terminal = client05_v6_terminal
        self.client05 = client05
        self.client05_audience = client05_audience
        self.client05_signing_key = client05_signing_key

    @staticmethod
    def _load_config_with_sha(path, *, expected_sha256=None):
        try:
            raw = protected_file(Path(path).absolute())
        except SourceBlocked as exc:
            code = "FEISHU_CONFIG_PERMISSIONS" if "PERMISSIONS" in exc.code else "FEISHU_CONFIG_UNAVAILABLE"
            raise BridgeError(code) from None
        return FeishuConfig.from_bytes(raw, expected_sha256=expected_sha256), hashlib.sha256(raw).hexdigest()

    def _resolve_s9_binding(self, s9_gate, s9_cycle_id, s9_known_shadow_card_ids=None, *, require_cycle_id=True):
        facade_gate = getattr(self.facade, "s9_gate", None) if self.facade is not None else None
        facade_cycle = getattr(self.facade, "s9_cycle_id", None) if self.facade is not None else None
        facade_shadows = getattr(self.facade, "s9_known_shadow_card_ids", None) if self.facade is not None else None

        if facade_gate is not None and s9_gate is not None and s9_gate is not facade_gate:
            raise BridgeError("S9_GATE_BINDING_CONFLICT")
        if facade_cycle is not None and s9_cycle_id is not None and s9_cycle_id != facade_cycle:
            raise BridgeError("S9_GATE_BINDING_CONFLICT")

        gate = s9_gate if s9_gate is not None else facade_gate
        cycle_id = s9_cycle_id if s9_cycle_id is not None else facade_cycle
        shadows = s9_known_shadow_card_ids if s9_known_shadow_card_ids is not None else facade_shadows

        if gate is None:
            if cycle_id is not None or shadows is not None:
                raise BridgeError("S9_GATE_BINDING_INCOMPLETE")
            return None, None, None
        if not isinstance(gate, S9PublicationGate):
            raise BridgeError("S9_VERIFIER_INVALID")
        if cycle_id is None:
            if require_cycle_id:
                raise BridgeError("S9_GATE_BINDING_INCOMPLETE")
            cycle_id = gate.resolve_current_cycle_id()
        return gate, cycle_id, shadows

    def send(
        self,
        card_id,
        *,
        live_feishu=False,
        expected_receive_id=None,
        radar_v2=False,
        expected_config_sha256=None,
        s9_gate=None,
        s9_cycle_id=None,
        s9_known_shadow_card_ids=None,
        review_audience=None,
        review_signing_key=None,
        deterministic_fallback=False,
    ):
        if live_feishu is not True and expected_receive_id is not None:
            raise BridgeError("FEISHU_DESTINATION_REQUIRES_LIVE_FLAG")
        active_gate, active_cycle_id, active_shadows = self._resolve_s9_binding(
            s9_gate, s9_cycle_id, s9_known_shadow_card_ids, require_cycle_id=True
        )
        intent = None
        if active_gate is not None:
            # Checkpoint 1a: fresh S9 verification BEFORE visibility/read/render.
            intent = active_gate.prepare_publication_intent(
                active_cycle_id,
                card_id=card_id,
                known_shadow_card_ids=active_shadows,
            )
        card = self.facade.card_detail(card_id)
        if active_gate is not None:
            # Checkpoint 1b: validate card payload & fresh recheck BEFORE render.
            assert intent is not None
            intent = active_gate.recheck_publication_intent(
                intent,
                expected_card_id=card_id,
                known_shadow_card_ids=active_shadows,
                card=card,
            )
        context_read = None
        if radar_v2:
            if live_feishu and expected_receive_id is None:
                raise BridgeError("RADAR_V2_DESTINATION_REQUIRED")
            context_read = radar_card_context(self.facade, card)
        rendered = render_card(card, market_context=context_read) if radar_v2 else render_card(card)
        if review_audience is not None or review_signing_key is not None:
            if expected_receive_id is None:
                raise BridgeError("REVIEW_CALLBACK_DESTINATION_REQUIRED")
            rendered = with_review_buttons(rendered, card, chat_id=expected_receive_id,
                                           sender_open_id=review_audience, signing_key=review_signing_key)
        if deterministic_fallback is True:
            if not radar_v2 or card["market_status"] not in ("WATCH", "EXECUTABLE"):
                raise BridgeError("DETERMINISTIC_FALLBACK_CARD_INVALID")
            rendered = label_deterministic_fallback(rendered)
        radar = {}
        if context_read is not None:
            context = context_read["context"]
            radar = {"radar_v2": {"context": context["context_status"] if context else context_read["reason"],
                                  "render": "V2" if context else "V2_DEGRADED",
                                  "source_sha": context["source_sha"] if context else None}}

        def result(outcome, *, s9_meta=None):
            if radar_v2:
                # A past delivery can be V1 or V2. The unchanged durable key
                # identifies the logical card across formats.
                radar["radar_v2"]["delivery"] = outcome["status"]
                if outcome["status"] == "ALREADY_SENT":
                    radar["radar_v2"]["delivery_format"] = "PRIOR_FORMAT_UNKNOWN"
            combined = outcome | radar
            if s9_meta is not None:
                combined["s9_publication"] = s9_meta
            return combined

        if live_feishu is not True:
            s9_dry_meta = {"intent": intent.to_dict()} if intent is not None else None
            return result({"status": "DRY_RUN", "card_id": card_id, "card": rendered}, s9_meta=s9_dry_meta)
        if expected_config_sha256 is not None and (
            (not radar_v2 and active_gate is None)
            or not isinstance(expected_config_sha256, str)
            or not re.fullmatch(r"[a-f0-9]{64}", expected_config_sha256)
        ):
            raise BridgeError("FEISHU_CONFIG_BINDING_INVALID")
        loaded_config_sha256 = None
        if active_gate is not None:
            config, loaded_config_sha256 = self._load_config_with_sha(
                self.config_path, expected_sha256=expected_config_sha256
            )
        else:
            config = (FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)
                      if expected_config_sha256 is not None else FeishuConfig.load(self.config_path))
        if expected_receive_id is not None and (
            not isinstance(expected_receive_id, str)
            or not IDENTIFIER.fullmatch(expected_receive_id)
            or not hmac.compare_digest(expected_receive_id, config.receive_id)
        ):
            raise BridgeError("FEISHU_DESTINATION_MISMATCH")
        if review_audience is not None and config.receive_id_type != "chat_id":
            raise BridgeError("REVIEW_CALLBACK_DESTINATION_REQUIRED")
        if radar_v2 and active_gate is None and self._native_radar_enabled(config):
            rendered = render_opportunity_candidate(
                card, client05=True, market_context=context_read,
                delivery_label=DELIVERY_LABEL_FALLBACK if deterministic_fallback else None,
            )["card_unified"]
        key = DeliveryKey(card_id, config.receive_id, digest(card))
        if active_gate is None:
            return result(self._send_rendered(
                Outbox(self.facade.state), key, config, rendered,
                lambda: require_deliverable(self.facade, card, radar_v2=radar_v2),
            ))

        assert intent is not None
        dual_identity = build_dual_delivery_identity(
            intent,
            card_id=card_id,
            receive_id=config.receive_id,
            card_digest=key.card_digest,
        )

        def revalidate_s9():
            require_deliverable(self.facade, card, radar_v2=radar_v2)
            fresh = active_gate.recheck_publication_intent(
                intent,
                expected_card_id=card_id,
                known_shadow_card_ids=active_shadows,
                card=card,
            )
            active_gate.verify_delivery_target(
                receive_id=config.receive_id,
                feishu_config_sha256=loaded_config_sha256,
                intent=fresh,
            )
            return fresh

        outcome = self._send_rendered(
            Outbox(self.facade.state),
            key,
            config,
            rendered,
            revalidate_s9,
            post_claim_revalidate=revalidate_s9,
        )
        return result(outcome, s9_meta={"dual_delivery_identity": dual_identity.to_dict()})

    def send_event_advisory(self, event, advisory, *, expected_receive_id, expected_config_sha256, authorized,
                            clock_ms, deadline_ms):
        if type(advisory) is not EventAdvisoryV2 or event.source_lane != "PERSONAL_PUBLIC_MARKET_GENUINE":
            raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")
        advisory = validate_event_advisory_v2(advisory.to_json_object())
        if advisory.verification_status != "VERIFIED" or not sha256_text(expected_config_sha256):
            raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")
        config = FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)
        if config.receive_id != expected_receive_id:
            raise BridgeError("FEISHU_DESTINATION_MISMATCH")
        card = self.facade.card_detail(event.source_card_id)
        generated_ms = utc_milliseconds(advisory.generated_utc)

        def revalidate():
            if authorized() is not True or not generated_ms <= clock_ms() < deadline_ms:
                raise BridgeError("FEISHU_ADVISORY_NOT_AUTHORIZED")
            require_deliverable(self.facade, card, radar_v2=True)
            FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)

        rendered = render_event_advisory_v2(event, advisory)
        if rendered is None:
            raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")
        key = DeliveryKey(advisory.advisory_id, config.receive_id, digest(rendered))
        outbox = Outbox(self.facade.state)
        result = self._send_rendered(outbox, key, config, rendered, revalidate, post_claim_revalidate=revalidate)
        return {"advisory_id": advisory.advisory_id, "status": result["status"],
                "delivery_status": outbox.delivery_state(key)}

    def _native_radar_enabled(self, config, *, include_trade_actions=False):
        return self.client05 or (config.native_radar_cards and not include_trade_actions)

    def _attach_unified_buttons(
        self,
        rendered_v4: dict,
        card: dict,
        *,
        view,
        revision: int,
        config: FeishuConfig,
        review_audience: str | None,
        review_signing_key: bytes | None,
        include_trade_actions: bool,
        trade_mode: str,
        now_ms: int,
        skip_if_terminal: bool = False,
    ) -> tuple[dict, bool, bool]:
        if self._native_radar_enabled(config, include_trade_actions=include_trade_actions):
            from .client05_cards import render_opportunity
            from .client05_interaction import bind_actions

            if include_trade_actions:
                raise BridgeError("CLIENT05_TRADE_FORBIDDEN")
            if view.is_terminal or not view.allow_state_writing_actions:
                return rendered_v4, False, False
            from .public_history import read_bound_history

            if self.client05_v6_terminal and self.facade is not None:
                from .production_history import projected_history
                history_path = getattr(self.facade, "public_history_path", None) or self.facade.state / "public_history_4h.json"
                history = projected_history(history_path, card, "4h")
            else:
                history = read_bound_history(self.facade.state, card) if self.facade is not None else None
            if self.client05_audience is None:
                return (render_opportunity(view, card, history=history) if history else rendered_v4), False, False
            if config.receive_id_type != "chat_id":
                raise BridgeError("REVIEW_CALLBACK_DESTINATION_REQUIRED")
            binder = bind_actions(
                "candidate", card["card_id"], chat_id=config.receive_id, sender_open_id=self.client05_audience,
                signing_key=self.client05_signing_key, symbol=card["symbol"], revision=revision,
                **({"expected_chat_id": config.receive_id} if self.client05_v6_terminal else {}),
            )
            frames = None
            if self.client05_v6_terminal and self.facade is not None:
                frames = {frame: projected for frame in ("1h", "15m")
                          if (projected := projected_history(history_path, card, frame)) is not None}
            return render_opportunity(view, card, action=binder, history=history, history_frames=frames), True, False
        if review_audience is None and review_signing_key is None:
            return rendered_v4, False, False
        if config.receive_id_type != "chat_id":
            raise BridgeError("REVIEW_CALLBACK_DESTINATION_REQUIRED")
        if skip_if_terminal and (
            view.is_terminal or view.is_expired or card.get("market_status") not in ("WATCH", "EXECUTABLE")
        ):
            return rendered_v4, False, False
        updated = with_unified_review_buttons(
            rendered_v4,
            card,
            chat_id=config.receive_id,
            sender_open_id=review_audience,
            signing_key=review_signing_key,
            view=view,
            revision=revision,
            include_unified_envelope=True,
            now_ms=now_ms,
            include_trade_actions=include_trade_actions,
            trade_mode=trade_mode,
        )
        return updated, True, bool(include_trade_actions)

    def send_horizon_advisory(
        self, event, card, context, advisory, *, metadata, owner_policy, sizing,
        expected_receive_id, expected_config_sha256, authorized, clock_ms, deadline_ms,
        render_mode=RENDER_MODE_DUAL_CARD, delivery_label: str | None = None,
        advisory_note: str | None = None,
        risk_policy=None, instrument_leverage=None,
        atr_4h=None, router_state=None, exit_fractions=None, runner_note=None,
        revision: int = 1,
        review_audience: str | None = None,
        review_signing_key: bytes | None = None,
        include_trade_actions: bool = False,
        trade_mode: str = DEFAULT_TRADE_MODE,
    ):
        """Send bound Card A + Card B (default DUAL_CARD) or opt-in UNIFIED_PREMIUM_V4 via outbox."""
        if render_mode not in RENDER_MODES:
            raise BridgeError("INVALID_RENDER_MODE")
        if (event.source_lane != "PERSONAL_PUBLIC_MARKET_GENUINE"
                or sizing.status != "OK"
                or not sha256_text(expected_config_sha256)):
            raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")
        if advisory is None:
            if render_mode != RENDER_MODE_UNIFIED_PREMIUM_V4:
                raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")
            generated_ms = card.get("evaluated_ms")
            if not positive_timestamp(generated_ms):
                raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")
        else:
            if type(advisory) is not EventAdvisoryV2:
                raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")
            advisory = validate_event_advisory_v2(advisory.to_json_object())
            generated_ms = utc_milliseconds(advisory.generated_utc)

        def revalidate():
            now_ms = clock_ms()
            if authorized() is not True or not generated_ms <= now_ms < deadline_ms:
                raise BridgeError("FEISHU_ADVISORY_NOT_AUTHORIZED")
            require_event_card_binding(event, card, context)
            require_advisory_metadata_binding(
                metadata, card=card, event=event, now_ms=now_ms,
                authoritative_policy=owner_policy, sizing=sizing,
            )
            current_config = FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)
            if current_config.receive_id != expected_receive_id:
                raise BridgeError("FEISHU_DESTINATION_MISMATCH")
            return current_config

        config = revalidate()
        outbox = Outbox(self.facade.state)
        if render_mode == RENDER_MODE_UNIFIED_PREMIUM_V4:
            now_render_ms = clock_ms()
            composed = render_opportunity_candidate(
                card,
                render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4,
                client05=self._native_radar_enabled(config, include_trade_actions=include_trade_actions),
                market_context=context,
                event=event,
                advisory=advisory,
                delivery_label=delivery_label,
                advisory_note=advisory_note,
                advisory_metadata=metadata,
                authoritative_policy=owner_policy,
                sizing=sizing,
                risk_policy=risk_policy,
                instrument_leverage=instrument_leverage,
                atr_4h=atr_4h,
                router_state=router_state,
                exit_fractions=exit_fractions,
                runner_note=runner_note,
                revision=revision,
                now_ms=now_render_ms,
            )
            view = composed["view"]
            unified_card, buttons_attached, trade_buttons_attached = self._attach_unified_buttons(
                composed["card_unified"],
                card,
                view=view,
                revision=revision,
                config=config,
                review_audience=review_audience,
                review_signing_key=review_signing_key,
                include_trade_actions=include_trade_actions,
                trade_mode=trade_mode,
                now_ms=now_render_ms,
            )
            payload_digest = digest(unified_card)
            key = DeliveryKey(event.source_card_id, config.receive_id, payload_digest)
            sent = self._send_rendered(
                outbox, key, config, unified_card, revalidate, post_claim_revalidate=revalidate,
            )
            result = {
                "card_id": event.source_card_id,
                "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
                "status": sent["status"],
                "card_unified": outbox.delivery_state(key),
                "revision": revision,
            }
            if buttons_attached:
                result["review_buttons_attached"] = True
            if trade_buttons_attached:
                result["trade_buttons_attached"] = True
            if "message_id" in sent:
                result["message_id"] = sent["message_id"]
                if view.episode_id and view.source_publication_sha256 and revision == 1:
                    lifecycle = "EXPIRED" if view.is_expired and view.market_status != "INVALID" else view.market_status
                    anchor_key = CardUpdateKey(
                        original_message_id=sent["message_id"],
                        receive_id=config.receive_id,
                        episode_id=view.episode_id,
                        candidate_id=view.candidate_id or view.card_id,
                        source_publication_sha256=view.source_publication_sha256,
                        revision=1,
                        lifecycle_status=lifecycle,
                        payload_digest=payload_digest,
                    )
                    CardUpdateOutbox(self.facade.state).record_initial_delivery(anchor_key, state="PROVIDER_ACK")
                    result["anchor_recorded"] = True
            return result

        rendered = render_event_cards_v2(
            card, context, event, advisory=advisory, advisory_metadata=metadata, now_ms=clock_ms(),
        )
        result = {"card_id": event.source_card_id}
        for component, identity in (("card_a", event.source_card_id), ("card_b", advisory.advisory_id)):
            if rendered[component] is None:
                continue
            key = DeliveryKey(identity, config.receive_id, digest(rendered[component]))
            sent = self._send_rendered(outbox, key, config, rendered[component], revalidate,
                                       post_claim_revalidate=revalidate)
            result["status"] = sent["status"]
            result[component] = outbox.delivery_state(key)
            if sent["status"] not in {"SENT", "ALREADY_SENT"}:
                break
        return result

    def update_unified_card(
        self,
        *,
        original_message_id: str,
        revision: int,
        card: dict,
        market_context=None,
        event=None,
        advisory: EventAdvisoryV2 | None = None,
        delivery_label: str | None = None,
        advisory_metadata=None,
        authoritative_policy=None,
        sizing=None,
        assessment=None,
        risk_policy=None,
        instrument_leverage=None,
        atr_4h=None,
        exit_fractions=None,
        runner_note: str | None = None,
        expected_receive_id: str,
        expected_config_sha256: str,
        authorized,
        clock_ms,
        deadline_ms: int | None = None,
        enable_card_update: bool = NATIVE_CARD_UPDATE_DEFAULT_ENABLED,
        update_transport=None,
        is_historical_demo: bool = False,
        stale_advisory_policy: str = "REJECT",
        review_audience: str | None = None,
        review_signing_key: bytes | None = None,
        include_trade_actions: bool = False,
        trade_mode: str = DEFAULT_TRADE_MODE,
        before_send=None,
        expected_previous_revision=None,
        record_update_key=None,
    ) -> dict:
        """Isolated, default-off original-message card update primitive (NOT_VERIFIED live API).

        Requires explicit opt-in (`enable_card_update=True`) and a mock/injected
        `update_transport` because native Feishu card-update endpoints are
        NOT_VERIFIED from local repository code.
        """
        if enable_card_update is not True:
            raise BridgeError("CARD_UPDATE_DEFAULT_OFF_NOT_VERIFIED")
        if not callable(update_transport):
            raise BridgeError("CARD_UPDATE_NATIVE_API_NOT_VERIFIED")
        if is_historical_demo or card_evidence(card) != "GENUINE":
            raise BridgeError("SYNTHETIC_FEISHU_FORBIDDEN")
        if not sha256_text(expected_config_sha256):
            raise BridgeError("FEISHU_CONFIG_BINDING_INVALID")
        if type(revision) is not int or revision < 1:
            raise BridgeError("INVALID_CARD_REVISION")

        def revalidate():
            now_ms = clock_ms()
            if authorized() is not True:
                raise BridgeError("CARD_UPDATE_NOT_AUTHORIZED")
            if deadline_ms is not None and now_ms >= deadline_ms:
                raise BridgeError("CARD_UPDATE_EXPIRED")
            current_config = FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)
            if not hmac.compare_digest(current_config.receive_id, expected_receive_id):
                raise BridgeError("FEISHU_DESTINATION_MISMATCH")
            if expected_previous_revision is not None and (
                current_config.receive_id_type != "chat_id" or self.client05_audience is None
                or not self._native_radar_enabled(current_config, include_trade_actions=include_trade_actions)
            ):
                raise BridgeError("REVIEW_CALLBACK_DESTINATION_REQUIRED")
            if event is not None:
                require_event_card_binding(event, card, market_context)
            require_advisory_metadata_binding(
                advisory_metadata,
                card=card,
                event=event,
                now_ms=now_ms,
                authoritative_policy=authoritative_policy,
                sizing=sizing,
            )
            return current_config, now_ms

        config, now_ms = revalidate()
        composed = render_opportunity_candidate(
            card,
            render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4,
            client05=self._native_radar_enabled(config, include_trade_actions=include_trade_actions),
            market_context=market_context,
            event=event,
            advisory=advisory,
            delivery_label=delivery_label,
            advisory_metadata=advisory_metadata,
            authoritative_policy=authoritative_policy,
            sizing=sizing,
            assessment=assessment,
            risk_policy=risk_policy,
            instrument_leverage=instrument_leverage,
            atr_4h=atr_4h,
            exit_fractions=exit_fractions,
            runner_note=runner_note,
            revision=revision,
            now_ms=now_ms,
            stale_advisory_policy=stale_advisory_policy,
            is_historical_demo=False,
        )
        view = composed["view"]
        rendered, _, _ = self._attach_unified_buttons(
            composed["card_unified"],
            card,
            view=view,
            revision=revision,
            config=config,
            review_audience=review_audience,
            review_signing_key=review_signing_key,
            include_trade_actions=include_trade_actions,
            trade_mode=trade_mode,
            now_ms=now_ms,
            skip_if_terminal=True,
        )
        if not view.episode_id or not view.source_publication_sha256:
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        lifecycle = "EXPIRED" if view.is_expired and view.market_status != "INVALID" else view.market_status
        update_key = CardUpdateKey(
            original_message_id=original_message_id,
            receive_id=config.receive_id,
            episode_id=view.episode_id,
            candidate_id=view.candidate_id or view.card_id,
            source_publication_sha256=view.source_publication_sha256,
            revision=revision,
            lifecycle_status=lifecycle,
            payload_digest=digest(rendered),
        )
        update_outbox = CardUpdateOutbox(self.facade.state)
        if expected_previous_revision is not None:
            from .client05_cards import render_opportunity
            from .client05_interaction import bind_actions

            if view.advisory.state != "VERIFIED" or view.is_terminal or not view.allow_state_writing_actions:
                raise BridgeError("CLIENT07_UPDATE_RESULT_NOT_CURRENT")
            binder = bind_actions(
                "candidate", card["card_id"], chat_id=config.receive_id, sender_open_id=self.client05_audience,
                signing_key=self.client05_signing_key, symbol=card["symbol"], revision=revision,
                **({"expected_chat_id": config.receive_id} if self.client05_v6_terminal else {}),
            )
            if self.client05_v6_terminal:
                from .production_history import projected_history
                history_path = getattr(self.facade, "public_history_path", None) or self.facade.state / "public_history_4h.json"
                history = projected_history(history_path, card, "4h")
                frames = {frame: projected for frame in ("1h", "15m")
                          if (projected := projected_history(history_path, card, frame)) is not None}
                rendered = render_opportunity(view, card, action=binder, ai_state="COMPLETE",
                                              history=history, history_frames=frames, workspace=True)
            else:
                rendered = render_opportunity(view, card, action=binder, ai_state="COMPLETE")
            update_key = CardUpdateKey(
                original_message_id, config.receive_id, view.episode_id, view.candidate_id or view.card_id,
                view.source_publication_sha256, revision, lifecycle, digest(rendered),
            )
        if record_update_key is not None:
            record_update_key(update_key)
        prior = update_outbox.prior_result(update_key)
        if prior is not None:
            return prior | {"native_update_api_status": NATIVE_CARD_UPDATE_VERIFICATION_STATUS}

        revalidate()
        prior = (update_outbox.claim(update_key) if expected_previous_revision is None
                 else update_outbox.claim(update_key, expected_previous=expected_previous_revision))
        if prior is not None:
            return prior | {"native_update_api_status": NATIVE_CARD_UPDATE_VERIFICATION_STATUS}
        try:
            revalidate()
        except BaseException:
            with suppress(Exception):
                update_outbox.finish(update_key, "FAILED")
            raise

        try:
            status, outcome = update_transport(original_message_id, rendered, update_key, config)
        except BridgeError as exc:
            result = update_outbox.finish(update_key, "FAILED")
            return result | {
                "native_update_api_status": NATIVE_CARD_UPDATE_VERIFICATION_STATUS,
                "fallback_reason": exc.code,
            }
        except Exception as exc:  # noqa: BLE001
            LOG.warning("FEISHU_CARD_UPDATE_FAILURE exception_type=%s", type(exc).__name__)
            status, outcome = None, {}

        outcome = outcome if type(outcome) is dict else {}
        code = outcome.get("code")
        if status == 200 and type(code) is int and code == 0:
            result = update_outbox.finish(update_key, "PROVIDER_ACK")
        elif (status == 200 and type(code) is int and code != 0) or status in {400, 401, 403, 404}:
            result = update_outbox.finish(update_key, "FAILED")
        else:
            result = update_outbox.finish(update_key, "UNKNOWN_UPDATE")
        return result | {"native_update_api_status": NATIVE_CARD_UPDATE_VERIFICATION_STATUS}

    def send_unified_opportunity(
        self,
        *,
        card: dict,
        market_context=None,
        event=None,
        advisory: EventAdvisoryV2 | None = None,
        delivery_label: str | None = None,
        advisory_note: str | None = None,
        assessment=None,
        sizing=None,
        risk_policy=None,
        instrument_leverage=None,
        atr_4h=None,
        router_state=None,
        revision: int = 1,
        expected_receive_id: str,
        expected_config_sha256: str,
        authorized,
        clock_ms,
        deadline_ms: int,
        review_audience: str | None = None,
        review_signing_key: bytes | None = None,
        include_trade_actions: bool = False,
        trade_mode: str = DEFAULT_TRADE_MODE,
        before_send=None,
    ) -> dict:
        """Send one bounded JSON 2.0 V4 unified opportunity card for a B2 control card via Outbox."""
        if card_evidence(card) != "GENUINE" or not sha256_text(expected_config_sha256):
            raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")
        if advisory is not None:
            if type(advisory) is not EventAdvisoryV2:
                raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")
            advisory = validate_event_advisory_v2(advisory.to_json_object())
            generated_ms = utc_milliseconds(advisory.generated_utc)
        else:
            generated_ms = card.get("evaluated_ms")
            if not positive_timestamp(generated_ms):
                raise BridgeError("FEISHU_ADVISORY_NOT_ELIGIBLE")

        def revalidate():
            now_ms = clock_ms()
            if authorized() is not True or not generated_ms <= now_ms < deadline_ms:
                raise BridgeError("FEISHU_ADVISORY_NOT_AUTHORIZED")
            require_deliverable(self.facade, card, radar_v2=True)
            if event is not None:
                require_event_card_binding(event, card, market_context)
            current_config = FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)
            if not hmac.compare_digest(current_config.receive_id, expected_receive_id):
                raise BridgeError("FEISHU_DESTINATION_MISMATCH")
            return current_config

        config = revalidate()
        now_render_ms = clock_ms()
        composed = render_opportunity_candidate(
            card,
            render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4,
            client05=self._native_radar_enabled(config, include_trade_actions=include_trade_actions),
            market_context=market_context,
            event=event,
            advisory=advisory,
            delivery_label=delivery_label,
            advisory_note=advisory_note,
            assessment=assessment,
            sizing=sizing,
            risk_policy=risk_policy,
            instrument_leverage=instrument_leverage,
            atr_4h=atr_4h,
            router_state=router_state,
            revision=revision,
            now_ms=now_render_ms,
        )
        view = composed["view"]
        unified_card, buttons_attached, trade_buttons_attached = self._attach_unified_buttons(
            composed["card_unified"],
            card,
            view=view,
            revision=revision,
            config=config,
            review_audience=review_audience,
            review_signing_key=review_signing_key,
            include_trade_actions=include_trade_actions,
            trade_mode=trade_mode,
            now_ms=now_render_ms,
            skip_if_terminal=True,
        )
        payload_digest = digest(unified_card)
        outbox = Outbox(self.facade.state)
        key = DeliveryKey(card["card_id"], config.receive_id, payload_digest)
        if before_send is not None:
            if not callable(before_send):
                raise BridgeError("FEISHU_BEFORE_SEND_INVALID")
            if before_send(key) is False:
                return {
                    "card_id": card["card_id"],
                    "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
                    "status": "SKIPPED",
                    "delivery_status": "SUPPRESSED_DUPLICATE_EFFECT",
                    "revision": revision,
                }
        sent = self._send_rendered(
            outbox, key, config, unified_card, revalidate, post_claim_revalidate=revalidate,
        )
        result = {
            "card_id": card["card_id"],
            "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
            "status": sent["status"],
            "delivery_status": outbox.delivery_state(key),
            "revision": revision,
        }
        if buttons_attached:
            result["review_buttons_attached"] = True
        if trade_buttons_attached:
            result["trade_buttons_attached"] = True
        if "message_id" in sent:
            result["message_id"] = sent["message_id"]
            if view.episode_id and view.source_publication_sha256 and revision == 1:
                lifecycle = "EXPIRED" if view.is_expired and view.market_status != "INVALID" else view.market_status
                anchor_key = CardUpdateKey(
                    original_message_id=sent["message_id"],
                    receive_id=config.receive_id,
                    episode_id=view.episode_id,
                    candidate_id=view.candidate_id or view.card_id,
                    source_publication_sha256=view.source_publication_sha256,
                    revision=1,
                    lifecycle_status=lifecycle,
                    payload_digest=payload_digest,
                )
                CardUpdateOutbox(self.facade.state).record_initial_delivery(anchor_key, state="PROVIDER_ACK")
                result["anchor_recorded"] = True
        return result

    def send_trade_card(
        self,
        *,
        card_id: str,
        card_type: str,
        card_payload: dict,
        trade_mode: str = DEFAULT_TRADE_MODE,
        live_feishu: bool = False,
        expected_receive_id: str | None = None,
        expected_config_sha256: str | None = None,
        authorized=None,
        clock_ms=None,
        deadline_ms: int | None = None,
    ) -> dict:
        """Deliver or dry-run a V4 Trade Card (Opportunity/Position/Order/Confirmation).

        Never submits or executes an exchange order; delivery only renders a Feishu card.
        """
        if not isinstance(card_id, str) or not IDENTIFIER.fullmatch(card_id):
            raise BridgeError("TRADE_CARD_ID_INVALID")
        if card_type not in TRADE_CARD_TYPES:
            raise BridgeError("TRADE_CARD_TYPE_INVALID")
        if type(card_payload) is not dict or card_payload.get("schema") != "2.0" or type(card_payload.get("body")) is not dict:
            raise BridgeError("UNIFIED_V4_CARD_REQUIRED")
        mode = normalize_trade_mode(trade_mode)

        if live_feishu is not True:
            if expected_receive_id is not None:
                raise BridgeError("FEISHU_DESTINATION_REQUIRES_LIVE_FLAG")
            return {
                "status": "DRY_RUN",
                "card_id": card_id,
                "card_type": card_type,
                "trade_mode": mode,
                "execution_triggered": False,
                "card": card_payload,
            }

        if not sha256_text(expected_config_sha256) or not callable(authorized) or not callable(clock_ms):
            raise BridgeError("TRADE_CARD_DELIVERY_NOT_AUTHORIZED")
        if deadline_ms is not None and not positive_timestamp(deadline_ms):
            raise BridgeError("TRADE_CARD_DELIVERY_NOT_AUTHORIZED")

        def revalidate():
            now_ms = clock_ms()
            if authorized() is not True or (deadline_ms is not None and now_ms >= deadline_ms):
                raise BridgeError("TRADE_CARD_DELIVERY_NOT_AUTHORIZED")
            current_config = FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)
            if expected_receive_id is None or not hmac.compare_digest(current_config.receive_id, expected_receive_id):
                raise BridgeError("FEISHU_DESTINATION_MISMATCH")
            return current_config

        config = revalidate()
        outbox = Outbox(self.facade.state)
        key = DeliveryKey(f"trade:{card_type}:{card_id}", config.receive_id, digest(card_payload))
        sent = self._send_rendered(outbox, key, config, card_payload, revalidate, post_claim_revalidate=revalidate)
        return {
            "card_id": card_id,
            "card_type": card_type,
            "trade_mode": mode,
            "status": sent["status"],
            "delivery_status": outbox.delivery_state(key),
            "execution_triggered": False,
            **({"message_id": sent["message_id"]} if "message_id" in sent else {}),
        }

    def send_market_summary(
        self,
        view: MarketSummaryViewV1,
        *,
        config_identity_sha256: str,
        expected_receive_id: str,
        expected_config_sha256: str,
        authorized,
        clock_ms,
        deadline_ms: int,
    ) -> dict:
        """Deliver at most one 4H ALL-SYMBOL V4 summary per (destination, 4H tick, config identity).

        Never bypasses publication or authorization checks to send an all-missing diagnostic.
        """
        if type(view) is not MarketSummaryViewV1:
            raise BridgeError("MARKET_SUMMARY_VIEW_REQUIRED")
        if view.evidence_lane != "GENUINE":
            raise BridgeError("SYNTHETIC_FEISHU_FORBIDDEN")
        if (
            not view.deliverable_publication_ready
            or view.valid_fact_count < 1
            or not sha256_text(view.source_publication_sha256)
            or view.tick_ms % SUMMARY_CADENCE_MS != 0
        ):
            raise BridgeError("SUMMARY_PUBLICATION_NOT_DELIVERABLE")
        if not sha256_text(config_identity_sha256) or not sha256_text(expected_config_sha256):
            raise BridgeError("FEISHU_CONFIG_BINDING_INVALID")

        def revalidate():
            now_ms = clock_ms()
            if authorized() is not True or not view.tick_ms <= now_ms < deadline_ms:
                raise BridgeError("SUMMARY_DELIVERY_NOT_AUTHORIZED")
            current_config = FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)
            if not hmac.compare_digest(current_config.receive_id, expected_receive_id):
                raise BridgeError("FEISHU_DESTINATION_MISMATCH")
            return current_config

        config = revalidate()
        if self._native_radar_enabled(config):
            from .client05_cards import render_overview
            from .client05_interaction import bind_actions, overview_binding

            binder = None
            if self.client05_audience is not None:
                if config.receive_id_type != "chat_id":
                    raise BridgeError("REVIEW_CALLBACK_DESTINATION_REQUIRED")
                binder = bind_actions(
                    "overview", overview_binding(view), chat_id=config.receive_id,
                    sender_open_id=self.client05_audience, signing_key=self.client05_signing_key,
                    symbol=view.configured_symbols[0],
                    **({"expected_chat_id": config.receive_id} if self.client05_v6_terminal else {}),
                )
            if self.client05_v6_terminal:
                rendered = render_overview(view, action=binder, center=True, risk=True)
            else:
                rendered = render_overview(view, action=binder)
        else:
            rendered = render_market_summary_card(view)
        payload_digest = digest(rendered)
        key = SummaryDeliveryKey(
            receive_id=config.receive_id,
            tick_ms=view.tick_ms,
            config_sha256=config_identity_sha256,
            source_publication_sha256=view.source_publication_sha256,
            summary_id=view.summary_id,
            universe_digest=view.universe_digest,
            payload_digest=payload_digest,
        )
        ledger = SummaryDeliveryOutbox(self.facade.state)
        prior = ledger.prior_result(key)
        if prior is not None:
            return prior

        revalidate()
        host, port = endpoint(config.base_url)
        context = tls_context()
        _, credential = post_json(
            host, port, context, TOKEN_PATH,
            {"app_id": config.app_id, "app_secret": config.app_secret},
        )
        token = credential.get("tenant_access_token")
        if (
            type(credential.get("code")) is not int
            or credential["code"] != 0
            or not isinstance(token, str)
            or not TOKEN.fullmatch(token)
        ):
            raise BridgeError("FEISHU_TOKEN_FAILED")

        revalidate()
        prior = ledger.claim(key)
        if prior is not None:
            return prior
        try:
            revalidate()
        except BaseException:
            with suppress(Exception):
                ledger.finish(key, "FAILED")
            raise

        status, outcome = post_json(
            host,
            port,
            context,
            MESSAGES_PATH + "?" + urlencode({"receive_id_type": config.receive_id_type}),
            interactive_request(rendered, config.receive_id, key.provider_uuid()),
            token=token,
        )
        code, data = outcome.get("code"), outcome.get("data")
        if status == 200 and type(code) is int and code == 0 and isinstance(data, dict):
            message_id = data.get("message_id")
            if (
                isinstance(message_id, str)
                and IDENTIFIER.fullmatch(message_id)
                and config.app_secret not in message_id
                and token not in message_id
            ):
                return ledger.finish(key, "PROVIDER_ACK", message_id)
        if (status == 200 and type(code) is int and code != 0) or status in {400, 401, 403, 404}:
            return ledger.finish(key, "FAILED")
        return ledger.finish(key, "UNKNOWN_DELIVERY")

    def send_guardian_alert(self, alert, *, expected_receive_id, expected_config_sha256, authorized, clock_ms):
        """Send a typed critical Guardian alert via the shared durable outbox."""
        if type(alert) is not GuardianAlertV1 or alert.severity != "CRITICAL":
            raise BridgeError("CRITICAL_GUARDIAN_ALERT_REQUIRED")
        if not sha256_text(expected_config_sha256):
            raise BridgeError("FEISHU_CONFIG_BINDING_INVALID")
        config = FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)
        if config.receive_id != expected_receive_id or config.receive_id_type not in {"open_id", "chat_id"}:
            raise BridgeError("FEISHU_DESTINATION_MISMATCH")
        generated_ms = utc_milliseconds(alert.generated_utc)

        def revalidate():
            if authorized() is not True or not 0 <= clock_ms() - generated_ms < 60_000:
                raise BridgeError("GUARDIAN_DELIVERY_NOT_AUTHORIZED")
            FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)

        rendered = render_guardian_alert_card(
            alert, include_private_levels=False, native=config.native_guardian_alerts,
        )
        key = DeliveryKey(alert.alert_id, config.receive_id, digest(rendered))
        outbox = Outbox(self.facade.state)
        result = self._send_rendered(outbox, key, config, rendered, revalidate, post_claim_revalidate=revalidate)
        return {"alert_id": alert.alert_id, "status": result["status"], "delivery_status": outbox.delivery_state(key)}

    def send_guardian_incident_transition(
        self,
        transition,
        notification_key: str,
        *,
        expected_receive_id: str,
        expected_config_sha256: str,
        authorized,
        clock_ms,
    ) -> dict:
        """Send a deterministic NO-LLM Guardian incident transition (including RECOVERY) via Outbox."""
        from quant_core.position_guardian import DELIVERY_LABEL_NO_LLM

        from .guardian_incidents import (
            INCIDENT_NOTIFY_REASONS,
            IncidentTransition,
            render_guardian_incident_card,
        )

        if (type(transition) is not IncidentTransition
                or transition.should_notify is not True
                or transition.notify_reason not in INCIDENT_NOTIFY_REASONS):
            raise BridgeError("GUARDIAN_INCIDENT_TRANSITION_REQUIRED")
        if not sha256_text(notification_key) or not sha256_text(expected_config_sha256):
            raise BridgeError("FEISHU_CONFIG_BINDING_INVALID")
        reason = transition.notify_reason
        if reason == "RECOVERY":
            if (transition.incident.state != "RECOVERED"
                    or transition.incident.max_severity != "CRITICAL"
                    or not positive_timestamp(transition.incident.recovered_ms)):
                raise BridgeError("GUARDIAN_INCIDENT_TRANSITION_REQUIRED")
            event_ms = transition.incident.recovered_ms
        else:
            alert = transition.alert
            if (type(alert) is not GuardianAlertV1 or alert.severity != "CRITICAL"
                    or alert.bypass_llm is not True or alert.delivery_label != DELIVERY_LABEL_NO_LLM):
                raise BridgeError("CRITICAL_GUARDIAN_ALERT_REQUIRED")
            event_ms = utc_milliseconds(alert.generated_utc)

        config = FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)
        if config.receive_id != expected_receive_id or config.receive_id_type not in {"open_id", "chat_id"}:
            raise BridgeError("FEISHU_DESTINATION_MISMATCH")

        def revalidate():
            if authorized() is not True or not 0 <= clock_ms() - event_ms < 60_000:
                raise BridgeError("GUARDIAN_DELIVERY_NOT_AUTHORIZED")
            FeishuConfig.load(self.config_path, expected_sha256=expected_config_sha256)

        rendered = render_guardian_incident_card(
            transition, include_private_levels=False, native=config.native_guardian_alerts,
        )
        key = DeliveryKey(f"guardian-incident:{notification_key}", config.receive_id, digest(rendered))
        outbox = Outbox(self.facade.state)
        result = self._send_rendered(outbox, key, config, rendered, revalidate, post_claim_revalidate=revalidate)
        outcome = {
            "incident_id": transition.incident.incident_id,
            "notification_key": notification_key,
            "trigger_reason": reason,
            "status": result["status"],
            "delivery_status": outbox.delivery_state(key),
            "delivery_label": DELIVERY_LABEL_NO_LLM,
            "bypass_llm": True,
        }
        if "message_id" in result:
            outcome["message_id"] = result["message_id"]
        return outcome

    def send_analysis(self, analysis_id, *, analysis_root, approve, s9_gate=None, s9_cycle_id=None):
        """Send only a persisted, still-authorized advisory with its own outbox."""
        active_gate, active_cycle_id, active_shadows = self._resolve_s9_binding(
            s9_gate, s9_cycle_id, require_cycle_id=False
        )
        root = Path(analysis_root)
        stored = read_analysis(root, analysis_id)
        if stored is None:
            raise BridgeError("ANALYSIS_NOT_FOUND")
        artifact, destination = stored
        fact_card_ids = [
            row["card_id"]
            for row in artifact["observation"]["facts"]
            if isinstance(row, dict) and isinstance(row.get("card_id"), str)
        ]
        s9_intents = {}
        if active_gate is not None:
            if not fact_card_ids:
                raise BridgeError("S9_NO_PRODUCTION_CARDS")
            for fact_cid in fact_card_ids:
                s9_intents[fact_cid] = active_gate.prepare_publication_intent(
                    active_cycle_id,
                    card_id=fact_cid,
                    known_shadow_card_ids=active_shadows,
                )
        initial = approve()
        if not isinstance(initial.feishu_config_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", initial.feishu_config_sha):
            raise BridgeError("ANALYSIS_FEISHU_CONFIG_PIN_REQUIRED")

        def load_analysis_config(pin):
            if self.credentials_directory is not None:
                raw = scoped_credential(self.credentials_directory, FEISHU_CREDENTIAL_NAME)
                return FeishuConfig.from_bytes(raw, expected_sha256=pin)
            if self.config_path is None:
                raise BridgeError("ANALYSIS_FEISHU_CONFIG_PIN_REQUIRED")
            return FeishuConfig.load(self.config_path, expected_sha256=pin)

        def revalidate():
            current = approve()
            now = time.time_ns() // 1_000_000
            if (
                current != initial or not current.active(now) or current.delivery_allowed is not True
                or destination != current.destination or artifact["release_sha"] != current.release_sha
                or (artifact["telemetry"]["provider"], artifact["telemetry"]["model"]) != (current.provider, current.model)
            ):
                raise BridgeError("ANALYSIS_DELIVERY_AUTHORIZATION")
            if freshness(artifact, now) != "FRESH":
                raise BridgeError("ANALYSIS_ARTIFACT_STALE")
            if load_analysis_config(current.feishu_config_sha) != config:
                raise BridgeError("ANALYSIS_FEISHU_CONFIG_CHANGED")
            if active_gate is not None:
                for fact_cid, fact_intent in s9_intents.items():
                    fresh = active_gate.recheck_publication_intent(
                        fact_intent,
                        expected_card_id=fact_cid,
                        known_shadow_card_ids=active_shadows,
                    )
                    active_gate.verify_delivery_target(
                        receive_id=destination,
                        feishu_config_sha256=current.feishu_config_sha,
                        intent=fresh,
                    )

        config = load_analysis_config(initial.feishu_config_sha)
        if config.base_url != DEFAULT_BASE_URL or not hmac.compare_digest(config.receive_id, destination):
            raise BridgeError("ANALYSIS_FEISHU_DESTINATION_MISMATCH")
        revalidate()
        key = DeliveryKey("analysis:" + analysis_id, destination, digest(artifact))
        outbox = Outbox(private_state(root / "analysis-outbox"))
        result = self._send_rendered(
            outbox,
            key,
            config,
            render_analysis(artifact),
            revalidate,
            post_claim_revalidate=revalidate if active_gate is not None else None,
        )
        return {**{name: value for name, value in result.items() if name != "card_id"}, "analysis_id": analysis_id}

    @staticmethod
    def _send_rendered(outbox, key, config, rendered, revalidate, *, post_claim_revalidate=None):
        prior = outbox.prior_result(key)
        if prior is not None:
            return prior

        revalidate()
        prior = outbox.mark_ready(key)
        if prior is not None:
            return prior
        host, port = endpoint(config.base_url)
        context = tls_context()
        _, credential = post_json(host, port, context, TOKEN_PATH,
                                  {"app_id": config.app_id, "app_secret": config.app_secret})
        token = credential.get("tenant_access_token")
        if type(credential.get("code")) is not int or credential["code"] != 0 or not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise BridgeError("FEISHU_TOKEN_FAILED")
        revalidate()
        prior = outbox.claim(key)
        if prior is not None:
            return prior
        if post_claim_revalidate is not None:
            try:
                post_claim_revalidate()
            except BaseException:
                with suppress(Exception):
                    outbox.finish(key, "FAILED")
                raise
        status, outcome = post_json(
            host, port, context, MESSAGES_PATH + "?" + urlencode({"receive_id_type": config.receive_id_type}),
            interactive_request(rendered, config.receive_id, key.provider_uuid()), token=token,
        )
        code, data = outcome.get("code"), outcome.get("data")
        if status == 200 and type(code) is int and code == 0 and isinstance(data, dict):
            message_id = data.get("message_id")
            if (isinstance(message_id, str) and IDENTIFIER.fullmatch(message_id)
                    and config.app_secret not in message_id and token not in message_id):
                return outbox.finish(key, "PROVIDER_ACK", message_id)
        if (status == 200 and type(code) is int and code != 0) or status in {400, 401, 403, 404}:
            return outbox.finish(key, "FAILED")
        return outbox.finish(key, "UNKNOWN_DELIVERY")
