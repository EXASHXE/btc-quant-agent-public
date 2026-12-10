"""Leaf collection primitives, receipt parsing, and read-only evidence store helpers."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from quant_transport.budget import APP_ID
from quant_transport.clock import TIMING_MODEL, Sample, VenueTime
from quant_transport.http_entity import json_body
from quant_transport.routes import (
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    SYMBOLS,
    Request,
    SourceBlocked,
    is_symbol_rejection,
    require,
)
from quant_transport.sqlite_util import open_readonly_sqlite

from . import normalize as norm
from . import usd_m
from .plan_manifest import CLOSE_GRACE_MS, completed_end, warmup_bars

QA = "SYNTHETIC_QA_ONLY"
GENUINE = "PERSONAL_PUBLIC_MARKET_GENUINE"
ORIGIN_FIXTURE = "OFFLINE_FIXTURE_V2"
ORIGIN_LOOPBACK = "LOOPBACK_HTTPS_QA_V2"
ORIGIN_GENUINE = "PERSONAL_TRANSPORT_V3"
ORIGINS = {ORIGIN_FIXTURE: QA, ORIGIN_LOOPBACK: QA, ORIGIN_GENUINE: GENUINE}
PUBLICATION = "PERSONAL_PUBLIC_MARKET_CAUSAL_V1"


@dataclass(frozen=True)
class Receipt:
    seq: int
    request: Request
    sent: Sample
    received: Sample
    body: object
    body_sha: str
    tls: dict | None
    weight: int
    status: int = 200
    raw: bytes | None = None

    def ref(self):
        return {
            "receipt_id": self.seq,
            "request": self.request.data(),
            "sent": asdict(self.sent),
            "received": asdict(self.received),
            "raw_sha256": self.body_sha,
            "tls": self.tls,
            "weight": self.weight,
        }


def bracket(receipt):
    require(type(receipt.body) is dict, "TIME_SCHEMA")
    return VenueTime.bracket(receipt.sent, receipt.received, receipt.body.get("serverTime"), TIMING_MODEL)


def kline_receipts(receipts):
    frames = {}
    for row in receipts:
        if row.request.route == KLINES:
            params = row.request.params
            frames.setdefault((params["symbol"], params["interval"]), []).append(row)
    return frames


def frame_candles(symbol, frame, cutoff, klines, reused, *, warmup_frames=None):
    selected = dict(reused.get((symbol, frame), {}))
    for receipt in klines.get((symbol, frame), ()):
        for candle, row_sha in norm.candles(receipt.request, receipt.body):
            require(candle.open_ms not in selected, "DUPLICATE_COLLECTION_BAR")
            selected[candle.open_ms] = (candle, row_sha, receipt)
    width = INTERVALS[frame]
    end = completed_end(frame, cutoff)
    count = warmup_bars(frame, warmup_frames)
    expected = range(end - count * width, end, width)
    require(len(selected) == count and all(opened in selected for opened in expected), "KLINE_FINALITY")
    return tuple(selected[opened] for opened in expected)


def _build_symbol(symbol, index, klines, reused, instrument, projected_receipts, cutoff, eval_ms, warmup_frames):
    bars = {}
    for frame in INTERVALS:
        parsed = frame_candles(symbol, frame, cutoff, klines, reused, warmup_frames=warmup_frames)
        require(
            0 <= eval_ms - parsed[-1][0].end_ms_exclusive <= INTERVALS[frame] + CLOSE_GRACE_MS,
            "STALE_CANDLE_WINDOW",
            frame,
        )
        bars[frame] = tuple((candle, row_sha) for candle, row_sha, _ in parsed)
    context = {}
    for name, route in norm.OBSERVATIONS.items():
        row = instrument if route == INSTRUMENTS else index[route, symbol]
        projected = projected_receipts[row.seq]
        context[name] = norm.validated_context(name, row, symbol, projected, eval_ms)
    norm.coherent(context)
    return bars, context


def build_markets(
    receipts,
    first,
    closing,
    visible,
    symbols=SYMBOLS,
    *,
    errors=None,
    reused=None,
    warmup_frames=None,
):
    """Rebuild all Decimal inputs from receipts and the two time witnesses."""
    resolution = first.reconcile(closing, TIMING_MODEL)
    published = resolution.projected(visible, TIMING_MODEL)
    published.check_width(TIMING_MODEL)
    eval_ms = published.upper_ms
    cutoff = first.lower_ms
    index = {
        (r.request.route, r.request.params.get("symbol")): r
        for r in receipts[1:-1]
        if r.request.route != KLINES
    }
    klines = kline_receipts(receipts)
    projected_receipts = {
        row.seq: resolution.projected(row.received, TIMING_MODEL) for row in receipts[1:-1]
    }
    for projected in projected_receipts.values():
        projected.check_width(TIMING_MODEL)
    out = {}
    for symbol in symbols:
        try:
            out[symbol] = _build_symbol(
                symbol,
                index,
                klines,
                reused or {},
                receipts[1],
                projected_receipts,
                cutoff,
                eval_ms,
                warmup_frames,
            )
        except SourceBlocked as exc:
            if errors is None:
                raise
            errors[symbol] = exc.code
    require(out, "NO_QUALIFIED_SYMBOLS")
    return cutoff, eval_ms, out


def initial_limits(receipt):
    for row in usd_m.rows(usd_m.obj(receipt.body).get("symbols")):
        usd_m.obj(row)
    return norm.venue_limits(receipt.body)


def receipt_body(raw, request, status=200):
    if is_symbol_rejection(status, request):
        return None
    try:
        return json_body(raw)
    except SourceBlocked:
        if "symbol" not in request.params:
            raise
        return None


@contextmanager
def read_store(path: Path | str):
    with open_readonly_sqlite(
        path,
        app_id=APP_ID,
        row_factory=sqlite3.Row,
        begin=True,
        error_cls=SourceBlocked,
        error_code="LEDGER_SCHEMA",
    ) as db:
        yield db


def publication_row(db, scan, as_of_ms):
    where = ["r.state='COMPLETE'"]
    args = []
    if scan is not None:
        where.append("p.scan=?")
        args.append(scan)
    if as_of_ms is not None:
        where.append("p.visible_ms<=?")
        args.append(as_of_ms)
    return db.execute(
        "SELECT p.*,r.run_id,r.scope_sha,r.scope,r.origin,r.stage,r.started_ms FROM publications p "
        "JOIN runs r ON r.id=p.scan WHERE "
        + " AND ".join(where)
        + " ORDER BY p.visible_ms DESC,p.scan DESC LIMIT 1",
        args,
    ).fetchone()
