"""Read-only JSON queries and the separate owner-entered feedback action."""

import os
from collections import Counter
from pathlib import Path

from quant_core.journal import MANUAL_ACTIONS, Journal
from quant_core.model import DecisionError
from quant_core.reader import CoreJournalReader
from quant_core.replay_engine import replay
from quant_core.runtime_state import radar_state_path, scan_lock
from quant_transport.routes import DAILY_USE_SYMBOLS

from ._primitives import (
    CONTRACT_ID,  # noqa: F401 - public re-export
    GENUINE,  # noqa: F401 - public re-export
    HEX_DIGEST,  # noqa: F401 - public re-export
    MAX_AGE_MS,  # noqa: F401 - public re-export
    MAX_HISTORY,
    BridgeError,
    card_evidence,
    positive_timestamp,
    sha256_text,
    source_as_of,
    validate_limit,
    validate_symbol,
)
from .context_reader import read_card_context


class AuthenticatedFeedbackJournal(Journal):
    """Preserve the verified sender separately from the frozen event idempotency key."""

    def __init__(self, path, operator_id):
        super().__init__(path)
        self.operator_id = operator_id

    def add_event(self, db, kind, card, detail, **fields):
        super().add_event(db, kind, card, {**detail, "operator_id": self.operator_id}, **fields)


class AgentFacade:
    def __init__(self, state, *, s9_gate=None, s9_cycle_id=None, s9_known_shadow_card_ids=None):
        if s9_gate is not None or s9_cycle_id is not None or s9_known_shadow_card_ids is not None:
            raise BridgeError("S9_DEFAULT_OFF_DISABLED")
        self.state = Path(state).absolute()
        self.reader = CoreJournalReader(self.state / "decision.sqlite")

    def audit_cards(self, symbol=None):
        """Explicit immutable historical audit read."""
        validate_symbol(symbol)
        cards = self.reader.cards(symbol=symbol)
        for card in cards:
            card_evidence(card)
        return cards

    def audit_card_detail(self, card_id):
        """Explicit immutable historical audit lookup."""
        if not isinstance(card_id, str) or not card_id:
            raise BridgeError("INVALID_ARGUMENT")
        card = self.reader.card(card_id)
        if card is None:
            raise BridgeError("NOT_FOUND")
        card_evidence(card)
        return card

    def latest_cards(self, symbol=None):
        validate_symbol(symbol)
        latest = {}
        for card in self.reader.cards(symbol=symbol):
            latest[card["symbol"]] = card
        cards = [latest[sym] for sym in sorted(latest)]
        for card in cards:
            card_evidence(card)
        return cards

    def card_detail(self, card_id):
        if not isinstance(card_id, str) or not card_id:
            raise BridgeError("INVALID_ARGUMENT")
        return self.audit_card_detail(card_id)

    def episode_history(self, episode_id, *, limit=MAX_HISTORY, before_ms=None, audit_history=False):
        if type(audit_history) is not bool:
            raise BridgeError("INVALID_ARGUMENT")
        validate_limit(limit)
        if not isinstance(episode_id, str) or not episode_id:
            raise BridgeError("INVALID_ARGUMENT")
        if before_ms is not None and not positive_timestamp(before_ms):
            raise BridgeError("INVALID_ARGUMENT")
        as_of = before_ms - 1 if before_ms is not None else None
        cards = self.reader.cards(as_of_ms=as_of)
        history = [card for card in cards if card.get("episode_id") == episode_id][-limit:]
        for card in history:
            card_evidence(card)
        return history

    def recent_events(self, limit=MAX_HISTORY):
        validate_limit(limit)
        return self.reader.events()[-limit:]

    def health_summary(self):
        summary = {"journal_integrity": "OK", "latest_scan_ms": None, "card_counts_by_status": {}}
        try:
            cards = self.reader.cards()
        except DecisionError:
            summary["journal_integrity"] = "INTEGRITY_FAILURE" if self.reader.path.exists() else "SOURCE_UNAVAILABLE"
            return summary
        summary["latest_scan_ms"] = max(
            (stamp for card in cards if (stamp := source_as_of(card)) is not None),
            default=None,
        )
        summary["card_counts_by_status"] = dict(Counter(card["market_status"] for card in cards))
        return summary

    def verify_replay(self, card_id=None, symbol=None):
        validate_symbol(symbol)
        if card_id is not None:
            card = self.audit_card_detail(card_id)
            if symbol is not None and card["symbol"] != symbol:
                raise BridgeError("NOT_FOUND")
        return replay(self.state, self.reader, card_id, symbol)

    def market_context(self, *, symbol=None, card_id=None):
        if (symbol is None) == (card_id is None):
            raise BridgeError("INVALID_ARGUMENT")
        if card_id is not None:
            if not sha256_text(card_id):
                raise BridgeError("INVALID_ARGUMENT")
            card = self.card_detail(card_id)
        else:
            if type(symbol) is not str or symbol not in DAILY_USE_SYMBOLS:
                raise BridgeError("INVALID_ARGUMENT")
            cards = self.latest_cards(symbol)
            if not cards:
                raise BridgeError("NOT_FOUND")
            card = cards[0]
        lane = card_evidence(card)
        radar_root = radar_state_path(self.state)
        root = radar_root if os.path.lexists(radar_root) else self.state
        return read_card_context(root, card, card_lane=lane)

    def query(
        self,
        kind,
        *,
        symbol=None,
        card_id=None,
        episode_id=None,
        limit=MAX_HISTORY,
        before_ms=None,
        audit_history=False,
    ):
        if type(audit_history) is not bool:
            raise BridgeError("INVALID_ARGUMENT")
        if audit_history and kind not in {"card", "episode", "events", "health", "replay"}:
            raise BridgeError("AUDIT_HISTORY_UNSUPPORTED_FOR_KIND")
        if kind == "latest":
            return self.latest_cards(symbol)
        if kind == "card":
            return self.audit_card_detail(card_id) if audit_history else self.card_detail(card_id)
        if kind == "episode":
            return self.episode_history(episode_id, limit=limit, before_ms=before_ms, audit_history=audit_history)
        if kind == "events":
            return self.recent_events(limit)
        if kind == "health":
            return self.health_summary()
        if kind == "replay":
            return self.verify_replay(card_id, symbol)
        if kind == "market_context":
            if episode_id is not None or before_ms is not None or type(limit) is not int or limit != MAX_HISTORY:
                raise BridgeError("INVALID_ARGUMENT")
            return self.market_context(symbol=symbol, card_id=card_id)
        raise BridgeError("INVALID_ARGUMENT")

    def record_manual_feedback(self, card_id, operator_id, action, time_ms, note="", *, operator_event_id=None):
        if (
            not isinstance(action, str)
            or action not in MANUAL_ACTIONS
            or not isinstance(operator_id, str)
            or not 1 <= len(operator_id) <= 120
            or not isinstance(note, str)
            or len(note) > 2000
            or not positive_timestamp(time_ms)
        ):
            raise BridgeError("INVALID_ARGUMENT")
        self.card_detail(card_id)
        with scan_lock(self.state):
            if operator_event_id is None:
                return Journal(self.reader.path).manual(
                    card_id=card_id,
                    operator_id=operator_id,
                    action=action,
                    time_ms=time_ms,
                    note=note,
                )
            journal = AuthenticatedFeedbackJournal(self.reader.path, operator_id)
            event = journal.manual(
                card_id=card_id,
                operator_id=operator_event_id,
                action=action,
                time_ms=time_ms,
                note=note,
            )
            return {**event, "operator_id": operator_id}
