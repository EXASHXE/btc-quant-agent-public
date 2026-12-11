"""Project already-journaled Plan A receipts into immutable OI publication seals."""

import json
import sqlite3
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path

from quant_transport.clock import TIMING_MODEL, Sample, check_elapsed
from quant_transport.routes import OI_HISTORY, SourceBlocked

from .certified_oi import (
    DIAGNOSTICS,
    PROVENANCE,
    STEP,
    UNIT,
    VISIBILITY,
    WINDOW,
    CertifiedOiSeriesV1,
    OiCertificationPolicy,
    canonical_sha256,
    check,
    decimal_text,
    grid,
    normalized,
    route,
    verify_unit,
    wire_rows,
)
from .collection_primitives import ORIGINS, publication_row, read_store
from .market_context.contracts import SYMBOL_BASE_ASSET
from .plan_manifest import completed_end
from .strategy_contracts import StrategyContractError


@dataclass(frozen=True, slots=True)
class PublishedOi:
    publication_sha256: str
    exposure_ms: int
    series: CertifiedOiSeriesV1 | None = None
    reason: str = PROVENANCE
    exposure_sha256: str | None = None

    def verify(self, policy, *, symbol, origin, lane, trigger_ms, cutoff_ms, cycle_ms, publication_sha256):
        check(self.publication_sha256 == publication_sha256 and ORIGINS.get(origin) == lane)
        check(self.series is not None, self.reason)
        return self.series.verify(
            policy, symbol=symbol, origin=origin, lane=policy.body()["evidence_lane"],
            trigger_ms=trigger_ms, cutoff_ms=cutoff_ms, cycle_ms=cycle_ms, exposure_ms=self.exposure_ms,
        )


@dataclass(frozen=True, slots=True)
class OiPublicationReference:
    path: Path
    scan: int
    publication_sha256: str
    trust: OiCertificationPolicy

    def verify(self, *, symbol, origin, lane, trigger_ms, cutoff_ms, cycle_ms, publication_sha256):
        from .admission import CausalAdapter

        check(self.publication_sha256 == publication_sha256)
        adapter = CausalAdapter(self.path, lineage_origin=origin)
        published = read_published_oi(
            adapter, scan=self.scan, publication_sha256=publication_sha256,
            symbol=symbol, cycle_ms=cycle_ms, trust=self.trust,
        )
        series_sha, points = published.verify(
            self.trust, symbol=symbol, origin=origin, lane=lane, trigger_ms=trigger_ms, cutoff_ms=cutoff_ms,
            cycle_ms=cycle_ms, publication_sha256=publication_sha256,
        )
        try:
            market = adapter.read(symbol, scan=self.scan, as_of_ms=cycle_ms)
        except ValueError as exc:
            raise StrategyContractError(PROVENANCE) from exc
        check(market.evaluated_ms == published.exposure_ms and market.cutoff_ms == cutoff_ms
              and market.source["source_publication_sha256"] == publication_sha256)
        return series_sha, points, published, market


def _project_receipt(scan, first, closing, receipts, cutoff, stamp, symbol, policy, unit, expected,
                     known, accepted):
    receipt = next((item for item in receipts if item.request.route == OI_HISTORY
                    and item.request.params.get("symbol") == symbol), None)
    if receipt is None:
        return
    request = receipt.request.data()
    check(request == route(symbol, cutoff) and receipt.weight == 0)
    check(receipt.status == 200 and type(receipt.raw) is bytes, WINDOW)
    check(sha256(receipt.raw).hexdigest() == receipt.body_sha)
    witness = first.reconcile(closing, TIMING_MODEL)
    sent = witness.projected(receipt.sent, TIMING_MODEL)
    received = witness.projected(receipt.received, TIMING_MODEL)
    visible = witness.projected(stamp, TIMING_MODEL)
    for projected in (sent, received, visible):
        projected.check_width(TIMING_MODEL)
    check_elapsed(receipt.received, stamp, TIMING_MODEL)
    check(sent.lower_ms <= received.upper_ms <= visible.upper_ms, VISIBILITY)
    if sent.lower_ms < policy["effective_from_ms"]:
        return
    rows = tuple(wire_rows(receipt.raw, request, policy["timestamp_mapping_id"]))
    for position, close, wire in rows:
        if close not in expected:
            continue
        raw_sha = canonical_sha256(wire)
        check(known.setdefault(close, raw_sha) == raw_sha, WINDOW)
        if sent.lower_ms < close + STEP or close in accepted:
            continue
        available = max(close + STEP, received.upper_ms, visible.upper_ms, unit["unit_available_ms"])
        accepted[close] = {
            "wire_timestamp_ms": wire["timestamp"], "close_ms": close, "open_ms": close - STEP, "final": True,
            "sum_open_interest": wire["sumOpenInterest"], "sum_open_interest_value": wire.get("sumOpenInterestValue"),
            "quantity_base": decimal_text(normalized(wire["sumOpenInterest"], unit)), "raw_row_sha256": raw_sha,
            "unit_evidence_sha256": canonical_sha256(unit), "available_ms": available,
            "receipt": {
                "source_scan_id": scan, "receipt_id": receipt.seq, "request": request, "http_status": receipt.status,
                "tls_sha256": canonical_sha256(receipt.tls), "raw_response_sha256": receipt.body_sha,
                "row_position": position, "sent": asdict(receipt.sent), "received": asdict(receipt.received),
                "send_venue_lower_ms": sent.lower_ms, "receipt_ms": received.upper_ms,
                "raw_evidence_visible_venue_upper_ms": visible.upper_ms,
                "clock_receipt_ids": [receipts[0].seq, receipts[-1].seq],
                "clock_receipt_sha256": [canonical_sha256(item.ref()) for item in (receipts[0], receipts[-1])],
            },
        }


def _restore_wire(db, receipts):
    restored = []
    for receipt in receipts:
        if receipt.request.route == OI_HISTORY:
            debit = db.execute("SELECT raw,response FROM debits WHERE id=?", (receipt.seq,)).fetchone()
            receipt = replace(receipt, raw=debit["raw"], status=json.loads(debit["response"])["status"])
        restored.append(receipt)
    return restored


def project_publication(db, adapter, *, scan, origin, first, closing, receipts, stamp, cutoff,
                        visible, markets, trust):
    """Rebuild a bounded rolling window from the original append-only public journal."""

    policy = trust.body()
    check(origin == policy["origin"])
    trigger = completed_end("4h", cutoff)
    if not 0 <= visible - trigger < STEP:
        return {}
    expected = grid(trigger)
    check(expected.start > 0 and policy["effective_from_ms"] <= expected.start)
    results, working = {}, {}
    for symbol, (_, context) in markets.items():
        try:
            unit = verify_unit(policy, symbol, expected.start, expected[-1], visible)
            instrument = context["instrument"]["values"]
            check(instrument["baseAsset"] == SYMBOL_BASE_ASSET[symbol] and instrument["quoteAsset"] == "USDT"
                  and instrument["contractType"] == "PERPETUAL", UNIT)
            working[symbol] = (unit, {}, {})
        except StrategyContractError as exc:
            results[symbol] = {"reason": exc.code}

    def consume(candidate_scan, early, late, items, observed, candidate_cutoff):
        for symbol, (unit, known, accepted) in tuple(working.items()):
            try:
                _project_receipt(candidate_scan, early, late, items, candidate_cutoff, observed,
                                 symbol, policy, unit, expected, known, accepted)
            except (StrategyContractError, SourceBlocked) as exc:
                results[symbol] = {"reason": exc.code if exc.code in DIAGNOSTICS else VISIBILITY}
                del working[symbol]

    # Older receipts cannot contain a relevant wire timestamp. The scan bound
    # fixes the replay prefix even when later scans revise an old close.
    for row in db.execute(
        "SELECT p.*,r.scope,r.scope_sha,r.origin,r.stage,r.run_id,r.started_ms FROM publications p "
        "JOIN runs r ON r.id=p.scan WHERE r.state='COMPLETE' AND r.stage='S3_PLAN_A' AND r.origin=? "
        "AND p.scan<? AND p.visible_ms>=? AND p.visible_ms<=? ORDER BY p.scan",
        (origin, scan, expected.start - STEP, visible),
    ):
        if not working:
            break
        past, (early, late, items, past_cutoff, _, _, _) = adapter._validated_publication(db, row)
        consume(row["scan"], early, late, _restore_wire(db, items), Sample(**past["observed_before_publish"]), past_cutoff)
    consume(scan, first, closing, receipts, stamp, cutoff)
    for symbol, (_, known, accepted) in working.items():
        if not all(close in accepted for close in expected):
            results[symbol] = {"reason": VISIBILITY if all(close in known for close in expected) else WINDOW}
            continue
        series = CertifiedOiSeriesV1.seal({
            "schema": "CertifiedOiSeriesV1", "policy_sha256": trust.sha256, "venue": "BINANCE",
            "market": "USD_M_PERPETUAL", "evidence_lane": policy["evidence_lane"], "origin": origin,
            "symbol": symbol, "period_ms": STEP, "route": OI_HISTORY,
            "timestamp_mapping_id": policy["timestamp_mapping_id"], "trigger_close_ms": trigger,
            "window_start_ms": expected.start, "window_end_ms": expected[-1], "lag_ms": STEP,
            "bar_cutoff_ms": cutoff, "rows": [accepted[close] for close in expected],
        })
        try:
            series.verify(trust, symbol=symbol, origin=origin, lane=policy["evidence_lane"], trigger_ms=trigger,
                          cutoff_ms=cutoff, cycle_ms=visible, exposure_ms=visible)
        except StrategyContractError as exc:
            results[symbol] = {"reason": exc.code}
        else:
            results[symbol] = {"series": series.encoded.decode("utf-8")}
    return results


def read_published_oi(adapter, *, scan, publication_sha256, symbol, cycle_ms, trust):
    """Read the original publication and reconstruct the seal from archived raw receipts."""
    exposure_ms = 0
    try:
        with read_store(adapter.path) as db:
            row = publication_row(db, scan, None)
            check(row is not None and row["sha256"] == publication_sha256)
            exposure_ms = row["visible_ms"]
            check(exposure_ms <= cycle_ms, VISIBILITY)
            publication, (first, closing, receipts, cutoff, _, markets, _) = adapter._validated_publication(db, row)
            stored = publication.get("certified_oi")
            check(type(stored) is dict and stored.get("policy_sha256") == trust.sha256)
            stamp = Sample(**publication["observed_before_publish"])
            replay = project_publication(db, adapter, scan=scan, origin=row["origin"], first=first, closing=closing,
                                         receipts=_restore_wire(db, receipts), stamp=stamp, cutoff=cutoff, visible=publication["as_of_ms"],
                                         markets=markets, trust=trust)
            check(stored == {"policy_sha256": trust.sha256, "symbols": replay})
            record = replay.get(symbol, {})
            if "series" in record:
                exposure_sha = canonical_sha256({
                    "schema": "OiPublicationExposureV1", "scan": scan, "publication_sha256": publication_sha256,
                    "exposure_ms": exposure_ms, "durable_stamp": json.loads(row["durable_stamp"]),
                })
                return PublishedOi(publication_sha256, exposure_ms, CertifiedOiSeriesV1(record["series"].encode()),
                                   exposure_sha256=exposure_sha)
            return PublishedOi(publication_sha256, exposure_ms, reason=record.get("reason", PROVENANCE))
    except StrategyContractError as exc:
        return PublishedOi(publication_sha256, exposure_ms, reason=exc.code)
    except (ValueError, TypeError, KeyError, IndexError, sqlite3.Error, OSError):
        return PublishedOi(publication_sha256, exposure_ms)
