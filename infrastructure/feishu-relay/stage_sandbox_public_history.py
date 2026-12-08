#!/usr/bin/env python3
"""Stage only closed public OHLC bound to the existing Sandbox market snapshot."""
import argparse
import json
import os
from pathlib import Path

from quant_agent_bridge.cli import product_facade
from quant_agent_bridge.public_history import NAME, make_projection, read_projected_bars
from quant_core.admission import CausalAdapter


def stage(snapshot, evidence):
    snapshot = Path(snapshot)
    if not snapshot.is_dir() or snapshot.is_symlink():
        raise ValueError("invalid snapshot")
    target = snapshot / NAME
    adapter = CausalAdapter(Path(evidence))
    projected = {}
    cards = product_facade(snapshot).latest_cards()
    for card in cards:
        try:
            market = adapter.read(card["symbol"], scan=card["evaluation_receipt"]["source_scan_id"])
            value = make_projection(card, market)
            if value is not None:
                value["frames"] = {frame: entry for frame in ("1h", "15m")
                                   if (entry := make_projection(card, market, frame=frame)) is not None}
        except (OSError, ValueError, KeyError):
            value = None
        if value is not None:
            projected[card["symbol"]] = value
    if not projected:
        raise ValueError("no publication-bound public history")
    temp = target.with_suffix(".new")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(projected, f, sort_keys=True, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        for card in cards:
            if card["symbol"] in projected:
                for frame in ("4h", *projected[card["symbol"]]["frames"]):
                    if not read_projected_bars(temp, card, frame=frame):
                        raise ValueError("projection verification failed")
        os.replace(temp, target)
    finally:
        if temp.exists():
            temp.unlink()
    return {symbol: {"4h": len(entry["data"]["rows"]), **{
        frame: len(value["data"]["rows"]) for frame, value in entry["frames"].items()
    }} for symbol, entry in projected.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(stage(args.snapshot, args.evidence), sort_keys=True))
