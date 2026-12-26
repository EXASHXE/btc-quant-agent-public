"""Verified causal market publication projections; per-symbol fault isolation."""

import marshal
from decimal import Decimal
from hashlib import sha256
from threading import Lock

from quant_core.admission import CausalAdapter
from quant_core.collection_primitives import ORIGIN_GENUINE, publication_row
from quant_core.normalize import FRESH_MS
from quant_core.strategy_v1 import regime

from ..schemas import amount, envelope
from . import READ_ERRORS, source

STORE = "market_evidence"


class PublicationCache:
    """One successful projection per application. Never retain SQLite handles."""

    def __init__(self):
        self.lock = Lock()
        self.entry = None


class _EvidenceReads:
    """Record Core's actual dependency queries, including prior revisions and lineage."""

    def __init__(self, db):
        self.db = db
        self.queries = []

    def execute(self, sql, args=()):
        self.queries.append((sql, args))
        return self.db.execute(sql, args)


def _digest(db, queries):
    # Hash typed, self-delimiting values in order, including query boundaries.
    # Inputs stay inside the same DELETE-journal snapshot as publication selection.
    digest = sha256()
    for sql, args in queries:
        for row in db.execute(sql, args):
            digest.update(marshal.dumps(tuple(row), 2))
        digest.update(b"\x00")
    return digest.digest()


def markets(config, now_ms, symbols, *, cache=None):
    result = {}
    adapter = CausalAdapter(
        config.domain(STORE), lineage_origin=None if config.allow_fixture_market else ORIGIN_GENUINE
    )
    with source(config, STORE) as db:
        candidate = db.execute(
            "SELECT p.scan FROM publications p JOIN runs r ON r.id=p.scan WHERE r.state='COMPLETE' "
            "AND r.stage='S3_PLAN_A' AND p.visible_ms<=? ORDER BY p.visible_ms DESC,p.scan DESC LIMIT 1",
            (now_ms,),
        ).fetchone()
        row = publication_row(db, candidate[0], now_ms) if candidate else None
        if row is None:
            return result
        key = (adapter.path, adapter.lineage_origin, row["sha256"], tuple(row))
        if cache is not None:
            with cache.lock:
                entry = cache.entry
            if entry and entry[0] == key and all(s in entry[3] for s in symbols):
                _, queries, digest, values = entry
                if _digest(db, queries) == digest:
                    return {s: values[s] for s in symbols if values[s].evaluated_ms <= now_ms}
        reads = _EvidenceReads(db)
        verified = adapter._validated_publication(reads, row)
        for symbol in symbols:
            if symbol not in verified[1][5]:
                continue
            try:
                # Use Core's receipt verification, not independent OHLC reconstruction.
                market, _ = adapter._market(reads, row, symbol, research=True, verified=verified)
                if market.evaluated_ms <= now_ms:
                    result[symbol] = market
            except READ_ERRORS:
                continue
        if cache is not None and result and len(result) == len(symbols):
            entry = (key, reads.queries, _digest(db, reads.queries), result.copy())
            with cache.lock:
                cache.entry = entry
    return result


def _provenance(market):
    return {
        "stores": [STORE],
        "publication_sha256": market.source["source_publication_sha256"],
        "source_origin": market.source["source_origin"],
    }


def _observation(market, name, fields, now_ms):
    block = market.context[name]
    stamp = block["source_event_ms"] or block["received_venue_upper_ms"]
    return {key: amount(block["values"][key]) for key in fields} | {
        "observed_ms": stamp,
        "freshness_status": "AVAILABLE" if 0 <= now_ms - stamp <= FRESH_MS[name] else "STALE",
    }


def panorama(config, now_ms, *, cache=None):
    try:
        result = markets(config, now_ms, config.symbols, cache=cache)
    except READ_ERRORS:
        return envelope([STORE], symbols=[envelope([STORE], symbol=s) for s in config.symbols])

    rows = []
    for symbol in config.symbols:
        market = result.get(symbol)
        if market is None:
            rows.append(envelope([STORE], symbol=symbol))
            continue
        # P2-API-01: Per-symbol isolation so one corrupted symbol degrades only its own row.
        try:
            quote = _observation(market, "quote", ("bidPrice", "askPrice", "spread"), now_ms)
            mid = (Decimal(quote["bidPrice"]) + Decimal(quote["askPrice"])) / 2
            if mid <= 0:
                raise ValueError("NON_POSITIVE_MID_PRICE")
            quote["spread_bps"] = amount(Decimal(quote["spread"]) / mid * 10_000)
            mark = _observation(
                market, "mark", ("markPrice", "indexPrice", "lastFundingRate"), now_ms
            )
            oi = _observation(market, "oi", ("openInterest",), now_ms)
            history = market.context["funding"]["values"]["rows"]
            last = history[-1] if history else None
            funding = {
                "last_settled_rate": amount(last["fundingRate"]) if last else None,
                "observed_ms": last["source_ms"] if last else None,
                "next_funding_ms": market.context["mark"]["values"]["nextFundingTime"],
                "freshness_status": "UNAVAILABLE"
                if last is None
                else "AVAILABLE"
                if 0 <= now_ms - last["source_ms"] <= FRESH_MS["funding"]
                else "STALE",
            }
            regimes = {
                frame: regime(bars)["state"] if len(bars) >= 30 else None
                for frame, bars in market.bars.items()
            }
            row = envelope(
                [STORE],
                market.evaluated_ms,
                now_ms=now_ms,
                ttl_ms=config.market_ttl_ms,
                symbol=symbol,
                cutoff_ms=market.cutoff_ms,
                mark=mark,
                quote=quote,
                open_interest=oi,
                funding=funding,
                regimes=regimes,
                regime_basis="DESCRIPTIVE_CORE_REGIME_PER_FINALIZED_FRAME",
            )
            row["provenance"] = _provenance(market)
            rows.append(row)
        except READ_ERRORS:
            rows.append(envelope([STORE], symbol=symbol))

    stamps = [row["as_of_ms"] for row in rows if row["as_of_ms"] is not None]
    states = {r["freshness_status"] for r in rows}
    status = "UNAVAILABLE" if not stamps else "AVAILABLE" if states == {"AVAILABLE"} else "STALE"
    return envelope([STORE], min(stamps, default=None), status=status, symbols=rows)


def bars(config, now_ms, symbol, frame, limit, *, cache=None):
    try:
        market = markets(config, now_ms, (symbol,), cache=cache).get(symbol)
        if market is not None:
            values = [
                {
                    "open_ms": b.open_ms,
                    "end_ms": b.end_ms,
                    "open": amount(b.open),
                    "high": amount(b.high),
                    "low": amount(b.low),
                    "close": amount(b.close),
                    "volume": amount(b.volume),
                }
                for b in market.bars[frame]
                if b.end_ms <= market.cutoff_ms and b.source.get("finality") == "COMPLETE"
            ][-limit:]
            response = envelope(
                [STORE],
                market.evaluated_ms,
                now_ms=now_ms,
                ttl_ms=config.market_ttl_ms,
                symbol=symbol,
                frame=frame,
                cutoff_ms=market.cutoff_ms,
                bars=values,
            )
            response["provenance"] = _provenance(market)
            return response
    except READ_ERRORS:
        pass
    return envelope([STORE], symbol=symbol, frame=frame, cutoff_ms=None, bars=[])
