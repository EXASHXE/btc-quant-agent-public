"""Sequential two-tier collection and durable causal publication."""

import sqlite3
import time
from dataclasses import asdict
from hashlib import sha256

from quant_transport.clock import TIMING_MODEL, check_elapsed
from quant_transport.routes import (
    INSTRUMENTS,
    OI_HISTORY,
    SYMBOLS,
    SourceBlocked,
    require,
)

from . import normalize as norm
from .collection_primitives import (
    GENUINE,  # noqa: F401 - public re-export
    ORIGIN_FIXTURE,  # noqa: F401 - public re-export
    ORIGIN_GENUINE,  # noqa: F401 - public re-export
    ORIGIN_LOOPBACK,  # noqa: F401 - public re-export
    ORIGINS,
    PUBLICATION,
    QA,  # noqa: F401 - public re-export
    Receipt,
    bracket,
    build_markets,
    frame_candles,  # noqa: F401 - public re-export
    initial_limits,
    kline_receipts,  # noqa: F401 - public re-export
    read_store,
    receipt_body,
)
from .plan_manifest import CANARY as CANARY
from .plan_manifest import (
    RESEARCH_WARMUP_BARS,
    WARM_BARS,  # noqa: F401 - public re-export
    NominalPlanManifestV1,
    parse_warmup_frames,
)
from .plan_manifest import completed_end as completed_end  # noqa: PLC0414 - established collection API
from .plan_manifest import kline_request as kline_request
from .plan_manifest import observation_plan as observation_plan
from .plan_manifest import observation_request as observation_request
from .plan_manifest import plan_a as plan_a
from .plan_manifest import windows as windows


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
            from .admission import CausalAdapter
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
