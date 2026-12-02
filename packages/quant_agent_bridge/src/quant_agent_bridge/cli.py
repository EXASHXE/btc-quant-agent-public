"""JSON CLI for local agent queries, rendering, delivery, and manual feedback."""

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from quant_core.cli import read_s9_product_activation, scan_lock, state_path
from quant_core.journal import MANUAL_ACTIONS, Journal
from quant_core.model import DecisionError, digest
from quant_core.strategy_journal_v2 import CycleReceiptReaderV2
from quant_transport.routes import SourceBlocked

from . import __version__
from .facade import (
    MAX_HISTORY,
    AgentFacade,
    AuthenticatedFeedbackJournal,
    BridgeError,
    positive_timestamp,
    sha256_text,
    source_as_of,
    validate_limit,
)
from .feishu_card import render_card
from .feishu_sender import FeishuConfig, FeishuSender, radar_card_context
from .hermes_runs_client import FEISHU_ACTION_KEY, scoped_credential
from .journal_cli import register_journal_subparsers, run_journal_command
from .proactive_analysis import MAX_AGE_MS
from .s9_publication import (
    S9PublicationGate,
    S9PublicationGateError,
    S9ReadOnlyVerifierConfig,
    TrustedS9ReadOnlyVerifier,
    build_readonly_s9_gate,
)

MAX_OUTPUT_BYTES = 8_000_000
_S9_PATH_ATTRS = (
    "s9_shadow_root",
    "s9_selection_path",
    "s9_approval_path",
    "s9_config_path",
    "s9_release_manifest_path",
    "s9_feishu_config_path",
)


class _ProductS9Verifier(TrustedS9ReadOnlyVerifier):
    def __init__(self, activation):
        self.activation = activation
        super().__init__(S9ReadOnlyVerifierConfig(
            shadow_root=activation.shadow_root, **activation.approval_paths(),
        ))

    def resolve_latest_publishable_cycle_id(self):
        if read_s9_product_activation(self.activation.state) != self.activation:
            raise S9PublicationGateError("S9_ACTIVATION_CHANGED")
        return super().resolve_latest_publishable_cycle_id()

    def verify_cycle_publishable(self, cycle_id, *, now_utc=None):
        if self.resolve_latest_publishable_cycle_id() != cycle_id:
            raise S9PublicationGateError("S9_CURRENT_CYCLE_MISMATCH")
        result = super().verify_cycle_publishable(cycle_id, now_utc=now_utc)
        if result["final_publication_approval"]["classification"] == "NEXT_GENERATION_PENDING":
            raise S9PublicationGateError("S9_APPROVAL_DRIFT_OR_UNAPPROVED")
        approval = self.activation.validate_approval(now_utc).approval
        if approval.raw_sha256 != result["final_publication_approval"]["approval_raw_sha256"]:
            raise S9PublicationGateError("S9_APPROVAL_DRIFT_OR_UNAPPROVED")
        target = FeishuConfig.load(self.config.feishu_config_path, expected_sha256=approval.feishu_config_sha256)
        if target.receive_id != approval.approved_destination:
            raise S9PublicationGateError("S9_DESTINATION_MISMATCH")
        boundary = self.cycle_boundary(cycle_id, result["cycle_receipt_id"])
        now_ms = int(now_utc.timestamp() * 1000)
        if not 0 <= now_ms - boundary["cycle_ms"] <= MAX_AGE_MS:
            raise S9PublicationGateError("S9_CURRENT_CYCLE_STALE")
        if self.resolve_latest_publishable_cycle_id() != cycle_id:
            raise S9PublicationGateError("S9_CURRENT_CYCLE_MISMATCH")
        return result

    def cycle_boundary(self, cycle_id, receipt_id):
        receipt = CycleReceiptReaderV2(self.runtime.cycle_receipt_path).latest_for_cycle(cycle_id)
        if receipt is None or receipt_id != receipt["receipt_id"]:
            raise S9PublicationGateError("S9_PINNED_IDENTITY_CHANGED")
        return receipt["boundary_identity"]

    def verify_delivery_target(self, *, receive_id, feishu_config_sha256=None, intent=None, now_utc=None):
        if intent is None or self.resolve_latest_publishable_cycle_id() != intent.cycle_id:
            raise S9PublicationGateError("S9_CURRENT_CYCLE_MISMATCH")
        return super().verify_delivery_target(
            receive_id=receive_id, feishu_config_sha256=feishu_config_sha256, intent=intent, now_utc=now_utc,
        )


class _ProductS9Gate(S9PublicationGate):
    def __init__(self, verifier):
        super().__init__(verifier)
        self._product_verifier = verifier

    def prepare_publication_intent(self, cycle_id, *, card_id=None, card=None,
                                   known_shadow_card_ids=None, now_utc=None):
        checked = now_utc if now_utc is not None else datetime.now(UTC)
        intent = super().prepare_publication_intent(
            cycle_id, card_id=card_id, card=card, known_shadow_card_ids=known_shadow_card_ids, now_utc=checked,
        )
        if card is not None:
            boundary = self._product_verifier.cycle_boundary(cycle_id, intent.cycle_receipt_id)
            source = card.get("evaluation_receipt") or {}
            if (source.get("source_publication_sha256") != boundary["source_publication_sha256"]
                    or source.get("bar_cutoff_venue_ms") != boundary["bar_cutoff_ms"]
                    or source.get("source_origin") != boundary["source_origin"]
                    or source.get("source_lane") != boundary["evidence_lane"]
                    or source_as_of(card) != boundary["cycle_ms"]):
                raise S9PublicationGateError("S9_CARD_SOURCE_MISMATCH")
            now_ms = int(checked.timestamp() * 1000)
            visible = source_as_of(card)
            expires = (card.get("episode") or {}).get("expires_at_ms")
            if visible is None or not 0 <= now_ms - visible <= MAX_AGE_MS:
                raise S9PublicationGateError("S9_CURRENT_CARD_STALE")
            if card.get("market_status") in {"WATCH", "EXECUTABLE"} and (
                type(expires) is not int or expires <= now_ms
            ):
                raise S9PublicationGateError("S9_CURRENT_CARD_EXPIRED")
        return intent


def product_s9_gate(activation):
    """Shared current product verifier for Radar, Bridge CLI and human Hermes ingress."""
    return _ProductS9Gate(_ProductS9Verifier(activation))


class _ProductAgentFacade(AgentFacade):
    def record_manual_feedback(self, card_id, operator_id, action, time_ms, note="", *, operator_event_id=None):
        if (not isinstance(action, str) or action not in MANUAL_ACTIONS
                or not isinstance(operator_id, str) or not 1 <= len(operator_id) <= 120
                or not isinstance(note, str) or len(note) > 2000 or not positive_timestamp(time_ms)):
            raise BridgeError("INVALID_ARGUMENT")
        with scan_lock(self.state):
            self.card_detail(card_id)
            if operator_event_id is None:
                return Journal(self.reader.path).manual(
                    card_id=card_id, operator_id=operator_id, action=action, time_ms=time_ms, note=note,
                )
            event = AuthenticatedFeedbackJournal(self.reader.path, operator_id).manual(
                card_id=card_id, operator_id=operator_event_id, action=action, time_ms=time_ms, note=note,
            )
            return {**event, "operator_id": operator_id}


def product_facade(state):
    activation = read_s9_product_activation(state)
    if activation is None:
        return AgentFacade(state)
    return _ProductAgentFacade(state, s9_gate=product_s9_gate(activation))


def query_product(facade, kind, *, audit_history=False, **selectors):
    """Keep implicit product events and health inside the eligible current view."""
    if type(audit_history) is not bool:
        raise BridgeError("INVALID_ARGUMENT")
    gate = facade.s9_gate
    if gate is None or audit_history or kind == "replay":
        return facade.query(kind, audit_history=audit_history, **selectors)
    cycle_id = facade.s9_cycle_id or gate.resolve_current_cycle_id()
    intent = gate.prepare_publication_intent(cycle_id)
    if kind == "events":
        limit = selectors.get("limit", MAX_HISTORY)
        validate_limit(limit)
        ids = set(intent.production_card_ids)
        result = [event for event in facade.reader.events() if event["card_id"] in ids][-limit:]
    elif kind == "health":
        cards = facade.latest_cards()
        result = {"journal_integrity": "OK",
                  "latest_scan_ms": max((source_as_of(card) for card in cards), default=None),
                  "card_counts_by_status": dict(Counter(card["market_status"] for card in cards))}
    elif kind == "market_context":
        result = product_market_context(facade, symbol=selectors.get("symbol"), card_id=selectors.get("card_id"),
                                        limit=selectors.get("limit", MAX_HISTORY),
                                        episode_id=selectors.get("episode_id"), before_ms=selectors.get("before_ms"))
    else:
        result = facade.query(kind, **selectors)
        if kind == "analysis":
            for entry in result:
                for fact in entry["artifact"]["observation"]["facts"]:
                    card = facade.card_detail(fact["card_id"])
                    if (fact["symbol"] != card["symbol"] or fact["as_of_ms"] != source_as_of(card)
                            or fact["card_sha"] != digest(card)):
                        raise BridgeError("ANALYSIS_ARTIFACT_BINDING")
    gate.recheck_publication_intent(intent)
    return result


def product_market_context(facade, *, symbol=None, card_id=None, limit=MAX_HISTORY, episode_id=None, before_ms=None):
    if ((symbol is None) == (card_id is None) or episode_id is not None or before_ms is not None
            or type(limit) is not int or limit != MAX_HISTORY):
        raise BridgeError("INVALID_ARGUMENT")
    if card_id is not None:
        if not sha256_text(card_id):
            raise BridgeError("INVALID_ARGUMENT")
        card = facade.card_detail(card_id)
    else:
        cards = facade.latest_cards(symbol)
        if not cards:
            raise BridgeError("NOT_FOUND")
        card = cards[0]
    return radar_card_context(facade, card, legacy=True)


def _add_s9_arguments(sub):
    sub.add_argument("--s9-cycle-id")
    sub.add_argument("--s9-shadow-root")
    sub.add_argument("--s9-selection-path")
    sub.add_argument("--s9-approval-path")
    sub.add_argument("--s9-config-path")
    sub.add_argument("--s9-release-manifest-path")
    sub.add_argument("--s9-feishu-config-path")


def _build_s9_gate_from_args(args, activation=None):
    cycle_id = getattr(args, "s9_cycle_id", None)
    path_values = {attr: getattr(args, attr, None) for attr in _S9_PATH_ATTRS}
    if activation is not None:
        expected = {"shadow_root": activation.shadow_root, **activation.approval_paths()}
        if any(value is not None and value != expected[attr.removeprefix("s9_")].as_posix()
               for attr, value in path_values.items()):
            raise BridgeError("S9_GATE_BINDING_MISMATCH")
        if any(value is not None for value in path_values.values()) and any(
            value is None for value in path_values.values()
        ):
            raise BridgeError("S9_GATE_BINDING_INCOMPLETE")
        gate = product_s9_gate(activation)
        if cycle_id is not None and cycle_id != gate.resolve_current_cycle_id():
            raise BridgeError("S9_CURRENT_CYCLE_MISMATCH")
        if cycle_id is None and args.command == "send":
            cycle_id = gate.resolve_current_cycle_id()
        return gate, cycle_id
    if cycle_id is None and all(val is None for val in path_values.values()):
        return None, None
    if any(val is None for val in path_values.values()):
        raise BridgeError("S9_GATE_BINDING_INCOMPLETE")
    if args.command == "send" and cycle_id is None:
        raise BridgeError("S9_GATE_BINDING_INCOMPLETE")
    config = S9ReadOnlyVerifierConfig(
        shadow_root=Path(path_values["s9_shadow_root"]),
        selection_path=Path(path_values["s9_selection_path"]),
        approval_path=Path(path_values["s9_approval_path"]),
        config_path=Path(path_values["s9_config_path"]),
        release_manifest_path=Path(path_values["s9_release_manifest_path"]),
        feishu_config_path=Path(path_values["s9_feishu_config_path"]),
    )
    return build_readonly_s9_gate(config), cycle_id


class JSONParser(argparse.ArgumentParser):
    def error(self, _message):
        raise BridgeError("INVALID_ARGUMENT")


def parser():
    arg = JSONParser(prog="quant-bridge", allow_abbrev=False)
    arg.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = arg.add_subparsers(dest="command", required=True)
    for name in ("query", "render", "send", "feedback"):
        sub = commands.add_parser(name, allow_abbrev=False)
        sub.add_argument("--state")
        sub.add_argument("--card-id", required=name == "feedback")
        if name != "feedback":
            sub.add_argument("--symbol")
        if name == "query":
            sub.add_argument(
                "--kind",
                required=True,
                choices=("latest", "card", "episode", "events", "health", "replay", "market_context"),
            )
            sub.add_argument("--episode-id")
            sub.add_argument("--limit", type=int, default=MAX_HISTORY)
            sub.add_argument("--before-ms", type=int)
            sub.add_argument("--audit-history", action="store_true")
            _add_s9_arguments(sub)
        elif name == "render":
            sub.add_argument("--radar-v2", action="store_true")
            _add_s9_arguments(sub)
        elif name == "send":
            sub.add_argument("--radar-v2", action="store_true")
            mode = sub.add_mutually_exclusive_group()
            mode.add_argument("--dry-run", action="store_true")
            mode.add_argument("--live-feishu", action="store_true")
            sub.add_argument("--config")
            sub.add_argument("--expected-receive-id")
            sub.add_argument("--review-audience")
            sub.add_argument("--deterministic-fallback", action="store_true", help=argparse.SUPPRESS)
            sub.add_argument("--expected-feishu-config-sha256", help=argparse.SUPPRESS)
            _add_s9_arguments(sub)
        elif name == "feedback":
            sub.add_argument("--operator-id", required=True)
            sub.add_argument("--action", required=True, choices=sorted(MANUAL_ACTIONS))
            sub.add_argument("--time-ms", required=True, type=int)
            sub.add_argument("--note", default="")
    register_journal_subparsers(commands)
    return arg


def run(args):
    if args.command in {"journal-add", "journal-query"}:
        return run_journal_command(args)
    state = state_path(args.state)
    activation = read_s9_product_activation(state)
    s9_gate, s9_cycle_id = _build_s9_gate_from_args(args, activation)
    facade_type = _ProductAgentFacade if activation is not None else AgentFacade
    facade = facade_type(state, s9_gate=s9_gate, s9_cycle_id=s9_cycle_id)
    if args.command == "query":
        return query_product(facade, args.kind, symbol=args.symbol, card_id=args.card_id, episode_id=args.episode_id,
                             limit=args.limit, before_ms=args.before_ms, audit_history=args.audit_history)
    if args.command == "feedback":
        return facade.record_manual_feedback(args.card_id, args.operator_id, args.action, args.time_ms, args.note)
    if args.command == "send" and args.radar_v2 and args.card_id is None:
        raise BridgeError("INVALID_ARGUMENT")
    render_intent = None
    if activation is not None and args.command == "render":
        facade.s9_cycle_id = s9_cycle_id or s9_gate.resolve_current_cycle_id()
        render_intent = s9_gate.prepare_publication_intent(facade.s9_cycle_id)
    if args.card_id:
        cards = [facade.card_detail(args.card_id)]
        if args.symbol is not None and cards[0]["symbol"] != args.symbol:
            raise BridgeError("NOT_FOUND")
    else:
        cards = facade.latest_cards(args.symbol)
    if args.command == "render":
        if args.radar_v2:
            results = [
                render_card(card, market_context=radar_card_context(facade, card, legacy=True))
                for card in cards
            ]
        else:
            results = [render_card(card) for card in cards]
        if render_intent is not None:
            s9_gate.recheck_publication_intent(render_intent)
    else:
        if args.config is not None and not args.live_feishu:
            raise BridgeError("FEISHU_CONFIG_REQUIRES_LIVE_FLAG")
        if args.expected_receive_id is not None and not args.live_feishu:
            raise BridgeError("FEISHU_DESTINATION_REQUIRES_LIVE_FLAG")
        if args.expected_feishu_config_sha256 is not None and not (
            args.live_feishu and (args.radar_v2 or s9_gate is not None)
        ):
            raise BridgeError("FEISHU_CONFIG_BINDING_REQUIRES_LIVE_V2")
        effective_config_path = args.config
        if s9_gate is not None and args.live_feishu:
            bound_feishu = (activation.approval_paths()["feishu_config_path"].as_posix()
                            if activation is not None else args.s9_feishu_config_path)
            if effective_config_path is None:
                effective_config_path = bound_feishu
            else:
                config_selector = (effective_config_path if activation is not None
                                   else Path(effective_config_path).as_posix())
                if config_selector != bound_feishu:
                    raise BridgeError("S9_FEISHU_CONFIG_MISMATCH")
        review = {}
        if args.review_audience is not None:
            directory = os.environ.get("CREDENTIALS_DIRECTORY")
            if not directory or not args.live_feishu or not args.expected_receive_id:
                raise BridgeError("REVIEW_CALLBACK_DESTINATION_REQUIRED")
            review = {
                "review_audience": args.review_audience,
                "review_signing_key": scoped_credential(Path(directory), FEISHU_ACTION_KEY),
            }
        sender = FeishuSender(facade, config_path=effective_config_path)
        s9_kwargs = {"s9_gate": s9_gate, "s9_cycle_id": s9_cycle_id} if s9_gate is not None else {}
        results = [
            sender.send(
                card["card_id"],
                live_feishu=args.live_feishu,
                expected_receive_id=args.expected_receive_id,
                **({"radar_v2": True, "expected_config_sha256": args.expected_feishu_config_sha256}
                   if args.radar_v2
                   else ({"expected_config_sha256": args.expected_feishu_config_sha256}
                         if args.expected_feishu_config_sha256 is not None
                         else {})),
                **s9_kwargs,
                **review,
                **({"deterministic_fallback": True} if args.deterministic_fallback else {}),
            )
            for card in cards
        ]
    if args.card_id is not None or args.symbol is not None:
        if not results:
            raise BridgeError("NOT_FOUND")
        return results[0]
    return results


def main(argv=None):
    try:
        result = run(parser().parse_args(argv))
        data = json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False)
        if len(data.encode("utf-8")) > MAX_OUTPUT_BYTES:
            raise BridgeError("RESULT_TOO_LARGE")
        print(data)
        return 0
    except (BridgeError, DecisionError, SourceBlocked) as exc:
        print(json.dumps({"error": exc.code}), file=sys.stderr)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        print(json.dumps({"error": "INTERNAL_REDACTED"}), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
