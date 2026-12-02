"""Bounded finalized-window planning, independent of transport and strategy."""

from dataclasses import dataclass
import sqlite3

from quant_transport.routes import INTERVALS, Request, SourceBlocked

from .rolling_cache import RETENTION_OPENS, CacheError

from .plan_manifest import CLOSE_GRACE_MS as CLOSE_GRACE_MS
from .plan_manifest import WARM_BARS as WARM_BARS
from .plan_manifest import kline_request
from .plan_manifest import completed_end as completed_end
from .plan_manifest import windows as windows

MAX_REPAIR_BARS = 4
FULL_FALLBACK = "FULL_FALLBACK"
GAP_REPAIR = "GAP_REPAIR"
INCREMENTAL = "INCREMENTAL"
CACHE_MODES = (FULL_FALLBACK, GAP_REPAIR, INCREMENTAL)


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

    def frame(self, symbol, frame, start, end, cutoff, *, prior_opens=()):
        fallback = (kline_request(symbol, frame, start, end),)
        watermark = freshness = None
        try:
            width = INTERVALS[frame]
            count = min((end - start) // width, RETENTION_OPENS[frame])
            watermark, rows = self.snapshot.collection_rows(
                symbol, frame, end_ms=end, count=count, as_of_ms=cutoff,
            )
            if watermark is not None and watermark <= end and watermark % width == 0:
                freshness = end - watermark
                if rows and freshness <= MAX_REPAIR_BARS * width:
                    reuse_opens = {row[0].open_ms for row in rows}.union(prior_opens)
                    mode, requests = plan_missing(symbol, frame, start, end, reuse_opens)
                    return FramePlan(mode, requests, rows, watermark, freshness)
        except (CacheError, SourceBlocked, OSError, sqlite3.Error, ValueError):
            pass
        return FramePlan(FULL_FALLBACK, fallback, (), watermark, freshness)
