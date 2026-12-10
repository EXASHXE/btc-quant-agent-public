"""JSON CLI for local agent queries, rendering, delivery, and manual feedback."""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from quant_core.cli import read_s9_product_activation
from quant_core.journal import MANUAL_ACTIONS
from quant_core.model import DecisionError
from quant_core.runtime_state import state_path
from quant_transport.routes import SourceBlocked

from . import __version__
from ._primitives import (
    MAX_AGE_MS,  # noqa: F401 - public re-export
    MAX_HISTORY,
    BridgeError,
    sha256_text,
)
from .facade import AgentFacade
from .feishu_sender import FeishuSender, radar_card_context
from .hermes_runs_client import FEISHU_ACTION_KEY, scoped_credential
from .journal_cli import register_journal_subparsers, run_journal_command
from .v6_cards import render_opportunity
from .v6_opportunity_view import build_unified_opportunity_view

MAX_OUTPUT_BYTES = 8_000_000


def product_facade(state):
    """Fail closed if an S9 product activation exists while S9=DEFAULT_OFF."""
    if read_s9_product_activation(state) is not None:
        raise BridgeError("S9_DEFAULT_OFF_DISABLED")
    return AgentFacade(state)


def query_product(facade, kind, *, audit_history=False, **selectors):
    if type(audit_history) is not bool:
        raise BridgeError("INVALID_ARGUMENT")
    return facade.query(kind, audit_history=audit_history, **selectors)


def product_market_context(facade, *, symbol=None, card_id=None, limit=MAX_HISTORY, episode_id=None, before_ms=None):
    if (
        (symbol is None) == (card_id is None)
        or episode_id is not None
        or before_ms is not None
        or type(limit) is not int
        or limit != MAX_HISTORY
    ):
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
        elif name == "render":
            sub.add_argument("--radar-v2", action="store_true")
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
    facade = product_facade(state)
    if args.command == "query":
        return query_product(
            facade,
            args.kind,
            symbol=args.symbol,
            card_id=args.card_id,
            episode_id=args.episode_id,
            limit=args.limit,
            before_ms=args.before_ms,
            audit_history=args.audit_history,
        )
    if args.command == "feedback":
        return facade.record_manual_feedback(args.card_id, args.operator_id, args.action, args.time_ms, args.note)
    if args.command == "send" and args.radar_v2 and args.card_id is None:
        raise BridgeError("INVALID_ARGUMENT")
    if args.card_id:
        cards = [facade.card_detail(args.card_id)]
        if args.symbol is not None and cards[0]["symbol"] != args.symbol:
            raise BridgeError("NOT_FOUND")
    else:
        cards = facade.latest_cards(args.symbol)
    if args.command == "render":
        if args.radar_v2:
            results = [
                render_opportunity(build_unified_opportunity_view(
                    card, market_context=radar_card_context(facade, card, legacy=True),
                ), card)
                for card in cards
            ]
        else:
            results = [render_opportunity(build_unified_opportunity_view(card), card) for card in cards]
    else:
        if args.config is not None and not args.live_feishu:
            raise BridgeError("FEISHU_CONFIG_REQUIRES_LIVE_FLAG")
        if args.expected_receive_id is not None and not args.live_feishu:
            raise BridgeError("FEISHU_DESTINATION_REQUIRES_LIVE_FLAG")
        if args.expected_feishu_config_sha256 is not None and not (args.live_feishu and args.radar_v2):
            raise BridgeError("FEISHU_CONFIG_BINDING_REQUIRES_LIVE_V2")
        review = {}
        if args.review_audience is not None:
            directory = os.environ.get("CREDENTIALS_DIRECTORY")
            if not directory or not args.live_feishu or not args.expected_receive_id:
                raise BridgeError("REVIEW_CALLBACK_DESTINATION_REQUIRED")
            review = {
                "review_audience": args.review_audience,
                "review_signing_key": scoped_credential(Path(directory), FEISHU_ACTION_KEY),
            }
        sender = FeishuSender(facade, config_path=args.config)
        results = [
            sender.send(
                card["card_id"],
                live_feishu=args.live_feishu,
                expected_receive_id=args.expected_receive_id,
                **(
                    {"radar_v2": True, "expected_config_sha256": args.expected_feishu_config_sha256}
                    if args.radar_v2
                    else (
                        {"expected_config_sha256": args.expected_feishu_config_sha256}
                        if args.expected_feishu_config_sha256 is not None
                        else {}
                    )
                ),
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
