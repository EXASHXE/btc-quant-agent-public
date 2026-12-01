"""Read-only JSON queries and the separate owner-entered feedback action."""

import re
import time
from collections import Counter
from pathlib import Path

from quant_core.cli import replay, scan_lock
from quant_core.journal import MANUAL_ACTIONS, Journal
from quant_core.model import CARD, SYNTHETIC, DecisionError, digest
from quant_core.radar_runtime import radar_state_path
from quant_core.reader import CoreJournalReader
from quant_transport.routes import SYMBOLS

from .analysis_card import AnalysisCardError, analysis_history
from .context_reader import read_card_context

CONTRACT_ID = "V080_QUANT_AGENT_CONTRACT_V1"
GENUINE = "PERSONAL_PUBLIC_MARKET_GENUINE"
MAX_HISTORY = 50
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


class BridgeError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def positive_timestamp(value):
    return type(value) is int and value > 0


def source_as_of(card):
    stamp = (card.get("evaluation_receipt") or {}).get("source_published_venue_ms")
    return stamp if positive_timestamp(stamp) else None


def sha256_text(value):
    return isinstance(value, str) and HEX_DIGEST.fullmatch(value) is not None


def card_evidence(card):
    if card.get("schema") != CARD:
        raise BridgeError("INVALID_CARD_SCHEMA")
    receipt = card.get("evaluation_receipt") or {}
    lane = card.get("evidence")
    if lane == SYNTHETIC:
        if receipt.get("source_lane") not in {None, SYNTHETIC}:
            raise BridgeError("CARD_EVIDENCE_UNVERIFIED")
        return "SYNTHETIC"
    if (lane == GENUINE and receipt.get("source_lane") == GENUINE
            and receipt.get("source_origin") == "PERSONAL_TRANSPORT_V3"
            and sha256_text(receipt.get("source_publication_sha256"))
            and sha256_text(receipt.get("source_lineage")) and positive_timestamp(receipt.get("source_scan_id"))
            and source_as_of(card) is not None):
        return "GENUINE"
    raise BridgeError("CARD_EVIDENCE_UNVERIFIED")


def validate_symbol(symbol):
    if symbol is not None and symbol not in SYMBOLS:
        raise BridgeError("INVALID_ARGUMENT")


def validate_limit(limit):
    if type(limit) is not int or not 1 <= limit <= MAX_HISTORY:
        raise BridgeError("INVALID_ARGUMENT")


class AuthenticatedFeedbackJournal(Journal):
    """Preserve the verified sender separately from the frozen event idempotency key."""

    def __init__(self, path, operator_id):
        super().__init__(path)
        self.operator_id = operator_id

    def add_event(self, db, kind, card, detail, **fields):
        super().add_event(db, kind, card, {**detail, "operator_id": self.operator_id}, **fields)


class AgentFacade:
    def __init__(self, state, *, s9_gate=None, s9_cycle_id=None, s9_known_shadow_card_ids=None):
        if s9_gate is None and (s9_cycle_id is not None or s9_known_shadow_card_ids is not None):
            raise BridgeError("S9_GATE_BINDING_INCOMPLETE")
        if s9_gate is not None:
            from .s9_publication import S9PublicationGate

            if not isinstance(s9_gate, S9PublicationGate):
                raise BridgeError("S9_VERIFIER_INVALID")
            if s9_cycle_id is not None and not sha256_text(s9_cycle_id):
                raise BridgeError("S9_INVALID_CYCLE_ID")
        self.state = Path(state).absolute()
        self.reader = CoreJournalReader(self.state / "decision.sqlite")
        self.s9_gate = s9_gate
        self.s9_cycle_id = s9_cycle_id
        self.s9_known_shadow_card_ids = s9_known_shadow_card_ids

    def _active_s9_intent(self, *, card_id=None, card=None):
        assert self.s9_gate is not None
        cycle_id = (
            self.s9_cycle_id
            if self.s9_cycle_id is not None
            else self.s9_gate.resolve_current_cycle_id()
        )
        return self.s9_gate.prepare_publication_intent(
            cycle_id,
            card_id=card_id,
            known_shadow_card_ids=self.s9_known_shadow_card_ids,
            card=card,
        )

    def audit_cards(self, symbol=None):
        """Explicit immutable historical audit read independent of current S9 visibility."""
        validate_symbol(symbol)
        cards = self.reader.cards(symbol=symbol)
        for card in cards:
            card_evidence(card)
        return cards

    def audit_card_detail(self, card_id):
        """Explicit immutable historical audit lookup independent of current S9 visibility."""
        if not isinstance(card_id, str) or not card_id:
            raise BridgeError("INVALID_ARGUMENT")
        card = self.reader.card(card_id)
        if card is None:
            raise BridgeError("NOT_FOUND")
        card_evidence(card)
        return card

    def latest_cards(self, symbol=None):
        validate_symbol(symbol)
        if self.s9_gate is None:
            latest = {}
            for card in self.reader.cards(symbol=symbol):
                latest[card["symbol"]] = card
            cards = [latest[sym] for sym in sorted(latest)]
            for card in cards:
                card_evidence(card)
            return cards
        intent = self._active_s9_intent()
        eligible_ids = set(intent.production_card_ids)
        latest = {}
        for card in self.reader.cards(symbol=symbol):
            if card["card_id"] in eligible_ids:
                latest[card["symbol"]] = card
        cards = [latest[sym] for sym in sorted(latest)]
        for card in cards:
            self.s9_gate.recheck_publication_intent(
                intent,
                expected_card_id=card["card_id"],
                known_shadow_card_ids=self.s9_known_shadow_card_ids,
                card=card,
            )
            card_evidence(card)
        return cards

    def card_detail(self, card_id):
        if not isinstance(card_id, str) or not card_id:
            raise BridgeError("INVALID_ARGUMENT")
        if self.s9_gate is None:
            return self.audit_card_detail(card_id)
        intent = self._active_s9_intent(card_id=card_id)
        card = self.reader.card(card_id)
        if card is None:
            raise BridgeError("NOT_FOUND")
        self.s9_gate.recheck_publication_intent(
            intent,
            expected_card_id=card_id,
            known_shadow_card_ids=self.s9_known_shadow_card_ids,
            card=card,
        )
        card_evidence(card)
        return card

    def episode_history(self, episode_id, *, limit=MAX_HISTORY, before_ms=None, audit_history=False):
        if type(audit_history) is not bool:
            raise BridgeError("INVALID_ARGUMENT")
        validate_limit(limit)
        if not isinstance(episode_id, str) or not episode_id:
            raise BridgeError("INVALID_ARGUMENT")
        if before_ms is not None and not positive_timestamp(before_ms):
            raise BridgeError("INVALID_ARGUMENT")
        intent = None
        if self.s9_gate is not None and not audit_history:
            intent = self._active_s9_intent()
        as_of = before_ms - 1 if before_ms is not None else None
        cards = self.reader.cards(as_of_ms=as_of)
        history = [card for card in cards if card.get("episode_id") == episode_id]
        if intent is not None:
            eligible_ids = set(intent.production_card_ids)
            history = [card for card in history if card["card_id"] in eligible_ids]
        history = history[-limit:]
        for card in history:
            if intent is not None:
                self.s9_gate.recheck_publication_intent(
                    intent,
                    expected_card_id=card["card_id"],
                    known_shadow_card_ids=self.s9_known_shadow_card_ids,
                    card=card,
                )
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
        summary["latest_scan_ms"] = max((stamp for card in cards if (stamp := source_as_of(card)) is not None),
                                        default=None)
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
            if type(symbol) is not str or symbol not in SYMBOLS:
                raise BridgeError("INVALID_ARGUMENT")
            cards = self.latest_cards(symbol)
            if not cards:
                raise BridgeError("NOT_FOUND")
            card = cards[0]
        lane = card_evidence(card)
        return read_card_context(self.state, card, card_lane=lane)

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
        if kind == "analysis":
            if symbol is not None or episode_id is not None or not sha256_text(card_id):
                raise BridgeError("INVALID_ARGUMENT")
            card = self.card_detail(card_id)
            s9_intent = self._active_s9_intent(card_id=card_id, card=card) if self.s9_gate is not None else None
            now_ms = time.time_ns() // 1_000_000
            try:
                history = analysis_history(
                    radar_state_path(self.state), card_id, limit=10 if limit == MAX_HISTORY else limit,
                    before_ms=now_ms + 1 if before_ms is None else before_ms, now_ms=now_ms,
                )
            except AnalysisCardError as exc:
                raise BridgeError(str(exc)) from None
            publication = (card.get("evaluation_receipt") or {}).get("source_publication_sha256")
            for result in history:
                facts = result["artifact"]["observation"]["facts"]
                if s9_intent is not None:
                    eligible_ids = set(s9_intent.production_card_ids)
                    for row in facts:
                        fact_cid = row.get("card_id")
                        if not sha256_text(fact_cid) or fact_cid not in eligible_ids:
                            raise BridgeError("S9_CARD_NOT_IN_PRODUCTION_IDS")
                linked = next(row for row in facts if row["card_id"] == card_id)
                if (card_evidence(card) != "GENUINE" or linked["symbol"] != card["symbol"]
                        or linked["as_of_ms"] != source_as_of(card) or linked["publication_sha"] != publication
                        or linked["card_sha"] != digest(card)):
                    raise BridgeError("ANALYSIS_ARTIFACT_BINDING")
            return history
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
        if (not isinstance(action, str) or action not in MANUAL_ACTIONS
                or not isinstance(operator_id, str) or not 1 <= len(operator_id) <= 120
                or not isinstance(note, str) or len(note) > 2000 or not positive_timestamp(time_ms)):
            raise BridgeError("INVALID_ARGUMENT")
        self.card_detail(card_id)
        with scan_lock(self.state):
            if operator_event_id is None:
                return Journal(self.reader.path).manual(
                    card_id=card_id, operator_id=operator_id, action=action, time_ms=time_ms, note=note,
                )
            journal = AuthenticatedFeedbackJournal(self.reader.path, operator_id)
            event = journal.manual(
                card_id=card_id, operator_id=operator_event_id, action=action, time_ms=time_ms, note=note,
            )
            return {**event, "operator_id": operator_id}
