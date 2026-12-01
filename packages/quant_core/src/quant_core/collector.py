"""Sequential two-tier collection and durable causal publication."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import time

from quant_transport.clock import TIMING_MODEL, Sample, VenueTime, check_elapsed
from quant_transport.http_entity import json_body
from quant_transport.routes import (
    DEPTH, FUNDING, FUNDING_LIMIT, FUNDING_WINDOW_MS, INSTRUMENTS, INTERVALS, KLINES,
    OI_HISTORY, OI_LIMIT, OI_PERIOD_MS, Request, SYMBOLS, TIME, SourceBlocked, require,
)

from . import normalize as norm

QA = "SYNTHETIC_QA_ONLY"
GENUINE = "PERSONAL_PUBLIC_MARKET_GENUINE"
ORIGIN_FIXTURE = "OFFLINE_FIXTURE_V2"
ORIGIN_LOOPBACK = "LOOPBACK_HTTPS_QA_V2"
ORIGIN_GENUINE = "PERSONAL_TRANSPORT_V3"
ORIGINS = {ORIGIN_FIXTURE: QA, ORIGIN_LOOPBACK: QA, ORIGIN_GENUINE: GENUINE}
WARM_BARS = 32
CLOSE_GRACE_MS = 2000
CANARY = (Request(TIME, {}), Request(INSTRUMENTS, {}))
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

    def ref(self):
        return {"receipt_id": self.seq, "request": self.request.data(), "sent": asdict(self.sent),
                "received": asdict(self.received), "raw_sha256": self.body_sha, "tls": self.tls, "weight": self.weight}


def completed_end(frame, cutoff):
    width = INTERVALS[frame]
    return ((cutoff - CLOSE_GRACE_MS) // width) * width


def observation_request(name, symbol, cutoff):
    route = norm.OBSERVATIONS[name]
    params = {"symbol": symbol}
    if route == FUNDING:
        params.update(limit=FUNDING_LIMIT, startTime=cutoff - FUNDING_WINDOW_MS, endTime=cutoff)
    if route == OI_HISTORY:
        params.update(period="5m", limit=OI_LIMIT, startTime=cutoff - OI_LIMIT * OI_PERIOD_MS, endTime=cutoff)
    if route == DEPTH:
        params["limit"] = 5
    return Request(route, params)


def plan_a(cutoff):
    for symbol in SYMBOLS:
        for frame, width in INTERVALS.items():
            end = completed_end(frame, cutoff)
            yield Request(KLINES, {"symbol": symbol, "interval": frame, "limit": WARM_BARS,
                                   "startTime": end - WARM_BARS * width, "endTime": end - width})
    for name in ("funding", "oi_history", "ticker", "oi", *norm.FAST):
        for symbol in SYMBOLS:
            yield observation_request(name, symbol, cutoff)
    yield Request(TIME, {})


def bracket(receipt):
    require(type(receipt.body) is dict, "TIME_SCHEMA")
    return VenueTime.bracket(receipt.sent, receipt.received, receipt.body.get("serverTime"), TIMING_MODEL)


def build_markets(receipts, first, closing, visible):
    """Rebuild all Decimal inputs from receipts and the two time witnesses."""
    resolution = first.reconcile(closing, TIMING_MODEL)
    published = resolution.projected(visible, TIMING_MODEL)
    published.check_width(TIMING_MODEL)
    eval_ms = published.upper_ms
    cutoff = first.lower_ms
    index = {(r.request.route, r.request.params.get("symbol"), r.request.params.get("interval")): r
             for r in receipts[1:-1]}
    out = {}
    for symbol in SYMBOLS:
        bars = {}
        for frame in INTERVALS:
            row = index[KLINES, symbol, frame]
            parsed = norm.candles(row.request, row.body)
            require(len(parsed) == WARM_BARS and parsed[-1][0].end_ms_exclusive == completed_end(frame, cutoff),
                    "KLINE_FINALITY")
            require(0 <= eval_ms - parsed[-1][0].end_ms_exclusive <= INTERVALS[frame] + CLOSE_GRACE_MS,
                    "STALE_CANDLE_WINDOW", frame)
            bars[frame] = parsed
        context = {}
        for name, route in norm.OBSERVATIONS.items():
            row = receipts[1] if route == INSTRUMENTS else index[route, symbol, None]
            projected = resolution.projected(row.received, TIMING_MODEL)
            projected.check_width(TIMING_MODEL)
            context[name] = norm.validated_context(name, row, symbol, projected, eval_ms)
        norm.coherent(context)
        out[symbol] = (bars, context)
    return cutoff, eval_ms, out


def initial_limits(receipt):
    for symbol in SYMBOLS:
        norm.observation(receipt.request, receipt.body, symbol)
    return norm.venue_limits(receipt.body)


def collect(ledger, scope, transport, *, origin):
    try:
        return _collect(ledger, scope, transport, origin=origin)
    finally:
        close = getattr(transport, "close", None)
        if close is not None:
            close()


def _collect(ledger, scope, transport, *, origin):
    require(origin in ORIGINS, "INVALID_ORIGIN")
    clock = ledger.clock
    stage = scope.stage
    planned = CANARY if stage == "S2_CANARY" else (*CANARY, *plan_a(1_735_689_720_000))
    weight = sum(r.validate(scope.funding.assumed_debit_d)[0] for r in planned)
    require(len(planned) <= scope.budget.max_requests and weight <= scope.budget.max_weight, "PLAN_EXCEEDS_SCOPE")
    scan = ledger.claim(scope, origin)
    begin = clock.sample()
    deadline = time.monotonic() + TIMING_MODEL.scan_timeout_ms / 1000

    def obtain(request):
        sent = clock.sample()
        check_elapsed(begin, sent, TIMING_MODEL)
        require(time.monotonic() < deadline and sent.mono_ms - begin.mono_ms < TIMING_MODEL.scan_timeout_ms,
                "SCAN_DEADLINE")
        spend = ledger.reserve(scan, scope, request)
        reply = transport.send(spend, deadline)
        received = clock.sample()
        # Commit stop/cooldown and raw evidence before any downstream parse can fail.
        ledger.receive(spend, reply, received)
        check_elapsed(sent, received, TIMING_MODEL)
        request_ms = (TIMING_MODEL.exchange_info_timeout_ms if request.route == INSTRUMENTS
                      else TIMING_MODEL.request_timeout_ms)
        require(received.mono_ms - sent.mono_ms <= request_ms
                and received.mono_ms - begin.mono_ms <= TIMING_MODEL.scan_timeout_ms, "REQUEST_TIMING_MODEL")
        return Receipt(spend.seq, request, sent, received, json_body(reply.body),
                       sha256(reply.body).hexdigest(), reply.tls, spend.weight)

    try:
        first_receipt = obtain(CANARY[0])
        first = bracket(first_receipt)
        instruments = obtain(CANARY[1])
        limits = initial_limits(instruments)
        ledger.update_venue_limits(limits)
        receipts = [first_receipt, instruments]
        if stage == "S3_PLAN_A":
            receipts.extend(obtain(request) for request in plan_a(first.lower_ms))
        stamp = clock.sample()
        check_elapsed(receipts[-1].received, stamp, TIMING_MODEL)
        require(stamp.mono_ms - begin.mono_ms <= TIMING_MODEL.scan_timeout_ms, "SCAN_DEADLINE")
        closing = bracket(receipts[-1]) if stage == "S3_PLAN_A" else None
        if closing:
            cutoff, effective, markets = build_markets(receipts, first, closing, stamp)
            fast_ages = {s: {f: contexts[f]["age_ms"] for f in norm.FAST} for s, (_, contexts) in markets.items()}
        else:
            cutoff, effective = first.lower_ms, first.projected(stamp, TIMING_MODEL).upper_ms
            fast_ages = {}
        payload = {
            "schema": PUBLICATION, "evidence_class": "PERSONAL_PUBLIC_MARKET", "scan": scan, "scope_sha256": scope.sha256,
            "run_id": scope.run_id, "stage": stage, "origin": origin, "lane": ORIGINS[origin],
            "bar_cutoff_ms": cutoff, "observed_before_publish": asdict(stamp), "as_of_ms": effective,
            "receipts": [receipt.ref() for receipt in receipts], "attempts": len(receipts),
            "total_weight": weight, "fast_age_ms": fast_ages, "retry": TIMING_MODEL.retry,
        }
        durable = ledger.stage_publication(scan, payload)
        check_elapsed(stamp, durable, TIMING_MODEL)
        require(durable.mono_ms - begin.mono_ms <= TIMING_MODEL.scan_timeout_ms, "SCAN_DEADLINE")
        if closing:
            _, visible, markets = build_markets(receipts, first, closing, durable)
            ages = {s: {name: context[name]["age_ms"] for name in norm.FAST}
                    for s, (_, context) in markets.items()}
        else:
            visible = first.projected(durable, TIMING_MODEL).upper_ms
            ages = {}
        ledger.expose_publication(scan, visible, durable)
        return {**payload, "as_of_ms": visible, "fast_age_ms": ages,
                "scan_elapsed_ms": durable.mono_ms - begin.mono_ms}
    except Exception as exc:
        ledger.fail(scan, exc.code if isinstance(exc, SourceBlocked) else type(exc).__name__)
        raise
