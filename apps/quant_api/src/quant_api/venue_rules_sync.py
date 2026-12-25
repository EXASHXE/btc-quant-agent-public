"""Read-only CLI to build and seal VENUE_RULES_V1 snapshots from exchangeInfo/leverageBracket.

Supports:
  - Offline fixture ingestion: ``--exchange-info-fixture`` + optional ``--leverage-bracket-fixture``.
  - Explicit public fetch: ``--fetch-public`` (strictly ``GET /fapi/v1/exchangeInfo`` validated via
    ``quant_transport.routes.Request(INSTRUMENTS, {})``; zero private keys or signed calls).

Writes a SHA-256-sealed ``VENUE_RULES_V1`` JSON snapshot and prints a structured diff report
against ``PINNED_PROXY_TERMINAL_FILTERS``.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from quant_core._strict_json import loads_strict_json_object, unique_object_pairs_hook
from quant_core.execution_kernel import (
    PINNED_PROXY_TERMINAL_FILTERS,
    FilterResolutionError,
    TermBasis,
    VenueRulesSnapshot,
    diff_filters_against_baseline,
    parse_exchange_info_fixture,
    parse_leverage_bracket_fixture,
    save_venue_rules_snapshot,
)
from quant_transport.routes import HOST, INSTRUMENTS, Request, parse_symbols

DEFAULT_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return unique_object_pairs_hook(
        pairs,
        error_factory=lambda key: FilterResolutionError(
            f"Duplicate JSON key forbidden in VENUE_RULES_V1: {key!r}"
        ),
    )


def _load_json_file(path: Path) -> Any:
    raw = path.read_text(encoding="utf-8")
    return loads_strict_json_object(
        raw,
        parse_float=str,
        object_pairs_hook=_reject_duplicate_json_keys,
        require_object=False,
    )


def _parse_symbols_arg(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return DEFAULT_SYMBOLS
    parts = [item.strip().upper() for item in raw.split(",") if item.strip()]
    return parse_symbols(parts)


def fetch_public_exchange_info(
    *,
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS,
    timeout_sec: float = 15.0,
    transport: httpx.BaseTransport | None = None,
) -> Mapping[str, Any]:
    """Perform a single unauthenticated public GET /fapi/v1/exchangeInfo request."""
    req = Request(INSTRUMENTS, {})
    req.validate(funding_debit=1, symbols=symbols)
    url = f"https://{HOST}{req.route}"
    with httpx.Client(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        timeout=timeout_sec,
    ) as client:
        resp = client.get(url, headers={"Accept": "application/json"})
        resp.raise_for_status()
        payload = loads_strict_json_object(
            resp.text,
            parse_float=str,
            object_pairs_hook=_reject_duplicate_json_keys,
            require_object=True,
            non_object_error_factory=lambda _: FilterResolutionError(
                "Public /fapi/v1/exchangeInfo response must be a JSON object"
            ),
        )
    return payload


def _resolve_snapshot_ms(exchange_info: Mapping[str, Any], override_ms: int | None) -> int:
    if override_ms is not None:
        return override_ms
    server_time = exchange_info.get("serverTime")
    if type(server_time) is int and 0 < server_time < 2**63:
        return server_time
    return _now_ms()


def build_snapshot_from_payloads(
    exchange_info: Mapping[str, Any],
    *,
    leverage_brackets: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | Mapping[str, Any] | None = None,
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS,
    snapshot_ms: int | None = None,
    source_origin: str = "offline_fixture",
    term_basis: TermBasis = TermBasis.VERIFIED_EXCHANGE_SPEC,
) -> VenueRulesSnapshot:
    resolved_ms = _resolve_snapshot_ms(exchange_info, snapshot_ms)
    symbols_filter = frozenset(symbols)
    filters = parse_exchange_info_fixture(
        exchange_info,
        snapshot_ms=resolved_ms,
        symbols_filter=symbols_filter,
        term_basis=term_basis,
        source_note=f"{source_origin} /fapi/v1/exchangeInfo",
    )
    margin_brackets = {}
    if leverage_brackets is not None:
        margin_brackets = parse_leverage_bracket_fixture(
            leverage_brackets,
            snapshot_ms=resolved_ms,
            symbols_filter=symbols_filter,
            term_basis=term_basis,
            source_note=f"{source_origin} /fapi/v1/leverageBracket",
        )
    return VenueRulesSnapshot(
        snapshot_ms=resolved_ms,
        source_origin=source_origin,
        term_basis=term_basis,
        filters=filters,
        margin_brackets=margin_brackets,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m quant_api.venue_rules_sync",
        description="Build and seal a VENUE_RULES_V1 snapshot (read-only; zero private keys).",
    )
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument(
        "--exchange-info-fixture",
        type=Path,
        help="Offline /fapi/v1/exchangeInfo JSON fixture path.",
    )
    src_group.add_argument(
        "--fetch-public",
        action="store_true",
        help="Fetch public GET /fapi/v1/exchangeInfo from fapi.binance.com (no auth).",
    )
    parser.add_argument(
        "--leverage-bracket-fixture",
        type=Path,
        default=None,
        help="Optional offline /fapi/v1/leverageBracket JSON fixture path.",
    )
    parser.add_argument(
        "--symbols",
        type=str,
        default=",".join(DEFAULT_SYMBOLS),
        help="Comma-separated USD-M symbols (default: BTCUSDT,ETHUSDT,SOLUSDT).",
    )
    parser.add_argument(
        "--snapshot-ms",
        type=int,
        default=None,
        help="Optional explicit UTC epoch ms override.",
    )
    parser.add_argument(
        "--term-basis",
        type=str,
        default=TermBasis.VERIFIED_EXCHANGE_SPEC.value,
        choices=[tb.value for tb in TermBasis],
        help="TermBasis classification for the snapshot.",
    )
    parser.add_argument(
        "--timeout-sec",
        type=float,
        default=15.0,
        help="HTTP timeout in seconds when --fetch-public is used.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Destination path for sealed VENUE_RULES_V1 JSON snapshot.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    symbols = _parse_symbols_arg(args.symbols)
    term_basis = TermBasis(args.term_basis)

    if args.fetch_public:
        exchange_info = fetch_public_exchange_info(
            symbols=symbols,
            timeout_sec=args.timeout_sec,
            transport=transport,
        )
        source_origin = "binance_usdm_public_exchange_info"
    else:
        exchange_info = _load_json_file(args.exchange_info_fixture)
        source_origin = "offline_fixture"

    leverage_brackets = (
        _load_json_file(args.leverage_bracket_fixture)
        if args.leverage_bracket_fixture is not None
        else None
    )

    snapshot = build_snapshot_from_payloads(
        exchange_info,
        leverage_brackets=leverage_brackets,
        symbols=symbols,
        snapshot_ms=args.snapshot_ms,
        source_origin=source_origin,
        term_basis=term_basis,
    )
    sha = save_venue_rules_snapshot(snapshot, args.output)
    diff = diff_filters_against_baseline(snapshot, baseline=PINNED_PROXY_TERMINAL_FILTERS)
    report = {
        "output": str(args.output),
        "schema_version": snapshot.schema_version,
        "snapshot_sha256": sha,
        "source_origin": snapshot.source_origin,
        "symbols": sorted(snapshot.filters),
        "margin_bracket_symbols": sorted(snapshot.margin_brackets),
        "diff_against_baseline": diff,
    }
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
