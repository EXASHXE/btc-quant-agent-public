"""Standalone local-only CLI for manual_trade_journal.sqlite (S8D-F02)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from typing import Any

from quant_core.cli import state_path
from quant_core.model import DecisionError
from quant_transport.routes import SourceBlocked

from ._primitives import BridgeError
from .account_model import DIRECTIONS, MARGIN_TYPES, POSITION_MODES
from .manual_journal import (
    EVENT_KINDS,
    EXCHANGE_FILL_VERIFICATIONS,
    LINKAGE_TYPES,
    RULE_ADHERENCE_TAGS,
    ManualTradeJournal,
)

MAX_OUTPUT_BYTES = 8_000_000


class JSONParser(argparse.ArgumentParser):
    """Fail-closed ArgumentParser translating parse errors into BridgeError."""

    def error(self, _message: str) -> None:
        raise BridgeError("INVALID_ARGUMENT")


def _configure_add_parser(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--state")
    sub.add_argument("--decision-db")
    sub.add_argument("--trade-id", required=True)
    sub.add_argument("--event-kind", required=True, choices=sorted(EVENT_KINDS))
    sub.add_argument("--operator-id", required=True)
    sub.add_argument("--operator-event-id", required=True)
    sub.add_argument("--symbol", required=True)
    sub.add_argument("--direction", required=True, choices=sorted(DIRECTIONS))
    sub.add_argument("--reported-venue-ms", required=True, type=int)
    sub.add_argument("--linkage-type", required=True, choices=sorted(LINKAGE_TYPES))
    sub.add_argument("--position-mode", default="UNKNOWN", choices=sorted(POSITION_MODES))
    sub.add_argument("--margin-type", default="UNKNOWN", choices=sorted(MARGIN_TYPES))
    sub.add_argument("--linked-card-id")
    sub.add_argument(
        "--rule-adherence-tag",
        default="UNKNOWN",
        choices=sorted(RULE_ADHERENCE_TAGS),
    )
    sub.add_argument(
        "--exchange-fill-verification",
        default="UNKNOWN",
        choices=sorted(EXCHANGE_FILL_VERIFICATIONS),
    )
    sub.add_argument("--entry-price")
    sub.add_argument("--exit-price")
    sub.add_argument("--quantity-base")
    sub.add_argument("--notional-usdt")
    sub.add_argument("--planned-stop-price")
    sub.add_argument("--planned-tp-price")
    sub.add_argument("--realized-pnl-usdt")
    sub.add_argument("--fees-usdt")
    sub.add_argument("--funding-usdt")
    sub.add_argument("--note", default="")
    sub.add_argument("--tag", action="append", dest="tags", default=[])


def _configure_query_parser(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--state")
    sub.add_argument(
        "--kind",
        required=True,
        choices=("recent", "trade_detail", "by_card", "summary"),
    )
    sub.add_argument("--symbol")
    sub.add_argument("--trade-id")
    sub.add_argument("--card-id")
    sub.add_argument("--linkage-type", choices=sorted(LINKAGE_TYPES))
    sub.add_argument(
        "--evidence-filter",
        default="ALL",
        choices=("GENUINE", "SYNTHETIC", "UNLINKED", "ALL"),
    )
    sub.add_argument("--limit", type=int, default=10)
    sub.add_argument("--before-ms", type=int)
    sub.add_argument("--include-note", action="store_true")


def register_journal_subparsers(
    subparsers: argparse._SubParsersAction[Any],
    *,
    include_short_aliases: bool = False,
) -> None:
    """Register journal subcommands cleanly for standalone use or future cli.py wiring."""
    add_aliases = ("add",) if include_short_aliases else ()
    query_aliases = ("query",) if include_short_aliases else ()

    add_parser = subparsers.add_parser("journal-add", aliases=add_aliases, allow_abbrev=False)
    add_parser.set_defaults(journal_action="add")
    _configure_add_parser(add_parser)

    query_parser = subparsers.add_parser(
        "journal-query", aliases=query_aliases, allow_abbrev=False
    )
    query_parser.set_defaults(journal_action="query")
    _configure_query_parser(query_parser)


def parser() -> JSONParser:
    """Build standalone ArgumentParser for python -m quant_agent_bridge.journal_cli."""
    arg = JSONParser(prog="quant-journal", allow_abbrev=False)
    commands = arg.add_subparsers(dest="command", required=True)
    register_journal_subparsers(commands, include_short_aliases=True)
    return arg


def run_journal_command(args: argparse.Namespace) -> dict[str, Any]:
    """Execute one parsed journal-add or journal-query command."""
    action = getattr(args, "journal_action", None)
    if action is None:
        cmd = getattr(args, "command", None)
        if cmd in {"journal-add", "add"}:
            action = "add"
        elif cmd in {"journal-query", "query"}:
            action = "query"
        else:
            raise BridgeError("INVALID_ARGUMENT")

    state = state_path(args.state)
    decision_db = getattr(args, "decision_db", None)
    journal = ManualTradeJournal(state, decision_db_path=decision_db)

    if action == "add":
        return journal.record_event(
            trade_id=args.trade_id,
            event_kind=args.event_kind,
            operator_id=args.operator_id,
            operator_event_id=args.operator_event_id,
            symbol=args.symbol,
            direction=args.direction,
            reported_venue_ms=args.reported_venue_ms,
            linkage_type=args.linkage_type,
            position_mode=args.position_mode,
            margin_type=args.margin_type,
            linked_card_id=args.linked_card_id,
            rule_adherence_tag=args.rule_adherence_tag,
            exchange_fill_verification=args.exchange_fill_verification,
            entry_price=args.entry_price,
            exit_price=args.exit_price,
            quantity_base=args.quantity_base,
            notional_usdt=args.notional_usdt,
            planned_stop_price=args.planned_stop_price,
            planned_tp_price=args.planned_tp_price,
            realized_pnl_usdt=args.realized_pnl_usdt,
            fees_usdt=args.fees_usdt,
            funding_usdt=args.funding_usdt,
            note=args.note,
            tags=args.tags,
        )

    return journal.query(
        kind=args.kind,
        symbol=args.symbol,
        trade_id=args.trade_id,
        card_id=args.card_id,
        linkage_type=args.linkage_type,
        evidence_filter=args.evidence_filter,
        limit=args.limit,
        before_ms=args.before_ms,
        include_note=args.include_note,
    )


def main(argv: list[str] | None = None) -> int:
    """Fail-closed JSON CLI entrypoint matching quant_agent_bridge.cli semantics."""
    try:
        result = run_journal_command(parser().parse_args(argv))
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
