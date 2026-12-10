"""Structured human review actions for the native Hermes Feishu gateway."""

import hashlib
import hmac
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path

from quant_core.model import digest, encode
from quant_core.monitoring_contracts import ACCOUNT_STATUSES
from quant_core.review_storage import review_db
from quant_transport.http_entity import json_body
from quant_transport.routes import DAILY_USE_SYMBOLS, is_symbol

from ._primitives import (
    BridgeError,
    card_evidence,
    positive_timestamp,
    sha256_text,
)
from .feishu_environment import (
    CARD_FORMAT,
    ENVIRONMENT_IDS,
    review_action_id,
    review_action_id_for_environment,
)
from .hermes_adapter import FeishuOrigin, authorize
from .manual_journal import PROVENANCE
from .opportunity_watchlist import INTENTION_NOTICE
from .outbox import CARD_UPDATES_NAME, CardUpdateOutbox
from .review_privacy import private_text, public_review_payload, redact_query, stable_id
from .trade_cards import (
    CONFIRMATION_CARD_BUTTONS,
    DEFAULT_TRADE_MODE,
    OPPORTUNITY_TRADE_BUTTONS,
    ORDER_CARD_BUTTONS,
    POSITION_CARD_BUTTONS,
    TRADE_CARD_TYPES,
    TradeAction,
    TradeMode,
    build_trade_confirmation,
    get_contract_field,
    normalize_trade_mode,
    trade_card_action_token,
    trade_confirmation_token_id,
)
from .trade_contracts import compute_confirmation_callback_hmac
from .v6_cards import render_opportunity
from .v6_opportunity_view import build_unified_opportunity_view
from .v6_ui import REVIEW_BUTTONS

CALLBACK_AUTHORITY_VERIFICATION_STATUS = "NOT_VERIFIED"
CALLBACK_AUTHORITY_DEFAULT_ENABLED = False


@dataclass(frozen=True, slots=True)
class FeishuCallbackContractV1:
    """Integration contract for Feishu card callbacks (default-off, NOT_VERIFIED live authority)."""

    schema: str = "QUANT_FEISHU_CALLBACK_CONTRACT_V1"
    verification_status: str = CALLBACK_AUTHORITY_VERIFICATION_STATUS
    default_enabled: bool = CALLBACK_AUTHORITY_DEFAULT_ENABLED
    supported_actions: tuple[str, ...] = ("details", "track", "skip", "intended_action")
    trade_execution_enabled: bool = False
    requires_owner_live_verification: bool = True

_INGRESS_APP_ID = 0x5146494E
_INGRESS_SCHEMA = (
    """CREATE TABLE watch_actions (
        request_id TEXT PRIMARY KEY, actor TEXT NOT NULL, fingerprint TEXT NOT NULL,
        episode_id TEXT NOT NULL, origin_ms INTEGER NOT NULL
    ) WITHOUT ROWID""",
    "CREATE INDEX watch_actions_episode ON watch_actions(episode_id, origin_ms)",
)
_TRADE_CALLBACK_APP_ID = 0x51465443
_TRADE_CALLBACK_SCHEMA = (
    """CREATE TABLE trade_confirmations (
        callback_token_id TEXT PRIMARY KEY,
        owner_principal TEXT NOT NULL,
        intent_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        plan_sha256 TEXT NOT NULL,
        confirmed_at_ms INTEGER NOT NULL,
        confirmation_id TEXT NOT NULL,
        result_json TEXT NOT NULL
    ) WITHOUT ROWID""",
    "CREATE INDEX trade_confirmations_intent ON trade_confirmations(intent_id, revision)",
)
_OPPORTUNITY_WATCH_MAP = {"WATCH": "track", "SKIP": "skip"}


_WATCH_ACTIONS = {"track": "WATCH", "skip": "SKIP", "intended_action": "INTENDED_ACTION"}
_JOURNAL_FIELDS = {
    "TRADE_OPEN": {"entry_price", "quantity_base", "planned_stop_price", "planned_tp_price"},
    "TRADE_ADD": {"entry_price", "quantity_base"},
    "TRADE_AMEND": {"entry_price", "planned_stop_price", "planned_tp_price"},
    "TRADE_PARTIAL_CLOSE": {"exit_price", "quantity_base", "realized_pnl_usdt", "fees_usdt", "funding_usdt"},
    "TRADE_CLOSE": {"exit_price", "quantity_base", "realized_pnl_usdt", "fees_usdt", "funding_usdt"},
    "TRADE_NOTE": set(),
}
_ACTION_FIELDS = {
    "details": {"episode_id", "symbol"},
    **{action: {"episode_id", "note"} for action in _WATCH_ACTIONS},
    "manual_journal": {"episode_id", "symbol", "journal_entry_id", "event_kind", "direction", "note", "values"},
    "query": {"symbol"},
}
_CHOICES = (
    ("watchlist", r"\b(?:watchlist|tracked|tracking|skipped|intentions?)\b|观察名单|自选|跟踪"),
    ("journal", r"\b(?:journal|diary|logbook)\b|日记|日志"),
    ("memory", r"\b(?:memory|notebook|lessons?|errors?)\b|记忆|错题|教训"),
    ("account", r"\b(?:account|positions?|balance|equity|portfolio|pnl)\b|账户|持仓|余额"),
    ("market", r"\b(?:market|price|trend|setup|signal|levels?)\b|行情|市场|价格|趋势"),
)
_ASSET_ALIASES = {alias: symbol for symbol in DAILY_USE_SYMBOLS
                  for alias in (symbol, symbol.removesuffix("USDT"))}
GATEWAY_WINDOW_MS = 300_000
GATEWAY_BODY_LIMIT = 16_384
_GATEWAY_APP_ID = 0x51464757
_GATEWAY_SCHEMA = (
    "CREATE TABLE nonces (nonce TEXT PRIMARY KEY, expires_ms INTEGER NOT NULL) WITHOUT ROWID",
    "CREATE INDEX nonce_expiry ON nonces(expires_ms)",
)
_GATEWAY_NONCE = re.compile(r"[A-Za-z0-9_-]{16,128}")
_GATEWAY_SIGNATURE = re.compile(r"[0-9a-f]{64}")


def _distinct_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise BridgeError("REVIEW_EXPLICIT_ACTION_REQUIRED")
    return result


def _explicit_action(text, requested):
    if type(text) is not str or len(text) > 8192 or not text.strip().startswith("QUANT "):
        raise BridgeError("REVIEW_EXPLICIT_ACTION_REQUIRED")
    try:
        command = json.loads(text.strip().removeprefix("QUANT "), object_pairs_hook=_distinct_object)
    except (ValueError, RecursionError):
        raise BridgeError("REVIEW_EXPLICIT_ACTION_REQUIRED") from None
    if type(command) is not dict or command != requested:
        raise BridgeError("REVIEW_EXPLICIT_ACTION_REQUIRED")


def _watch_row(entry):
    result = asdict(entry)
    result.pop("note")
    return result | {"notice": INTENTION_NOTICE if entry.state == "INTENDED_ACTION" else None}


def _advisory_details(advisory, public):
    if advisory is None:
        return None
    if public:
        return advisory.to_json_object()
    return {
        "source_schema": advisory.schema, "advisory_id": advisory.advisory_id,
        "delivery_label": advisory.delivery_label, "routing_tier": advisory.routing_tier,
        "verification_status": advisory.verification_status, "generated_utc": advisory.generated_utc,
        "disclosure": "RESTRICTED_PRIVATE_CONTEXT",
    }


class FeishuInteraction:
    def __init__(
        self,
        *,
        policy,
        facade,
        watchlist,
        journal,
        memory,
        market_context,
        private_projection=None,
        trade_coordinator=None,
        trade_mode: str = DEFAULT_TRADE_MODE,
    ):
        self.policy = policy
        self.facade = facade
        self.watchlist = watchlist
        self.journal = journal
        self.memory = memory
        self.market_context = market_context
        self.private_projection = private_projection
        self.trade_coordinator = trade_coordinator
        self.trade_mode = normalize_trade_mode(trade_mode)

    def _card(self, episode_id, symbol, *, before_ms=None):
        if (episode_id is None) == (symbol is None):
            raise BridgeError("REVIEW_SELECTOR_INVALID")
        if episode_id is not None:
            rows = self.facade.episode_history(stable_id(episode_id, hashed=True), limit=1, before_ms=before_ms)
        else:
            if not is_symbol(symbol):
                raise BridgeError("REVIEW_SELECTOR_INVALID")
            rows = self.facade.latest_cards(symbol)
        if not rows:
            raise BridgeError("NOT_FOUND")
        return rows[-1]

    def build_review_context(self, question, *, symbol=None):
        """Route captured natural language to existing local read-only context."""
        question = redact_query(question)
        symbols = {_ASSET_ALIASES[value] for value in re.findall(r"[A-Za-z0-9]+", question.upper())
                   if value in _ASSET_ALIASES}
        if symbol is None and len(symbols) == 1:
            symbol = symbols.pop()
        if symbol is not None and not is_symbol(symbol):
            raise BridgeError("REVIEW_SELECTOR_INVALID")
        lanes = [name for name, pattern in _CHOICES if re.search(pattern, question, re.IGNORECASE)]
        if not lanes:
            lanes = ["market"]
        contexts, refs = {}, {}
        if "watchlist" in lanes:
            entries = self.watchlist.entries(symbol=symbol)
            contexts["watchlist"] = [_watch_row(entry) for entry in entries]
            refs["watchlist"] = [entry.episode_id for entry in entries]
        if "journal" in lanes:
            events = [row for row in self.journal.list_events(missing_ok=True)
                      if symbol is None or row["symbol"] == symbol][-10:]
            contexts["journal"] = [
                {"journal_entry_id": row["trade_id"], "symbol": row["symbol"], "event_kind": row["event_kind"],
                 "provenance": row["provenance"], "linked_episode_id": row["linked_episode_id"]}
                for row in reversed(events)
            ]
            refs["journal"] = sorted({redact_query(row["trade_id"]) for row in events})
        if "memory" in lanes:
            requested_tag = re.search(r"\btag\s*[:=]\s*([A-Za-z][A-Za-z0-9_-]{0,23})\b", question, re.I)
            keywords = re.search(r'"([^"]{1,200})"', question)
            entries = self.memory.retrieve(
                symbol=symbol, tag=requested_tag[1] if requested_tag else None,
                keywords=keywords[1] if keywords and "[REDACTED]" not in keywords[1] else "",
            )
            contexts["memory"] = [
                {key: value for key, value in asdict(entry).items() if key not in {"linked_episode_id",
                                                                                  "linked_journal_id"}}
                for entry in entries
            ]
            refs["memory"] = [entry.memory_id for entry in entries]
        if "account" in lanes:
            cards = self.facade.latest_cards(symbol)
            contexts["account"] = []
            refs["account"] = [stable_id(card["card_id"], hashed=True) for card in cards]
            for card in cards:
                status = card.get("account_context_status")
                contexts["account"].append({
                    "symbol": card["symbol"], "source_card_id": card["card_id"],
                    "account_context_status": status if status in ACCOUNT_STATUSES else "UNAVAILABLE",
                })
            if not cards:
                contexts["account"] = [{"account_context_status": "UNAVAILABLE"}]
        if "market" in lanes:
            try:
                contexts["market"] = self.market_context(symbol=symbol)
            except BridgeError as exc:
                if exc.code != "NOT_FOUND":
                    raise
                contexts["market"] = {"status": "MARKET_CONTEXT_UNAVAILABLE"}
            refs["market"] = [stable_id(card["card_id"], hashed=True) for card in self.facade.latest_cards(symbol)]
        return contexts, refs

    def handle_callback(self, origin, payload, *, signing_key):
        """Consume a card action from the gateway's verified callback origin."""
        authorize(origin, self.policy)
        if (type(payload) is not dict or payload.keys() != {"action", "episode_id", "card_id", "action_id"}
                or type(payload["action"]) is not str or payload["action"] not in REVIEW_BUTTONS):
            raise BridgeError("REVIEW_CALLBACK_INVALID")
        action_id = stable_id(payload["action_id"], hashed=True)
        card_id = stable_id(payload["card_id"], hashed=True)
        episode_id = stable_id(payload["episode_id"], hashed=True)
        expected = review_action_id({"action": payload["action"], "card_id": card_id, "episode_id": episode_id},
                                    chat_id=origin.chat_id, sender_open_id=origin.sender_open_id,
                                    signing_key=signing_key)
        if not hmac.compare_digest(action_id, expected):
            raise BridgeError("REVIEW_CALLBACK_AUDIENCE_INVALID")
        card = self.facade.card_detail(card_id)
        episode = card.get("episode") or {}
        if card.get("historical_demo") is True or episode.get("historical_demo") is True:
            raise BridgeError("REVIEW_CALLBACK_HISTORICAL_FORBIDDEN")
        expiry, evaluated = episode.get("expires_at_ms"), card.get("evaluated_ms")
        if (card.get("card_id") != card_id or card.get("episode_id") != episode_id
                or episode.get("episode_id") != episode_id or card.get("market_status") not in ("WATCH", "EXECUTABLE")
                or type(expiry) is not int or type(evaluated) is not int
                or not evaluated <= origin.time_ms < expiry):
            raise BridgeError("REVIEW_CALLBACK_CARD_INVALID")
        return self._handle(origin, {"action": payload["action"], "episode_id": episode_id},
                            request_id=action_id, bound_card=card)

    def handle_unified_callback(
        self,
        origin,
        payload,
        *,
        signing_key,
        allow_synthetic: bool = False,
        reject_duplicate_delivery: bool = False,
    ) -> dict:
        """Consume a unified V4 card callback reusing all authenticity/audience/expiry/replay guards.

        Supports only watchlist/ignore/review actions; zero trade actions.
        Rejects historical/demo cards, synthetic cards (by default), stale revisions,
        terminal episodes, and duplicate deliveries. Ignore/skip suppresses only
        opportunity notifications and NEVER suppresses Position Guardian critical alerts.
        """
        authorize(origin, self.policy)
        allowed_optional = {"revision", "card_format"}
        required_keys = {"action", "episode_id", "card_id", "action_id"}
        if (
            type(payload) is not dict
            or not required_keys <= payload.keys() <= (required_keys | allowed_optional)
            or type(payload["action"]) is not str
            or payload["action"] not in REVIEW_BUTTONS
        ):
            raise BridgeError("REVIEW_CALLBACK_INVALID")
        action_id = stable_id(payload["action_id"], hashed=True)
        card_id = stable_id(payload["card_id"], hashed=True)
        episode_id = stable_id(payload["episode_id"], hashed=True)
        signed_payload = {"action": payload["action"], "card_id": card_id, "episode_id": episode_id}
        revision = payload.get("revision")
        if "revision" in payload:
            if type(revision) is not int or revision < 1:
                raise BridgeError("REVIEW_CALLBACK_INVALID")
            signed_payload["revision"] = revision
        if "card_format" in payload:
            if payload["card_format"] != "UNIFIED_PREMIUM_V4":
                raise BridgeError("REVIEW_CALLBACK_INVALID")
            signed_payload["card_format"] = "UNIFIED_PREMIUM_V4"
        expected = review_action_id(
            signed_payload,
            chat_id=origin.chat_id,
            sender_open_id=origin.sender_open_id,
            signing_key=signing_key,
        )
        if not hmac.compare_digest(action_id, expected):
            raise BridgeError("REVIEW_CALLBACK_AUDIENCE_INVALID")
        card = self.facade.card_detail(card_id)
        episode = card.get("episode") or {}
        if card.get("historical_demo") is True or episode.get("historical_demo") is True:
            raise BridgeError("REVIEW_CALLBACK_HISTORICAL_FORBIDDEN")
        if not allow_synthetic and card_evidence(card) != "GENUINE":
            raise BridgeError("REVIEW_CALLBACK_SYNTHETIC_FORBIDDEN")

        # Verify against durable CardUpdateOutbox revision/terminal status when recorded.
        updates_path = self.facade.state / CARD_UPDATES_NAME
        if updates_path.exists():
            latest = CardUpdateOutbox(self.facade.state).episode_latest_status(
                receive_id=origin.chat_id, episode_id=episode_id,
            )
            if latest is not None:
                if latest["is_terminal"]:
                    raise BridgeError("REVIEW_CALLBACK_TERMINAL_FORBIDDEN")
                if revision is not None and revision < latest["current_revision"]:
                    raise BridgeError("REVIEW_CALLBACK_STALE_REVISION")

        expiry, evaluated = episode.get("expires_at_ms"), card.get("evaluated_ms")
        if (
            card.get("card_id") != card_id
            or card.get("episode_id") != episode_id
            or episode.get("episode_id") != episode_id
            or card.get("market_status") not in ("WATCH", "EXECUTABLE")
            or type(expiry) is not int
            or type(evaluated) is not int
            or not evaluated <= origin.time_ms < expiry
        ):
            raise BridgeError("REVIEW_CALLBACK_CARD_INVALID")

        was_duplicate = False
        if payload["action"] in _WATCH_ACTIONS:
            path = self.watchlist.path.with_name("feishu_ingress.sqlite")
            if path.exists():
                with review_db(path, _INGRESS_APP_ID, schema=_INGRESS_SCHEMA) as db:
                    prior = db.execute(
                        "SELECT actor FROM watch_actions WHERE request_id=?", (action_id,),
                    ).fetchone()
                    was_duplicate = prior is not None
        if was_duplicate and reject_duplicate_delivery:
            raise BridgeError("REVIEW_CALLBACK_DUPLICATE")

        result = self._handle(
            origin,
            {"action": payload["action"], "episode_id": episode_id},
            request_id=action_id,
            bound_card=card,
        )
        return result | {
            "duplicate_callback": was_duplicate,
            "callback_authority_status": CALLBACK_AUTHORITY_VERIFICATION_STATUS,
            "trade_execution_enabled": False,
            "suppresses_guardian_critical_alerts": False,
            **({"revision": revision} if revision is not None else {}),
        }

    def handle_trade_card_action(
        self,
        origin,
        payload,
        *,
        signing_key,
        allow_synthetic: bool = False,
    ) -> dict:
        """Consume a non-executing V4 Opportunity/Position/Order card action.

        NEVER submits or executes an order directly. Action buttons either update
        watchlist state (WATCH/SKIP), trigger a read-only refresh, or request a
        draft/preview that requires a separate Owner confirmation callback.
        """
        authorize(origin, self.policy)
        if type(payload) is not dict or "card_type" not in payload or "action" not in payload or "action_id" not in payload:
            raise BridgeError("TRADE_CALLBACK_INVALID")
        card_type = payload.get("card_type")
        action = payload.get("action")
        allowed_by_type = {
            "OPPORTUNITY_CARD": OPPORTUNITY_TRADE_BUTTONS,
            "POSITION_CARD": POSITION_CARD_BUTTONS,
            "ORDER_CARD": ORDER_CARD_BUTTONS,
        }
        if card_type not in allowed_by_type or type(action) is not str or action not in allowed_by_type[card_type]:
            raise BridgeError("TRADE_CALLBACK_INVALID")
        if payload.get("card_format") != "UNIFIED_PREMIUM_V4":
            raise BridgeError("TRADE_CALLBACK_INVALID")
        mode = normalize_trade_mode(payload.get("trade_mode"))
        action_id = stable_id(payload.get("action_id"), hashed=True)
        signed_body = {k: v for k, v in payload.items() if k != "action_id"}
        expected = trade_card_action_token(
            signed_body,
            chat_id=origin.chat_id,
            sender_open_id=origin.sender_open_id,
            signing_key=signing_key,
        )
        if not hmac.compare_digest(action_id, expected):
            raise BridgeError("TRADE_CALLBACK_SIGNATURE_INVALID")

        owner_principal = "human:" + digest(["feishu-human", origin.sender_open_id])
        if card_type == "OPPORTUNITY_CARD":
            card_id = stable_id(payload.get("card_id"), hashed=True)
            episode_id = stable_id(payload.get("episode_id"), hashed=True)
            revision = payload.get("revision")
            if type(revision) is not int or revision < 1:
                raise BridgeError("TRADE_CALLBACK_INVALID")
            card = self.facade.card_detail(card_id)
            episode = card.get("episode") or {}
            if card.get("historical_demo") is True or episode.get("historical_demo") is True:
                raise BridgeError("REVIEW_CALLBACK_HISTORICAL_FORBIDDEN")
            if not allow_synthetic and card_evidence(card) != "GENUINE":
                raise BridgeError("REVIEW_CALLBACK_SYNTHETIC_FORBIDDEN")
            updates_path = self.facade.state / CARD_UPDATES_NAME
            if updates_path.exists():
                latest = CardUpdateOutbox(self.facade.state).episode_latest_status(
                    receive_id=origin.chat_id, episode_id=episode_id,
                )
                if latest is not None:
                    if latest["is_terminal"]:
                        raise BridgeError("REVIEW_CALLBACK_TERMINAL_FORBIDDEN")
                    if revision < latest["current_revision"]:
                        raise BridgeError("REVIEW_CALLBACK_STALE_REVISION")
            expiry, evaluated = episode.get("expires_at_ms"), card.get("evaluated_ms")
            if (
                card.get("card_id") != card_id
                or card.get("episode_id") != episode_id
                or episode.get("episode_id") != episode_id
                or card.get("market_status") not in ("WATCH", "EXECUTABLE")
                or type(expiry) is not int
                or type(evaluated) is not int
                or not evaluated <= origin.time_ms < expiry
            ):
                raise BridgeError("REVIEW_CALLBACK_CARD_INVALID")

            if action in _OPPORTUNITY_WATCH_MAP:
                result = self._handle(
                    origin,
                    {"action": _OPPORTUNITY_WATCH_MAP[action], "episode_id": episode_id},
                    request_id=action_id,
                    bound_card=card,
                )
                return result | {
                    "card_type": card_type,
                    "trade_action": action,
                    "trade_mode": mode,
                    "execution_triggered": False,
                    "trade_execution_enabled": False,
                    "suppresses_guardian_critical_alerts": False,
                    "revision": revision,
                }

            return {
                "schema": "QUANT_FEISHU_TRADE_ACTION_V1",
                "card_type": card_type,
                "action": action,
                "owner_principal": owner_principal,
                "action_id": action_id,
                "symbol": card["symbol"],
                "card_id": card_id,
                "episode_id": episode_id,
                "revision": revision,
                "trade_mode": mode,
                "execution_triggered": False,
                "requires_owner_confirmation": True,
                "next_step": "RENDER_TRADE_CONFIRMATION_PREVIEW",
            }

        symbol = payload.get("symbol")
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{2,15}USDT", symbol):
            raise BridgeError("TRADE_CALLBACK_INVALID")
        is_refresh = action in {"REFRESH_POSITION", "REFRESH_ORDER"}
        return {
            "schema": "QUANT_FEISHU_TRADE_ACTION_V1",
            "card_type": card_type,
            "action": action,
            "owner_principal": owner_principal,
            "action_id": action_id,
            "symbol": symbol,
            "trade_mode": mode,
            "execution_triggered": False,
            "requires_owner_confirmation": not is_refresh,
            "next_step": "READ_ONLY_REFRESH" if is_refresh else "RENDER_TRADE_CONFIRMATION_PREVIEW",
            **({"position_id": payload["position_id"]} if "position_id" in payload else {}),
            **({"client_order_id": payload["client_order_id"]} if "client_order_id" in payload else {}),
            **({"exchange_order_id": payload["exchange_order_id"]} if "exchange_order_id" in payload else {}),
        }

    def handle_trade_confirmation_callback(
        self,
        origin,
        payload,
        *,
        signing_key,
        expected_intent=None,
        expected_plan=None,
        trade_coordinator=None,
        trade_mode: str | None = None,
        expires_at_ms: int | None = None,
    ) -> dict:
        """Verify an HMAC-signed Owner confirmation callback and invoke TradeCoordinator.

        Produces a TradeConfirmationV1-compatible payload bound strictly to
        (intent_id, revision, plan_sha256, owner_principal, callback_token_id).
        Fails closed when TRADE_MODE=DISABLED or LIVE_OWNER_CONFIRMED offline.
        Duplicate callback tokens are idempotent and never invoke the coordinator twice.
        """
        authorize(origin, self.policy)
        required_keys = {
            "card_type",
            "card_format",
            "action",
            "intent_id",
            "revision",
            "plan_sha256",
            "symbol",
            "trade_action",
            "account_scope",
            "trade_mode",
            "callback_token_id",
        }
        optional_keys = {"episode_id", "expires_at_ms"}
        if (
            type(payload) is not dict
            or not required_keys <= payload.keys() <= (required_keys | optional_keys)
            or payload.get("card_type") != "TRADE_CONFIRMATION_CARD"
            or payload.get("card_format") != "UNIFIED_PREMIUM_V4"
            or payload.get("action") not in CONFIRMATION_CARD_BUTTONS
        ):
            raise BridgeError("TRADE_CALLBACK_INVALID")

        intent_id = stable_id(payload["intent_id"])
        revision = payload["revision"]
        if type(revision) is not int or revision < 1:
            raise BridgeError("TRADE_CALLBACK_INVALID")
        plan_sha256 = payload["plan_sha256"]
        if not sha256_text(plan_sha256):
            raise BridgeError("TRADE_CALLBACK_INVALID")
        symbol = payload["symbol"]
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{2,15}USDT", symbol):
            raise BridgeError("TRADE_CALLBACK_INVALID")
        trade_action = payload["trade_action"]
        if trade_action not in {a.value for a in TradeAction}:
            raise BridgeError("TRADE_CALLBACK_INVALID")
        account_scope = payload["account_scope"]
        if not isinstance(account_scope, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", account_scope):
            raise BridgeError("TRADE_CALLBACK_INVALID")
        payload_mode = normalize_trade_mode(payload["trade_mode"])
        callback_token_id = stable_id(payload["callback_token_id"], hashed=True)
        if "episode_id" in payload:
            stable_id(payload["episode_id"])
        if "expires_at_ms" in payload and not positive_timestamp(payload["expires_at_ms"]):
            raise BridgeError("TRADE_CALLBACK_INVALID")

        signed_body = {k: v for k, v in payload.items() if k != "callback_token_id"}
        expected_token = trade_confirmation_token_id(
            signed_body,
            chat_id=origin.chat_id,
            sender_open_id=origin.sender_open_id,
            signing_key=signing_key,
        )
        if not hmac.compare_digest(callback_token_id, expected_token):
            raise BridgeError("TRADE_CALLBACK_SIGNATURE_INVALID")

        effective_expiry = expires_at_ms if expires_at_ms is not None else payload.get("expires_at_ms")
        if effective_expiry is not None:
            if not positive_timestamp(effective_expiry) or origin.time_ms >= effective_expiry:
                raise BridgeError("TRADE_CONFIRMATION_EXPIRED")

        if expected_intent is not None:
            if (
                str(get_contract_field(expected_intent, "intent_id")) != intent_id
                or int(get_contract_field(expected_intent, "revision")) != revision
                or str(get_contract_field(expected_intent, "symbol")) != symbol
                or str(get_contract_field(expected_intent, "action")) != trade_action
                or str(get_contract_field(expected_intent, "account_scope")) != account_scope
            ):
                raise BridgeError("TRADE_CONFIRMATION_BINDING_MISMATCH")
        if expected_plan is not None:
            if (
                str(get_contract_field(expected_plan, "plan_sha256")) != plan_sha256
                or not bool(get_contract_field(expected_plan, "valid", False))
            ):
                raise BridgeError("TRADE_CONFIRMATION_BINDING_MISMATCH")

        owner_principal = "human:" + digest(["feishu-human", origin.sender_open_id])
        action = payload["action"]
        if action != "CONFIRM_TRADE_PLAN":
            return {
                "schema": "QUANT_FEISHU_TRADE_CALLBACK_V1",
                "action": action,
                "intent_id": intent_id,
                "revision": revision,
                "plan_sha256": plan_sha256,
                "owner_principal": owner_principal,
                "callback_token_id": callback_token_id,
                "trade_mode": payload_mode,
                "execution_triggered": False,
                "status": "DRAFT_CANCELED" if action == "CANCEL_DRAFT" else "EDIT_REQUESTED",
            }

        effective_mode = normalize_trade_mode(trade_mode if trade_mode is not None else self.trade_mode)
        if effective_mode != payload_mode:
            raise BridgeError("TRADE_MODE_MISMATCH")
        if effective_mode == TradeMode.DISABLED.value:
            raise BridgeError("TRADE_MODE_DISABLED")
        if effective_mode == TradeMode.LIVE_OWNER_CONFIRMED.value:
            raise BridgeError("LIVE_TRADING_DISABLED")

        cb_db_path = self.watchlist.path.with_name("feishu_trade_callbacks.sqlite")
        with review_db(cb_db_path, _TRADE_CALLBACK_APP_ID, schema=_TRADE_CALLBACK_SCHEMA) as db:
            prior = db.execute(
                "SELECT owner_principal, intent_id, revision, plan_sha256, confirmed_at_ms, confirmation_id, result_json "
                "FROM trade_confirmations WHERE callback_token_id=?",
                (callback_token_id,),
            ).fetchone()
            if prior is not None:
                if (
                    prior["owner_principal"],
                    prior["intent_id"],
                    prior["revision"],
                    prior["plan_sha256"],
                ) != (owner_principal, intent_id, revision, plan_sha256):
                    raise BridgeError("TRADE_CALLBACK_IDENTITY_CONFLICT")
                stored = json.loads(prior["result_json"])
                return stored | {"duplicate_callback": True}

        confirmation_id = digest([
            "QUANT_TRADE_CONFIRMATION_V1",
            intent_id,
            revision,
            plan_sha256,
            owner_principal,
            callback_token_id,
        ])
        binding = {
            "confirmation_id": confirmation_id,
            "intent_id": intent_id,
            "revision": revision,
            "plan_sha256": plan_sha256,
            "owner_principal": owner_principal,
            "callback_token_id": callback_token_id,
        }
        confirmation = build_trade_confirmation(
            **binding,
            confirmed_at_ms=origin.time_ms,
            callback_hmac=compute_confirmation_callback_hmac(signing_key, **binding),
        )

        coordinator = trade_coordinator if trade_coordinator is not None else self.trade_coordinator
        if coordinator is None:
            raise BridgeError("TRADE_COORDINATOR_UNAVAILABLE")
        if hasattr(coordinator, "confirm") and callable(coordinator.confirm):
            execution_result = coordinator.confirm(confirmation)
        elif hasattr(coordinator, "confirm_and_execute") and callable(coordinator.confirm_and_execute):
            execution_result = coordinator.confirm_and_execute(confirmation)
        elif callable(coordinator):
            execution_result = coordinator(confirmation)
        else:
            raise BridgeError("TRADE_COORDINATOR_INVALID")

        serialized_confirmation = (
            asdict(confirmation) if is_dataclass(confirmation) and not isinstance(confirmation, type) else dict(confirmation)
        )
        serialized_execution = (
            asdict(execution_result)
            if is_dataclass(execution_result) and not isinstance(execution_result, type)
            else execution_result
        )
        response = {
            "schema": "QUANT_FEISHU_TRADE_CALLBACK_V1",
            "action": action,
            "intent_id": intent_id,
            "revision": revision,
            "plan_sha256": plan_sha256,
            "owner_principal": owner_principal,
            "callback_token_id": callback_token_id,
            "trade_mode": effective_mode,
            "confirmation": serialized_confirmation,
            "execution_result": serialized_execution,
            "execution_triggered": True,
            "duplicate_callback": False,
        }
        with review_db(cb_db_path, _TRADE_CALLBACK_APP_ID, schema=_TRADE_CALLBACK_SCHEMA) as db:
            db.execute(
                "INSERT OR IGNORE INTO trade_confirmations VALUES (?,?,?,?,?,?,?,?)",
                (
                    callback_token_id,
                    owner_principal,
                    intent_id,
                    revision,
                    plan_sha256,
                    origin.time_ms,
                    confirmation_id,
                    json.dumps(response, ensure_ascii=False, sort_keys=True, default=str),
                ),
            )
        return response

    def handle(self, origin, request, *, human_text=None):
        """Consume a text command using the gateway's authenticated human origin."""
        authorize(origin, self.policy)
        request_id = digest(["feishu-request", origin.chat_id, origin.message_id])
        return self._handle(origin, request, request_id=request_id, human_text=human_text)

    def handle_text(self, origin, text):
        """Route the actual message text, with identity supplied by verified ingress."""
        authorize(origin, self.policy)
        if type(text) is not str or len(text) > 8192 or not text.strip().startswith("QUANT "):
            raise BridgeError("REVIEW_EXPLICIT_ACTION_REQUIRED")
        content = text.strip().removeprefix("QUANT ").strip()
        if not content.startswith("{"):
            return self.handle(origin, {"action": "query"}, human_text=content)
        try:
            request = json_body(content.encode("utf-8"))
        except ValueError:
            raise BridgeError("REVIEW_EXPLICIT_ACTION_REQUIRED") from None
        if type(request) is dict and request.get("action") == "private_query":
            if self.private_projection is None or request.keys() != {"action", "episode_id", "symbol"}:
                raise BridgeError("PRIVATE_READ_ARGUMENT")
            result = self.private_projection.read(
                authenticated_recipient=origin.sender_open_id,
                episode_id=stable_id(request["episode_id"], hashed=True), symbol=request["symbol"],
            )
            return {"visibility": "PRIVATE_RECIPIENT_ONLY", "recipient_open_id": origin.sender_open_id, "data": result}
        return self.handle(origin, request, human_text=text)

    def _handle(self, origin, request, *, request_id, human_text=None, bound_card=None):
        if type(request) is not dict:
            raise BridgeError("REVIEW_REQUEST_INVALID")
        action = request.get("action")
        if type(action) is not str or action not in _ACTION_FIELDS or request.keys() - ({"action"} | _ACTION_FIELDS[action]):
            raise BridgeError("REVIEW_REQUEST_INVALID")
        actor = "human:" + digest(["feishu-human", origin.sender_open_id])
        episode_id, symbol = request.get("episode_id"), request.get("symbol")
        if action == "query":
            data, refs = self.build_review_context(human_text, symbol=symbol)
        elif action == "manual_journal":
            _explicit_action(human_text, request)
            data, refs = self._journal_entry(request, actor, request_id, origin.time_ms)
        else:
            if action in _WATCH_ACTIONS and bound_card is None:
                _explicit_action(human_text, request)
            card = bound_card if bound_card is not None else self._card(episode_id, symbol)
            assessment, advisory, advisory_public = self.watchlist.details(card)
            refs = {"source_card_id": card["card_id"], "episode_id": card["episode_id"],
                    "assessment_id": assessment.assessment_id if assessment is not None else None,
                    "advisory_id": advisory.advisory_id if advisory is not None else None}
            if action == "details":
                data = {
                    "card_a": render_opportunity(build_unified_opportunity_view(card), card),
                    "opportunity_assessment": assessment.to_json_object() if assessment else None,
                    "event_advisory": _advisory_details(advisory, advisory_public),
                }
                if assessment is not None:
                    refs["sample_id"] = assessment.sample_id
                if advisory is not None:
                    refs["event_id"] = advisory.event_id
                    refs["source_publication_sha256"] = advisory.source_publication_sha256
            else:
                entry = self._watch_entry(request, card, actor, request_id, origin.time_ms, refs["assessment_id"])
                data = _watch_row(entry)
                refs |= {"source_card_id": entry.source_card_id, "assessment_id": entry.assessment_id}
                if entry.source_card_id != card["card_id"]:
                    refs["advisory_id"] = None

        source_ids = {value for values in refs.values() for value in (values if isinstance(values, list) else [values])
                      if type(value) is str}
        if action in _WATCH_ACTIONS:
            source_ids.update((data["actor_principal"], data["idempotency_key"]))
        if action == "query":
            for row in data.get("watchlist", []):
                source_ids.update(row[key] for key in ("actor_principal", "idempotency_key", "source_card_id", "assessment_id"))
        return {"schema": "QUANT_FEISHU_REVIEW_V1", "action": action, "actor_principal": actor,
                "request_id": request_id, "source_refs": public_review_payload(refs, source_ids=source_ids),
                "data": public_review_payload(data, source_ids=source_ids)}

    def _watch_entry(self, request, card, actor, request_id, time_ms, assessment_id):
        episode_id = card["episode_id"]
        state = _WATCH_ACTIONS[request["action"]]
        note = private_text(request.get("note", ""))
        fingerprint = digest([episode_id, state, note])
        path = self.watchlist.path.with_name("feishu_ingress.sqlite")
        # Serialize ingress ordering even when Watchlist collapses a same-state action.
        # The watchlist's own request receipt makes a retry safe if this commit fails after its write.
        with review_db(path, _INGRESS_APP_ID, schema=_INGRESS_SCHEMA) as db:
            prior = db.execute("SELECT actor, fingerprint FROM watch_actions WHERE request_id=?", (request_id,)).fetchone()
            if prior is not None and (prior["actor"], prior["fingerprint"]) != (actor, fingerprint):
                raise BridgeError("REVIEW_ACTION_IDENTITY_MISMATCH")
            if prior is None:
                latest = db.execute("SELECT MAX(origin_ms) FROM watch_actions WHERE episode_id=?", (episode_id,)).fetchone()[0]
                if latest is not None and time_ms <= latest:
                    raise BridgeError("WATCHLIST_TRANSITION_STALE")
            entry = self.watchlist.transition(
                episode_id=episode_id, symbol=card["symbol"], source_card_id=card["card_id"],
                assessment_id=assessment_id, state=state, actor_principal=actor, idempotency_key=request_id,
                note=note, now_ms=time_ms,
            )
            if prior is None:
                db.execute("INSERT INTO watch_actions VALUES (?,?,?,?,?)",
                           (request_id, actor, fingerprint, episode_id, time_ms))
            return entry

    def _journal_entry(self, request, actor, request_id, time_ms):
        event_kind = request.get("event_kind")
        if type(event_kind) is not str or event_kind not in _JOURNAL_FIELDS:
            raise BridgeError("REVIEW_JOURNAL_ACTION_INVALID")
        values = request.get("values", {})
        if type(values) is not dict or values.keys() - _JOURNAL_FIELDS[event_kind]:
            raise BridgeError("REVIEW_JOURNAL_ACTION_INVALID")
        if event_kind == "TRADE_AMEND" and not any(value is not None for value in values.values()):
            raise BridgeError("REVIEW_JOURNAL_ACTION_INVALID")
        if event_kind in ("TRADE_ADD", "TRADE_PARTIAL_CLOSE") and values.get("quantity_base") is None:
            raise BridgeError("REVIEW_JOURNAL_ACTION_INVALID")
        journal_id = stable_id(private_text(request.get("journal_entry_id"), limit=30))
        episode_id, symbol = request.get("episode_id"), request.get("symbol")
        card = self._card(episode_id, None, before_ms=time_ms + 1) if episode_id is not None else None
        if card is not None:
            if symbol is not None and symbol != card["symbol"]:
                raise BridgeError("REVIEW_SELECTOR_INVALID")
            symbol = card["symbol"]
        note = private_text(request.get("note", ""))
        if event_kind == "TRADE_NOTE" and not note.strip():
            raise BridgeError("REVIEW_JOURNAL_ACTION_INVALID")
        entry = self.journal.record_event(
            trade_id=journal_id, event_kind=event_kind, operator_id=actor, operator_event_id=request_id,
            symbol=symbol, direction=request.get("direction"), reported_venue_ms=time_ms, recorded_wall_ms=time_ms,
            linkage_type="CONTEXT_ONLY" if card is not None else "NO_CARD_DISCRETIONARY",
            linked_card_id=card["card_id"] if card is not None else None, note=note,
            human_lifecycle=True, **values,
        )
        return (
            {"journal_entry_id": entry["trade_id"], "event_kind": entry["event_kind"], "provenance": PROVENANCE,
             "exchange_fill_status": "UNVERIFIED"},
            {"journal_entry_id": entry["trade_id"], "source_card_id": entry["linked_card_id"],
             "episode_id": entry["linked_episode_id"]},
        )


class FeishuGatewayIngress:
    """Verify the trusted relay's signature over the exact Feishu v2 event bytes."""

    def __init__(
        self,
        interaction,
        *,
        nonce_store,
        gateway_key,
        action_key,
        clock_ms,
        allow_unified_callbacks: bool = CALLBACK_AUTHORITY_DEFAULT_ENABLED,
        allow_trade_callbacks: bool = False,
        client05=None,
    ):
        if (any(type(key) is not bytes or len(key) < 32 for key in (gateway_key, action_key))
                or hmac.compare_digest(gateway_key, action_key)):
            raise BridgeError("FEISHU_GATEWAY_KEYS_INVALID")
        if type(allow_unified_callbacks) is not bool or type(allow_trade_callbacks) is not bool:
            raise BridgeError("FEISHU_GATEWAY_CONFIG")
        self.interaction = interaction
        self.nonce_store = Path(nonce_store)
        self._gateway_key = gateway_key
        self._action_key = action_key
        self.clock_ms = clock_ms
        self.allow_unified_callbacks = allow_unified_callbacks
        self.allow_trade_callbacks = allow_trade_callbacks
        self.client05 = client05

    def service_workspace(self):
        if self.client05 is not None:
            self.client05.service_workspace(signing_key=self._action_key)

    def handle(self, body, *, timestamp, nonce, signature):
        now = self.clock_ms()
        if (type(body) is not bytes or not 0 < len(body) <= GATEWAY_BODY_LIMIT
                or type(timestamp) is not str or re.fullmatch(r"[1-9][0-9]{12}", timestamp) is None
                or abs(now - int(timestamp)) > GATEWAY_WINDOW_MS
                or type(nonce) is not str or _GATEWAY_NONCE.fullmatch(nonce) is None
                or type(signature) is not str or _GATEWAY_SIGNATURE.fullmatch(signature) is None):
            raise BridgeError("FEISHU_GATEWAY_SIGNATURE_INVALID")
        signed = b"QUANT_FEISHU_GATEWAY_V1\n" + timestamp.encode() + b"\n" + nonce.encode() + b"\n" + body
        if not hmac.compare_digest(signature, hmac.digest(self._gateway_key, signed, "sha256").hex()):
            raise BridgeError("FEISHU_GATEWAY_SIGNATURE_INVALID")
        origin, kind, value, option = self._event(body, now)
        authorize(origin, self.interaction.policy)
        with review_db(self.nonce_store, _GATEWAY_APP_ID, schema=_GATEWAY_SCHEMA) as db:
            db.execute("DELETE FROM nonces WHERE expires_ms<?", (now,))
            if db.execute("INSERT OR IGNORE INTO nonces VALUES (?,?)",
                          (nonce, int(timestamp) + GATEWAY_WINDOW_MS)).rowcount != 1:
                raise BridgeError("FEISHU_GATEWAY_REPLAY")
        if kind == "card.action.trigger":
            from .feishu_environment import CARD_FORMAT

            if isinstance(value, dict) and value.get("card_format") == CARD_FORMAT:
                if self.client05 is None:
                    raise BridgeError("FEISHU_CLIENT05_DEFAULT_OFF")
                return self.client05.handle(origin, value, signing_key=self._action_key, option=option)
            if isinstance(value, dict) and value.get("card_type") in TRADE_CARD_TYPES:
                if not self.allow_trade_callbacks:
                    raise BridgeError("FEISHU_TRADE_CALLBACK_DEFAULT_OFF")
                if value["card_type"] == "TRADE_CONFIRMATION_CARD":
                    return self.interaction.handle_trade_confirmation_callback(
                        origin, value, signing_key=self._action_key,
                    )
                return self.interaction.handle_trade_card_action(
                    origin, value, signing_key=self._action_key,
                )
            if isinstance(value, dict) and ("card_format" in value or "revision" in value):
                if not self.allow_unified_callbacks:
                    raise BridgeError("FEISHU_UNIFIED_CALLBACK_DEFAULT_OFF")
                return self.interaction.handle_unified_callback(origin, value, signing_key=self._action_key)
            return self.interaction.handle_callback(origin, value, signing_key=self._action_key)
        return self.interaction.handle_text(origin, value)

    @staticmethod
    def _event(body, now):
        try:
            document = json_body(body)
            if document["schema"] != "2.0":
                raise ValueError
            head, event = document["header"], document["event"]
            kind = head["event_type"]
            option = None
            if kind == "card.action.trigger":
                stamp = head["create_time"]
                operator, context = event["operator"], event["context"]
                open_id = operator["open_id"]
                chat_id, message_id = context["open_chat_id"], context["open_message_id"]
                value = event["action"]["value"]
                option = event["action"].get("option")
            elif kind == "im.message.receive_v1":
                sender, message = event["sender"], event["message"]
                if sender["sender_type"] != "user" or message["message_type"] != "text":
                    raise ValueError
                stamp = message["create_time"]
                open_id = sender["sender_id"]["open_id"]
                chat_id, message_id = message["chat_id"], message["message_id"]
                content = json_body(message["content"].encode("utf-8"))
                if type(content) is not dict or content.keys() != {"text"} or type(content["text"]) is not str:
                    raise ValueError
                value = content["text"]
            else:
                raise ValueError
            if (type(stamp) is not str or re.fullmatch(r"[1-9][0-9]{12}", stamp) is None
                    or not -GATEWAY_WINDOW_MS <= int(stamp) - now <= 0):
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            raise BridgeError("FEISHU_GATEWAY_EVENT_INVALID") from None
        return FeishuOrigin(open_id, chat_id, message_id, int(stamp)), kind, value, option


LOG = logging.getLogger("quant.feishu.unified")

_GATEWAY_TIMESTAMP = re.compile(r"[1-9][0-9]{12}")


class FeishuEnvironmentRouter:
    """Route one SDK-authenticated Feishu callback to exactly one environment.

    The environment marker is part of the action payload and must also be covered
    by the environment-specific action HMAC checked by that environment's gateway.
    Unknown, missing, disabled, or unconfigured environments fail closed.
    """

    def __init__(
        self,
        *,
        gateways: Mapping[str, object],
        gateway_keys: Mapping[str, bytes],
        enabled: Mapping[str, bool],
        clock_ms: Callable[[], int],
        nonce_factory: Callable[[bytes, dict], str] | None = None,
    ) -> None:
        names = set(gateways)
        if (
            not names
            or names != set(gateway_keys)
            or names != set(enabled)
            or not names <= ENVIRONMENT_IDS
            or not callable(clock_ms)
            or (nonce_factory is not None and not callable(nonce_factory))
        ):
            raise BridgeError("FEISHU_ENVIRONMENT_ROUTER_CONFIG")
        for name in names:
            key = gateway_keys[name]
            if (
                type(key) is not bytes
                or len(key) < 32
                or type(enabled[name]) is not bool
                or gateways[name] is None
            ):
                raise BridgeError("FEISHU_ENVIRONMENT_ROUTER_CONFIG")
        if len({gateway_keys[name] for name in names}) != len(names):
            raise BridgeError("FEISHU_ENVIRONMENT_KEYS_REUSED")
        self._gateways = dict(gateways)
        self._gateway_keys = dict(gateway_keys)
        self._enabled = dict(enabled)
        self._clock_ms = clock_ms
        self._nonce_factory = nonce_factory or self._stable_nonce

    @staticmethod
    def environment_for_event(body: bytes) -> str:
        if type(body) is not bytes or not 0 < len(body) <= GATEWAY_BODY_LIMIT:
            raise BridgeError("FEISHU_ENVIRONMENT_EVENT_INVALID")
        try:
            document = json_body(body)
            if document.get("schema") != "2.0":
                raise ValueError
            header = document["header"]
            event = document["event"]
            if header["event_type"] != "card.action.trigger":
                raise ValueError
            value = event["action"]["value"]
            environment_id = value["quant_environment"]
            if (
                value.get("card_format") != CARD_FORMAT
                or not {"surface", "snapshot", "revision", "action", "action_id"} <= value.keys()
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise BridgeError("FEISHU_ENVIRONMENT_REQUIRED") from exc
        if type(environment_id) is not str or environment_id not in ENVIRONMENT_IDS:
            raise BridgeError("FEISHU_ENVIRONMENT_REQUIRED")
        return environment_id

    @staticmethod
    def _stable_nonce(body: bytes, document: dict) -> str:
        header = document.get("header") if isinstance(document, dict) else None
        event_id = header.get("event_id") if isinstance(header, dict) else None
        seed = event_id if isinstance(event_id, str) and event_id else hashlib.sha256(body).hexdigest()
        return "feishu_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:48]

    def handle(self, body: bytes):
        environment_id = self.environment_for_event(body)
        if environment_id not in self._gateways or not self._enabled[environment_id]:
            raise BridgeError("FEISHU_ENVIRONMENT_DEFAULT_OFF")
        document = json_body(body)
        timestamp = str(self._clock_ms())
        nonce = self._nonce_factory(body, document)
        if _GATEWAY_TIMESTAMP.fullmatch(timestamp) is None or _GATEWAY_NONCE.fullmatch(nonce) is None:
            raise BridgeError("FEISHU_ENVIRONMENT_CLOCK_OR_NONCE_INVALID")
        signed = (
            b"QUANT_FEISHU_GATEWAY_V1\n"
            + timestamp.encode("ascii")
            + b"\n"
            + nonce.encode("ascii")
            + b"\n"
            + body
        )
        signature = hmac.new(self._gateway_keys[environment_id], signed, hashlib.sha256).hexdigest()
        return self._gateways[environment_id].handle(
            body, timestamp=timestamp, nonce=nonce, signature=signature,
        )


class EnvironmentFeishuGatewayIngress(FeishuGatewayIngress):
    """V6-only gateway that binds authorization to the selected environment chat."""

    def __init__(self, interaction, *, home_chat_id, unified_audience=None, **kwargs):
        if type(home_chat_id) is not str or not home_chat_id:
            raise BridgeError("HERMES_HOME_CHAT_INVALID")
        super().__init__(interaction, **kwargs)
        self.home_chat_id = home_chat_id
        self._unified_audience = unified_audience

    def _unified_event(self, body, now):
        """Normalize the SDK-authenticated unified event timestamp.

        Keep the original body for gateway HMAC, audience and replay checks.
        Accept Feishu card callback epoch microseconds and compatible seconds or
        milliseconds, including JSON integer encodings.
        Allow at most five seconds of provider clock lead, never extend old-event TTL.
        """
        document = json_body(body)
        header = document["header"]
        stamp = header.get("create_time")
        if type(stamp) is int:
            stamp = str(stamp)
        if type(stamp) is not str or re.fullmatch(r"[1-9][0-9]{9}(?:[0-9]{3}){0,2}", stamp) is None:
            LOG.warning("callback_timestamp_invalid type=%s length=%s",
                        type(stamp).__name__, len(stamp) if isinstance(stamp, str) else None)
            raise BridgeError("FEISHU_UNIFIED_EVENT_TIME_FORMAT")
        digits = len(stamp)
        # Card callbacks use microseconds; ordinary message events use milliseconds.
        stamp_ms = int(stamp) // 1000 if digits == 16 else int(stamp) * (1000 if digits == 10 else 1)
        if not -5000 <= now - stamp_ms <= GATEWAY_WINDOW_MS:
            LOG.warning("callback_timestamp_outside_window digits=%d", digits)
            raise BridgeError("FEISHU_UNIFIED_EVENT_TIME_WINDOW")
        LOG.info("callback_timestamp_normalized digits=%d", digits)
        header["create_time"] = str(stamp_ms)
        return self._event(encode(document).encode(), max(now, stamp_ms))

    def handle(self, body, *, timestamp, nonce, signature):
        now = self.clock_ms()
        if (
            type(body) is not bytes
            or not 0 < len(body) <= GATEWAY_BODY_LIMIT
            or type(timestamp) is not str
            or re.fullmatch(r"[1-9][0-9]{12}", timestamp) is None
            or abs(now - int(timestamp)) > GATEWAY_WINDOW_MS
            or type(nonce) is not str
            or _GATEWAY_NONCE.fullmatch(nonce) is None
            or type(signature) is not str
            or _GATEWAY_SIGNATURE.fullmatch(signature) is None
        ):
            raise BridgeError("FEISHU_GATEWAY_SIGNATURE_INVALID")
        signed = b"QUANT_FEISHU_GATEWAY_V1\n" + timestamp.encode() + b"\n" + nonce.encode() + b"\n" + body
        if not hmac.compare_digest(signature, hmac.digest(self._gateway_key, signed, "sha256").hex()):
            raise BridgeError("FEISHU_GATEWAY_SIGNATURE_INVALID")
        if self._unified_audience is not None and self.client05 is not None:
            origin, kind, value, option = self._unified_event(body, now)
        else:
            origin, kind, value, option = self._event(body, now)
        if (
            kind != "card.action.trigger"
            or not isinstance(value, dict)
            or value.get("card_format") != CARD_FORMAT
        ):
            raise BridgeError("FEISHU_CLIENT05_ONLY")
        authorize(origin, self.interaction.policy, home_chat_id=self.home_chat_id)
        if self._unified_audience is not None:
            if self.client05 is None:
                raise BridgeError("FEISHU_CLIENT05_DEFAULT_OFF")
            app_id, owner, card_allowed = self._unified_audience
            if json_body(body)["header"]["app_id"] != app_id or origin.sender_open_id != owner:
                raise BridgeError("FEISHU_UNIFIED_AUDIENCE")
            expected = review_action_id_for_environment(
                {name: item for name, item in value.items() if name != "action_id"},
                chat_id=origin.chat_id, sender_open_id=origin.sender_open_id,
                signing_key=self._action_key, expected_chat_id=self.home_chat_id,
            )
            if (value.get("quant_environment") != self.client05.environment_id
                    or type(value.get("action_id")) is not str
                    or re.fullmatch(r"[a-f0-9]{64}", value["action_id"]) is None
                    or not hmac.compare_digest(value["action_id"], expected)):
                raise BridgeError("FEISHU_UNIFIED_ACTION")
            if not card_allowed(origin, value):
                raise BridgeError("FEISHU_UNIFIED_ORIGINAL_CARD")
        with review_db(self.nonce_store, _GATEWAY_APP_ID, schema=_GATEWAY_SCHEMA) as db:
            db.execute("DELETE FROM nonces WHERE expires_ms<?", (now,))
            if db.execute(
                "INSERT OR IGNORE INTO nonces VALUES (?,?)",
                (nonce, int(timestamp) + GATEWAY_WINDOW_MS),
            ).rowcount != 1:
                raise BridgeError("FEISHU_GATEWAY_REPLAY")
        if self.client05 is None:
            raise BridgeError("FEISHU_CLIENT05_DEFAULT_OFF")
        return self.client05.handle(origin, value, signing_key=self._action_key, option=option)
