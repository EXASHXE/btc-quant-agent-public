"""Minimal, publication-bound public multi-frame OHLC projection for the Sandbox."""

import json
from decimal import Decimal
from pathlib import Path

from quant_core.model import Bar, digest

from .market_summary_view import HISTORY_FRAME_MS, project_closed_price_history

NAME = "public_history_4h.json"


def make_projection(card, market, *, frame="4h"):
    if frame not in HISTORY_FRAME_MS:
        return None
    receipt = card["evaluation_receipt"]
    cutoff, published = receipt["bar_cutoff_venue_ms"], receipt["source_published_venue_ms"]
    if (market.source.get("source_publication_sha256") != receipt["source_publication_sha256"]
            or market.cutoff_ms != cutoff or market.evaluated_ms != published):
        return None
    bars = tuple(b for b in market.bars.get(frame, ()) if b.end_ms <= cutoff)[-32:]
    if project_closed_price_history(bars, cutoff_ms=cutoff, published_ms=published, max_bars=32, frame=frame) is None:
        return None
    data = {
        "card_id": card["card_id"], "symbol": card["symbol"],
        "publication": receipt["source_publication_sha256"],
        "scan": receipt["source_scan_id"], "cutoff": cutoff, "published": published,
        "rows": [{
            "open_ms": b.open_ms, "end_ms": b.end_ms,
            **{k: str(getattr(b, k)) for k in ("open", "high", "low", "close", "volume")},
            "available_ms": b.source["source_available_venue_ms"],
            "finality": b.source["finality"],
        } for b in bars],
    }
    if frame != "4h":
        data["frame"] = frame
    return {"data": data, "sha256": digest(data)}


def read_projected_bars(path, card, *, frame="4h"):
    if frame not in HISTORY_FRAME_MS:
        return ()
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 262144:
            return ()
        entry = json.loads(path.read_text())[card["symbol"]]
        if frame != "4h":
            entry = entry["frames"][frame]
        data = entry["data"]
        r = card["evaluation_receipt"]
        if (data.get("frame", "4h") != frame or entry["sha256"] != digest(data)
                or (data["card_id"], data["symbol"], data["publication"], data["scan"],
                    data["cutoff"], data["published"]) !=
                (card["card_id"], card["symbol"], r["source_publication_sha256"],
                 r["source_scan_id"], r["bar_cutoff_venue_ms"], r["source_published_venue_ms"])
                or not 6 <= len(data["rows"]) <= 32):
            return ()
        bars = tuple(Bar(
            x["open_ms"], x["end_ms"], *(Decimal(x[k]) for k in ("open", "high", "low", "close", "volume")),
            {"source_available_venue_ms": x["available_ms"], "finality": x["finality"]},
        ) for x in data["rows"])
        if any(b.end_ms > data["cutoff"] for b in bars):
            return ()
        return bars if project_closed_price_history(
            bars, cutoff_ms=data["cutoff"], published_ms=data["published"], max_bars=32, frame=frame) else ()
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return ()


def read_bound_history(state, card, *, frame="4h"):
    """Read an already-published causal series for the exact card, never fetch."""
    import sqlite3

    from quant_core.admission import CausalAdapter
    from quant_core.radar_runtime import radar_state_path

    if frame not in HISTORY_FRAME_MS:
        return None
    try:
        r = card["evaluation_receipt"]
        for path in (Path(state) / "market_evidence.sqlite",
                     radar_state_path(Path(state)) / "market_evidence.sqlite"):
            if not path.is_file():
                continue
            market = CausalAdapter(path).read(card["symbol"], scan=r["source_scan_id"])
            if (market.source.get("source_publication_sha256") != r["source_publication_sha256"]
                    or market.cutoff_ms != r["bar_cutoff_venue_ms"]
                    or market.evaluated_ms != r["source_published_venue_ms"]):
                continue
            return project_closed_price_history(
                market.bars.get(frame, ()), cutoff_ms=market.cutoff_ms,
                published_ms=market.evaluated_ms, max_bars=32, frame=frame)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error):
        return None
    return None
