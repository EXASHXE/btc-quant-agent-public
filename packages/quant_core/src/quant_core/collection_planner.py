"""Bounded finalized-window planning, independent of transport and strategy."""

from dataclasses import dataclass
import sqlite3

from quant_transport.routes import INTERVALS, KLINES, Request, SourceBlocked

from .rolling_cache import CacheError

WARM_BARS = 32
CLOSE_GRACE_MS = 2000
MAX_REPAIR_BARS = 4
FULL_FALLBACK = "FULL_FALLBACK"
GAP_REPAIR = "GAP_REPAIR"
INCREMENTAL = "INCREMENTAL"
CACHE_MODES = (FULL_FALLBACK, GAP_REPAIR, INCREMENTAL)


def completed_end(frame, cutoff):
    width = INTERVALS[frame]
    return ((cutoff - CLOSE_GRACE_MS) // width) * width


def kline_request(symbol, frame, start, end):
    width = INTERVALS[frame]
    return Request(KLINES, {
        "symbol": symbol, "interval": frame, "limit": (end - start) // width,
        "startTime": start, "endTime": end - width,
    })


def windows(cutoff, symbols):
    for symbol in symbols:
        for frame, width in INTERVALS.items():
            end = completed_end(frame, cutoff)
            yield symbol, frame, end - WARM_BARS * width, end


@dataclass(frozen=True, slots=True)
class FramePlan:
    mode: str
    requests: tuple[Request, ...]
    cached: tuple
    watermark_ms: int | None
    freshness_ms: int | None


def plan_missing(symbol, frame, start, end, reuse_opens):
    """Replay the exact minimal request spans from the durable reuse manifest."""
    width = INTERVALS[frame]
    missing = [opened for opened in range(start, end, width) if opened not in reuse_opens]
    ranges = []
    for opened in missing:
        if ranges and ranges[-1][1] == opened:
            ranges[-1] = (ranges[-1][0], opened + width)
        else:
            ranges.append((opened, opened + width))
    requests = tuple(kline_request(symbol, frame, lo, hi) for lo, hi in ranges)
    if not reuse_opens:
        return FULL_FALLBACK, requests
    if len(missing) > MAX_REPAIR_BARS:
        raise ValueError("COLLECTION_REPAIR_LIMIT")
    return (GAP_REPAIR if missing and missing[0] < max(reuse_opens) else INCREMENTAL), requests


class CollectionPlanner:
    def __init__(self, snapshot):
        self.snapshot = snapshot

    def frame(self, symbol, frame, start, end, cutoff):
        fallback = (kline_request(symbol, frame, start, end),)
        watermark = freshness = None
        try:
            width = INTERVALS[frame]
            watermark, rows = self.snapshot.collection_rows(
                symbol, frame, end_ms=end, count=WARM_BARS, as_of_ms=cutoff,
            )
            if watermark is not None and watermark <= end and watermark % width == 0:
                freshness = end - watermark
                if rows and freshness <= MAX_REPAIR_BARS * width:
                    mode, requests = plan_missing(symbol, frame, start, end, {row[0].open_ms for row in rows})
                    return FramePlan(mode, requests, rows, watermark, freshness)
        except (CacheError, SourceBlocked, OSError, sqlite3.Error, ValueError):
            pass
        return FramePlan(FULL_FALLBACK, fallback, (), watermark, freshness)
