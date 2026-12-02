"""Structured human review actions for the native Hermes Feishu gateway."""

from dataclasses import asdict
import hmac
import json
import re

from quant_core.model import digest
from quant_core.monitoring_contracts import ACCOUNT_STATUSES
from quant_core.review_storage import review_db
from quant_transport.routes import SYMBOLS, is_symbol

from .facade import BridgeError
from .feishu_card import REVIEW_BUTTONS, render_card, review_action_id
from .hermes_adapter import authorize
from .manual_journal import PROVENANCE
from .opportunity_watchlist import INTENTION_NOTICE
from .review_privacy import private_text, public_review_payload, redact_query, stable_id

_INGRESS_APP_ID = 0x5146494E
_INGRESS_SCHEMA = (
    """CREATE TABLE watch_actions (
        request_id TEXT PRIMARY KEY, actor TEXT NOT NULL, fingerprint TEXT NOT NULL,
        episode_id TEXT NOT NULL, origin_ms INTEGER NOT NULL
    ) WITHOUT ROWID""",
    "CREATE INDEX watch_actions_episode ON watch_actions(episode_id, origin_ms)",
)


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
_ASSET_ALIASES = {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT", **{symbol: symbol for symbol in SYMBOLS}}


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
    def __init__(self, *, policy, facade, watchlist, journal, memory, market_context):
        self.policy = policy
        self.facade = facade
        self.watchlist = watchlist
        self.journal = journal
        self.memory = memory
        self.market_context = market_context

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
        expiry, evaluated = episode.get("expires_at_ms"), card.get("evaluated_ms")
        if (card.get("card_id") != card_id or card.get("episode_id") != episode_id
                or episode.get("episode_id") != episode_id or card.get("market_status") not in ("WATCH", "EXECUTABLE")
                or type(expiry) is not int or type(evaluated) is not int
                or not evaluated <= origin.time_ms < expiry):
            raise BridgeError("REVIEW_CALLBACK_CARD_INVALID")
        return self._handle(origin, {"action": payload["action"], "episode_id": episode_id},
                            request_id=action_id, bound_card=card)

    def handle(self, origin, request, *, human_text=None):
        """Consume a text command using the gateway's authenticated human origin."""
        authorize(origin, self.policy)
        request_id = digest(["feishu-request", origin.chat_id, origin.message_id])
        return self._handle(origin, request, request_id=request_id, human_text=human_text)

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
                    "card_a": render_card(card),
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
