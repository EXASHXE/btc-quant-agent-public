"""Sequential two-tier collection and durable causal publication."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import sqlite3
import time

from quant_transport.clock import TIMING_MODEL, Sample, VenueTime, check_elapsed
from quant_transport.http_entity import json_body
from quant_transport.routes import (
    INSTRUMENTS, INTERVALS, KLINES, OI_HISTORY, Request, SYMBOLS, SourceBlocked, is_symbol_rejection, require,
)

from . import normalize as norm
from .plan_manifest import (
    CLOSE_GRACE_MS, RESEARCH_WARMUP_BARS, NominalPlanManifestV1, completed_end,
    parse_warmup_frames, warmup_bars,
)
from .plan_manifest import CANARY as CANARY
from .plan_manifest import WARM_BARS as WARM_BARS
from .plan_manifest import kline_request as kline_request
from .plan_manifest import observation_plan as observation_plan
from .plan_manifest import observation_request as observation_request
from .plan_manifest import plan_a as plan_a
from .plan_manifest import windows as windows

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
        return {"receipt_id": self.seq, "request": self.request.data(), "sent": asdict(self.sent),
                "received": asdict(self.received), "raw_sha256": self.body_sha, "tls": self.tls, "weight": self.weight}


def bracket(receipt):
    require(type(receipt.body) is dict, "TIME_SCHEMA")
    return VenueTime.bracket(receipt.sent, receipt.received, receipt.body.get("serverTime"), TIMING_MODEL)


def build_markets(receipts, first, closing, visible, symbols=SYMBOLS, *, errors=None, reused=None,
                  warmup_frames=None):
    """Rebuild all Decimal inputs from receipts and the two time witnesses."""
    resolution = first.reconcile(closing, TIMING_MODEL)
    published = resolution.projected(visible, TIMING_MODEL)
    published.check_width(TIMING_MODEL)
    eval_ms = published.upper_ms
    cutoff = first.lower_ms
    index = {(r.request.route, r.request.params.get("symbol")): r
             for r in receipts[1:-1] if r.request.route != KLINES}
    klines = kline_receipts(receipts)
    # Clock projection is global. A malformed symbol response must never hide
    # an uncertain clock for the rest of the publication.
    projected_receipts = {row.seq: resolution.projected(row.received, TIMING_MODEL)
                          for row in receipts[1:-1]}
    for projected in projected_receipts.values():
        projected.check_width(TIMING_MODEL)
    out = {}
    for symbol in symbols:
        try:
            out[symbol] = _build_symbol(
                symbol, index, klines, reused or {}, receipts[1], projected_receipts, cutoff, eval_ms,
                warmup_frames,
            )
        except SourceBlocked as exc:
            if errors is None:
                raise
            errors[symbol] = exc.code
    require(out, "NO_QUALIFIED_SYMBOLS")
    return cutoff, eval_ms, out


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
        require(0 <= eval_ms - parsed[-1][0].end_ms_exclusive <= INTERVALS[frame] + CLOSE_GRACE_MS,
                "STALE_CANDLE_WINDOW", frame)
        bars[frame] = tuple((candle, row_sha) for candle, row_sha, _ in parsed)
    context = {}
    for name, route in norm.OBSERVATIONS.items():
        row = instrument if route == INSTRUMENTS else index[route, symbol]
        projected = projected_receipts[row.seq]
        context[name] = norm.validated_context(name, row, symbol, projected, eval_ms)
    norm.coherent(context)
    return bars, context


def initial_limits(receipt):
    from . import usd_m

    # The common exchangeInfo structure and venue limits are mandatory.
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


def collect(ledger, scope, transport, *, origin, cache=None, oi_policy=None, warmup_frames=None):
    try:
        return _collect(ledger, scope, transport, origin=origin, cache=cache, oi_policy=oi_policy,
                        warmup_frames=parse_warmup_frames(warmup_frames))
    finally:
        close = getattr(transport, "close", None)
        if close is not None:
            close()


def _collect(ledger, scope, transport, *, origin, cache, oi_policy, warmup_frames):
    require(origin in ORIGINS, "INVALID_ORIGIN")
    clock = ledger.clock
    stage = scope.stage
    symbols = scope.symbols
    nominal = NominalPlanManifestV1.for_scope(scope, warmup_frames=warmup_frames)
    require(len(nominal.requests) <= scope.budget.max_requests and nominal.total_weight <= scope.budget.max_weight,
            "PLAN_EXCEEDS_SCOPE")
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
        return Receipt(spend.seq, request, sent, received, receipt_body(reply.body, request, reply.status),
                       sha256(reply.body).hexdigest(), reply.tls, spend.weight, reply.status,
                       reply.body if request.route == OI_HISTORY else None)

    breaker = None
    manifest = result = None
    reused = {}
    try:
        start_scan = getattr(transport, "begin_scan", None)
        if start_scan is not None:
            breaker = start_scan(ledger)
        first_receipt = obtain(CANARY[0])
        first = bracket(first_receipt)
        instruments = obtain(CANARY[1])
        limits = initial_limits(instruments)
        if stage == "S2_CANARY":
            for symbol in symbols:
                norm.observation(instruments.request, instruments.body, symbol)
        ledger.update_venue_limits(limits)
        receipts = [first_receipt, instruments]
        if stage == "S3_PLAN_A":
            requests = plan_a(first.lower_ms, symbols, warmup_frames=warmup_frames)
            if cache is not None:
                from .admission import prepare_collection

                requests, manifest, reused = prepare_collection(
                    ledger.path, cache, scan, first.lower_ms, symbols, origin, warmup_frames=warmup_frames,
                )
                ledger.record_collection_plan(scan, manifest["mode"])
            receipts.extend(obtain(request) for request in requests)
        stamp = clock.sample()
        check_elapsed(receipts[-1].received, stamp, TIMING_MODEL)
        require(stamp.mono_ms - begin.mono_ms <= TIMING_MODEL.scan_timeout_ms, "SCAN_DEADLINE")
        closing = bracket(receipts[-1]) if stage == "S3_PLAN_A" else None
        errors = {}
        if closing:
            cutoff, effective, markets = build_markets(
                receipts, first, closing, stamp, symbols, errors=errors, reused=reused,
                warmup_frames=warmup_frames,
            )
            fast_ages = {s: {f: contexts[f]["age_ms"] for f in norm.FAST} for s, (_, contexts) in markets.items()}
        else:
            cutoff, effective = first.lower_ms, first.projected(stamp, TIMING_MODEL).upper_ms
            fast_ages = {}
        payload = {
            "schema": PUBLICATION, "evidence_class": "PERSONAL_PUBLIC_MARKET", "scan": scan, "scope_sha256": scope.sha256,
            "run_id": scope.run_id, "stage": stage, "origin": origin, "lane": ORIGINS[origin],
            "bar_cutoff_ms": cutoff, "observed_before_publish": asdict(stamp), "as_of_ms": effective,
            "receipts": [receipt.ref() for receipt in receipts], "attempts": len(receipts),
            "total_weight": sum(row.weight for row in receipts), "fast_age_ms": fast_ages, "retry": TIMING_MODEL.retry,
        }
        if manifest is not None:
            payload["collection"] = manifest
        if closing:
            if warmup_frames is None:
                payload["kline_warmup_bars"] = dict(RESEARCH_WARMUP_BARS)
            elif warmup_frames:
                payload["kline_warmup_frames"] = list(warmup_frames)
        if symbols != SYMBOLS:
            payload["symbols"] = list(symbols)
        if errors:
            payload["symbol_errors"] = errors
        if closing and oi_policy is not None:
            from .admission import CausalAdapter, read_store
            from .oi_publication import project_publication

            try:
                with read_store(ledger.path) as db:
                    projected = project_publication(
                        db, CausalAdapter(ledger.path, lineage_origin=origin), scan=scan, origin=origin,
                        first=first, closing=closing, receipts=receipts,
                        stamp=stamp, cutoff=cutoff, visible=effective, markets=markets, trust=oi_policy,
                    )
            except (ValueError, KeyError, TypeError, sqlite3.Error, OSError):
                # A certification failure cannot suppress the legacy publication.
                pass
            else:
                payload["certified_oi"] = {"policy_sha256": oi_policy.sha256, "symbols": projected}
        durable = ledger.stage_publication(scan, payload)
        check_elapsed(stamp, durable, TIMING_MODEL)
        require(durable.mono_ms - begin.mono_ms <= TIMING_MODEL.scan_timeout_ms, "SCAN_DEADLINE")
        final_errors = {}
        if closing:
            _, visible, markets = build_markets(
                receipts, first, closing, durable, symbols, errors=final_errors, reused=reused,
                warmup_frames=warmup_frames,
            )
            ages = {s: {name: context[name]["age_ms"] for name in norm.FAST}
                    for s, (_, context) in markets.items()}
        else:
            visible = first.projected(durable, TIMING_MODEL).upper_ms
            ages = {}
        ledger.expose_publication(scan, visible, durable)
        result = {**payload, "as_of_ms": visible, "fast_age_ms": ages,
                  "scan_elapsed_ms": durable.mono_ms - begin.mono_ms}
        if final_errors:
            result["symbol_errors"] = final_errors
        return result
    except Exception as exc:
        ledger.fail(scan, exc.code if isinstance(exc, SourceBlocked) else type(exc).__name__)
        raise
    finally:
        if breaker is not None:
            state = transport.end_scan(ledger, breaker)
            if result is not None:
                result["proxy_breaker_state"] = state
