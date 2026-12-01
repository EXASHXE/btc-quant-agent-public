"""PTY entry point that can only qualify fixture receipts as QA evidence."""

import argparse
import json
import os
from pathlib import Path
import socket
import sys

from quant_core.cli import evaluate, scan_result
from quant_core.collector import ORIGIN_LOOPBACK, collect
from quant_transport.budget import BudgetLedger
from quant_transport.clock import SystemClock
from quant_transport.routes import SourceBlocked
from quant_transport.scope import Scope, confirm_foreground, reject_environment
from quant_transport import transport_v3


def main():
    args = argparse.ArgumentParser()
    args.add_argument("scope")
    args.add_argument("state", type=Path)
    args.add_argument("--loopback-direct-port", type=int)
    args.add_argument("--auth-only", action="store_true")
    parsed = args.parse_args()
    reject_environment()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SourceBlocked("FOREGROUND_TTY_REQUIRED")
    scope = Scope.load(parsed.scope, SystemClock().sample().wall_ms)
    confirmed = confirm_foreground(scope)
    if parsed.auth_only:
        print('{"confirmation":"CONFIRMED"}', flush=True)
        return
    if parsed.loopback_direct_port:
        choices = ["1.1.1.1", "8.8.8.8"]
        peers = []
        original_socket_to = transport_v3.socket_to

        def resolver(deadline):
            assert deadline > 0
            address = choices[len(peers) % len(choices)]
            peers.append(address)
            return address

        def redirect(host, port, deadline):
            assert host == peers[-1] and port == 443
            return original_socket_to("127.0.0.1", parsed.loopback_direct_port, deadline)

        transport_v3.resolve_direct = resolver
        transport_v3.socket_to = redirect
    else:
        peers = []
    ledger = BudgetLedger(parsed.state / "market_evidence.sqlite")
    wire = transport_v3.TransportV3(confirmed)
    publication = collect(ledger, scope, wire, origin=ORIGIN_LOOPBACK)
    cards = evaluate(parsed.state, publication["scan"], origin=ORIGIN_LOOPBACK) if scope.stage == "S3_PLAN_A" else []
    cap = next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
               if line.startswith("CapEff:"))
    print(json.dumps({**scan_result(publication, cards), "simulated_cdn_peers": peers,
                      "euid": os.geteuid(), "cap_eff": cap}), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (SourceBlocked, OSError, ValueError) as exc:
        print(json.dumps({"error": getattr(exc, "code", type(exc).__name__), "detail": str(exc)}), flush=True)
        raise SystemExit(2)
