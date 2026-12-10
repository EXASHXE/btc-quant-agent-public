"""Verify the durable receipt sequence before exposing a B2 Market."""

import json
import re
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from quant_transport.budget import APP_ID, BudgetLedger, bind_source_lineage, source_lineage
from quant_transport.clock import Sample, TIMING_MODEL, check_elapsed
from quant_transport.http_entity import json_body
from quant_transport.routes import (
    HOST, INSTRUMENTS, INTERVALS, KLINES, Request, SYMBOLS, SourceBlocked,
    is_symbol, is_symbol_rejection, parse_symbols, require,
)
from quant_transport.scope import SYSTEM_CA
from quant_transport.transport_v3 import PROFILE, public_ipv4

from . import normalize
from .collector import (
    CANARY, ORIGIN_FIXTURE, ORIGINS, PUBLICATION, QA,
    Receipt, bracket, build_markets, frame_candles, initial_limits, kline_receipts,
    observation_plan, plan_a, receipt_body,
)
from .collection_planner import (
    CACHE_MODES, FULL_FALLBACK, WARM_BARS, CollectionPlanner, completed_end, plan_missing, windows,
)
from .plan_manifest import publication_warmup_frames, warmup_bars
from .rolling_cache import RETENTION_OPENS, CacheError
from .model import RECEIPT, Bar, DecisionError, Market, digest
from .usd_m import Candle

ADAPTER = "PERSONAL_PUBLIC_TO_B2_CAUSAL_V1"
SHA = re.compile(r"[0-9a-f]{64}")


@contextmanager
def read_store(path):
    db = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        require(db.execute("PRAGMA application_id").fetchone()[0] == APP_ID, "LEDGER_SCHEMA")
        yield db
    finally:
        db.close()


def proof_valid(proof, binding, origin):
    if origin == ORIGIN_FIXTURE:
        require(proof is None, "FIXTURE_TLS_PROOF_FORBIDDEN")
        return
    profile = binding["transport"]
    mode = profile["mode"]
    ca = binding["ca_bundle_sha256"]
    require(type(ca) is str and (ca == SYSTEM_CA or SHA.fullmatch(ca)), "TLS_PROOF_INVALID")
    require(type(proof) is dict and proof.get("profile") == PROFILE and proof.get("mode") == mode
            and proof.get("verification") == "CERT_REQUIRED_AND_HOSTNAME" and proof.get("sni") == HOST
            and proof.get("ca_bundle_sha256") == ca
            and proof.get("tls_version") in {"TLSv1.2", "TLSv1.3"}
            and SHA.fullmatch(proof.get("certificate_sha256", "")), "TLS_PROOF_INVALID")
    if mode == "DIRECT":
        require(public_ipv4(proof.get("peer")) and proof.get("peer_port") == 443
                and proof.get("connect_target") is None, "DIRECT_PEER_PROOF_INVALID")
    else:
        require(mode == "EXPLICIT_LOCAL_PROXY" and proof.get("peer") == "127.0.0.1"
                and profile["proxy_uri"] == f"http://127.0.0.1:{proof.get('peer_port')}"
                and type(proof.get("peer_port")) is int and 1024 <= proof["peer_port"] <= 65535
                and proof.get("connect_target") == f"{HOST}:443", "PROXY_TUNNEL_PROOF_INVALID")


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
        "JOIN runs r ON r.id=p.scan WHERE " + " AND ".join(where) + " ORDER BY p.visible_ms DESC,p.scan DESC LIMIT 1",
        args,
    ).fetchone()


def read_receipts(db, row, publication, binding, *, warmup_frames):
    inputs = db.execute("SELECT * FROM debits WHERE scan=? ORDER BY id", (row["scan"],)).fetchall()
    refs = publication["receipts"]
    symbols = parse_symbols(binding.get("symbols", SYMBOLS))
    require(parse_symbols(publication.get("symbols", SYMBOLS)) == symbols, "PUBLICATION_UNIVERSE_BINDING")
    require(len(inputs) == len(refs) == publication["attempts"] and publication["retry"] == 0
            and len(CANARY) < len(inputs) <= binding["budget"]["max_requests"],
            "RECEIPT_COUNT_OR_RETRY")
    debit = binding["funding"]["assumed_debit_d"]
    receipts = []
    prior = None
    for raw, ref in zip(inputs, refs, strict=True):
        request = Request(**json.loads(raw["request"]))
        weight, _ = request.validate(debit, symbols)
        require(weight == raw["weight"] and raw["route"] == request.route and raw["raw"] is not None,
                "RECEIPT_BINDING")
        response = json.loads(raw["response"])
        received = Sample(response["received_wall_ms"], response["received_mono_ms"])
        sent = Sample(**ref["sent"])
        reserved = Sample(raw["wall"], raw["mono"])
        check_elapsed(sent, reserved, TIMING_MODEL)
        check_elapsed(reserved, received, TIMING_MODEL)
        if prior:
            check_elapsed(prior, sent, TIMING_MODEL)
        else:
            require(row["started_ms"] <= sent.wall_ms, "RECEIPT_BEFORE_CLAIM")
        proof = response["tls"]
        require(raw["wire_started"] == int(row["origin"] != ORIGIN_FIXTURE), "WIRE_SPEND_PROOF_INVALID")
        proof_valid(proof, binding, row["origin"])
        body = raw["raw"]
        raw_sha = sha256(body).hexdigest()
        require((response["status"] == 200 or is_symbol_rejection(response["status"], request))
                and raw_sha == response["body_sha256"]
                and binding["not_before_ms"] <= reserved.wall_ms < binding["expires_ms"], "RAW_RECEIPT_INVALID")
        request_ms = (TIMING_MODEL.exchange_info_timeout_ms if request.route == INSTRUMENTS
                      else TIMING_MODEL.request_timeout_ms)
        require(received.mono_ms - sent.mono_ms <= request_ms, "REQUEST_TIMING_MODEL")
        receipt = Receipt(raw["id"], request, sent, received, receipt_body(body, request, response["status"]), raw_sha, proof, weight)
        require(receipt.ref() == ref, "PUBLICATION_RECEIPT_MISMATCH")
        receipts.append(receipt)
        prior = received
    require(len({raw["boot"] for raw in inputs}) == 1, "RECEIPT_BOOT_DOMAIN")
    first = bracket(receipts[0])
    manifest = publication.get("collection")
    if "collection" in publication:
        expected, reused = read_collection(db, row, first.lower_ms, symbols, manifest, warmup_frames=warmup_frames)
    else:
        expected, reused = tuple(plan_a(first.lower_ms, symbols, warmup_frames=warmup_frames)), {}
    expected = [*CANARY, *expected]
    require(expected == [receipt.request for receipt in receipts], "PLAN_ORDER_MISMATCH")
    weight = sum(receipt.weight for receipt in receipts)
    require(weight == publication["total_weight"] <= binding["budget"]["max_weight"]
            and len(receipts) <= binding["budget"]["max_requests"], "SCAN_BUDGET")
    return first, receipts, reused


_PRIOR_KLINES = """
    SELECT d.*, p.payload, p.sha256 AS publication_sha, p.visible_ms, r.run_id, r.scope, r.scope_sha
    FROM debits d JOIN runs r ON r.id=d.scan JOIN publications p ON p.scan=d.scan
    WHERE d.route=? AND r.state='COMPLETE' AND r.stage='S3_PLAN_A'
    AND r.origin=? AND p.scan<? AND p.visible_ms<=?
"""


def _prior_kline(item, origin):
    raw_publication = item["payload"].encode()
    require(sha256(raw_publication).hexdigest() == item["publication_sha"], "COLLECTION_PRIOR_DIGEST")
    publication = json_body(raw_publication)
    binding = json_body(item["scope"].encode())
    require(publication["schema"] == PUBLICATION and publication["origin"] == origin
            and publication["lane"] == ORIGINS[origin] and publication["stage"] == "S3_PLAN_A"
            and publication["scan"] == item["scan"] and publication["scope_sha256"] == item["scope_sha"]
            and publication["run_id"] == item["run_id"] and publication["retry"] == 0, "COLLECTION_PRIOR_BINDING")
    request = Request(**json.loads(item["request"]))
    weight, _ = request.validate(binding["funding"]["assumed_debit_d"], parse_symbols(binding.get("symbols", SYMBOLS)))
    params = request.params
    require(request.route == KLINES and weight == item["weight"]
            and params["symbol"] not in publication.get("symbol_errors", {})
            and params["endTime"] < completed_end(params["interval"], publication["bar_cutoff_ms"])
            and item["wire_started"] == int(origin != ORIGIN_FIXTURE), "COLLECTION_PRIOR_REQUEST")
    response = json_body(item["response"].encode())
    ref = next((ref for ref in publication["receipts"] if ref["receipt_id"] == item["id"]), None)
    require(ref is not None and response["status"] == 200, "COLLECTION_PRIOR_RECEIPT")
    raw = item["raw"]
    require(type(raw) is bytes and sha256(raw).hexdigest() == response["body_sha256"], "COLLECTION_PRIOR_BODY")
    proof_valid(response["tls"], binding, origin)
    sent = Sample(**ref["sent"])
    reserved = Sample(item["wall"], item["mono"])
    received = Sample(response["received_wall_ms"], response["received_mono_ms"])
    check_elapsed(sent, reserved, TIMING_MODEL)
    check_elapsed(reserved, received, TIMING_MODEL)
    require(binding["not_before_ms"] <= reserved.wall_ms < binding["expires_ms"]
            and received.mono_ms - sent.mono_ms <= TIMING_MODEL.request_timeout_ms, "COLLECTION_PRIOR_TIMING")
    receipt = Receipt(item["id"], request, sent, received, json_body(raw), response["body_sha256"], response["tls"], weight)
    require(receipt.ref() == ref, "COLLECTION_PRIOR_RECEIPT")
    candles = {candle.open_ms: (candle, row_sha, receipt)
               for candle, row_sha in normalize.candles(request, receipt.body)}
    return (params["symbol"], params["interval"]), candles


def _matches_cached(bar, cached_sha, candle, row_sha):
    return cached_sha == row_sha and (
        bar.open_ms, bar.close_ms, bar.open, bar.high, bar.low, bar.close, bar.volume,
        bar.quote_volume, bar.trade_count, bar.taker_buy_volume, bar.taker_buy_quote_volume,
    ) == (
        candle.open_ms, candle.end_ms_exclusive, candle.open, candle.high, candle.low, candle.close,
        candle.base_volume, candle.quote_volume, candle.trade_count, candle.taker_base_volume, candle.taker_quote_volume,
    )


def _bind_cache_rows(db, rows, scan, cutoff, origin, symbol, frame):
    by_hash = {}
    hashes = tuple(dict.fromkeys(source_sha for _, _, source_sha in rows))
    placeholders = ",".join("?" for _ in hashes)
    candidates = db.execute(
        _PRIOR_KLINES + f""" AND json_extract(d.request,'$.params.symbol')=?
        AND json_extract(d.request,'$.params.interval')=?
        AND json_extract(d.response,'$.body_sha256') IN ({placeholders})
        ORDER BY p.visible_ms DESC,p.scan DESC""",
        (KLINES, origin, scan, cutoff, symbol, frame, *hashes),
    )
    for item in candidates:
        source_sha = json_body(item["response"].encode())["body_sha256"]
        if source_sha not in by_hash:
            _, by_hash[source_sha] = _prior_kline(item, origin)
            if len(by_hash) == len(hashes):
                break
    result = {}
    for bar, cached_sha, source_sha in rows:
        evidence = by_hash.get(source_sha, {}).get(bar.open_ms)
        require(evidence is not None and _matches_cached(bar, cached_sha, *evidence[:2]), "COLLECTION_CACHE_PROVENANCE")
        result[bar.open_ms] = evidence
    return result


def _older_collection_rows(db, scan, cutoff, origin, symbol, frame, start, end):
    """Fill opens outside the rolling cache's query limit with durable receipts."""
    width = INTERVALS[frame]
    stop = end - RETENTION_OPENS[frame] * width
    if stop <= start:
        return {}
    missing = set(range(start, stop, width))
    older = {}
    candidates = db.execute(
        _PRIOR_KLINES + """ AND json_extract(d.request,'$.params.symbol')=?
        AND json_extract(d.request,'$.params.interval')=?
        AND json_extract(d.request,'$.params.endTime')>=?
        AND json_extract(d.request,'$.params.startTime')<?
        ORDER BY p.visible_ms DESC,p.scan DESC LIMIT ?""",
        (KLINES, origin, scan, cutoff, symbol, frame, start, stop, (end - start) // width),
    )
    for item in candidates:
        _, candles = _prior_kline(item, origin)
        for opened in missing.intersection(candles):
            older[opened] = candles[opened]
        missing.difference_update(candles)
        if not missing:
            break
    return older


def prepare_collection(path, cache, scan, cutoff, symbols, origin, *, warmup_frames):
    """A cache miss or bad cache provenance falls back before kline requests are spent."""
    try:
        with cache.snapshot() as snapshot, read_store(path) as db:
            planner = CollectionPlanner(snapshot)
            reused, requests, modes = {}, [], []
            for symbol, frame, start, end in windows(cutoff, symbols, warmup_frames=warmup_frames):
                try:
                    older = _older_collection_rows(db, scan, cutoff, origin, symbol, frame, start, end)
                    plan = planner.frame(symbol, frame, start, end, cutoff, prior_opens=older)
                    if plan.cached:
                        current = _bind_cache_rows(db, plan.cached, scan, cutoff, origin, symbol, frame)
                        reused[symbol, frame] = {**older, **current}
                except (ValueError, TypeError, KeyError, sqlite3.Error):
                    mode, full = plan_missing(symbol, frame, start, end, ())
                    modes.append(mode)
                    requests.extend(full)
                else:
                    modes.append(plan.mode)
                    requests.extend(plan.requests)
            if len(requests) <= len(symbols) * len(INTERVALS):
                references = sorted([evidence[2].seq, opened] for frame in reused.values()
                                    for opened, evidence in frame.items())
                manifest = {"mode": min(modes, key=CACHE_MODES.index), "reused": references}
                return (*requests, *observation_plan(cutoff, symbols)), manifest, reused
    except (CacheError, OSError, ValueError, sqlite3.Error):
        pass
    return tuple(plan_a(cutoff, symbols, warmup_frames=warmup_frames)), {"mode": FULL_FALLBACK, "reused": []}, {}


def read_collection(db, row, cutoff, symbols, manifest, *, warmup_frames):
    require(type(manifest) is dict and manifest.keys() == {"mode", "reused"}, "COLLECTION_MANIFEST")
    refs = manifest["reused"]
    max_refs = len(symbols) * sum(warmup_bars(frame, warmup_frames) for frame in INTERVALS)
    require(type(refs) is list and len(refs) <= max_refs
            and all(type(ref) is list and len(ref) == 2 and all(type(n) is int and n > 0 for n in ref) for ref in refs)
            and refs == [list(pair) for pair in sorted(set(map(tuple, refs)))], "COLLECTION_MANIFEST")
    reused, originals = {}, {}
    for receipt_id, opened in refs:
        if receipt_id not in originals:
            item = db.execute(_PRIOR_KLINES + " AND d.id=?",
                              (KLINES, row["origin"], row["scan"], cutoff, receipt_id)).fetchone()
            require(item is not None, "COLLECTION_PRIOR_RECEIPT")
            originals[receipt_id] = _prior_kline(item, row["origin"])
        key, candles = originals[receipt_id]
        selected = reused.setdefault(key, {})
        require(opened in candles and opened not in selected, "COLLECTION_CACHE_PROVENANCE")
        selected[opened] = candles[opened]
    requests, modes = [], []
    for symbol, frame, start, end in windows(cutoff, symbols, warmup_frames=warmup_frames):
        opens = reused.get((symbol, frame), {})
        require(all(start <= opened < end for opened in opens), "COLLECTION_CACHE_WINDOW")
        mode, span = plan_missing(symbol, frame, start, end, opens)
        modes.append(mode)
        requests.extend(span)
    require(all(key[0] in symbols for key in reused) and manifest["mode"] == min(modes, key=CACHE_MODES.index)
            and len(requests) <= len(symbols) * len(INTERVALS), "COLLECTION_MANIFEST")
    return (*requests, *observation_plan(cutoff, symbols)), reused


def rebuild_publication(db, row, publication):
    """Verify the durable source and reproduce both qualification passes."""
    binding = json.loads(row["scope"])
    symbols = parse_symbols(binding.get("symbols", SYMBOLS))
    warmup_frames = publication_warmup_frames(publication)
    first, receipts, reused = read_receipts(db, row, publication, binding, warmup_frames=warmup_frames)
    initial_limits(receipts[1])
    stamp = Sample(**publication["observed_before_publish"])
    check_elapsed(receipts[-1].received, stamp, TIMING_MODEL)
    require(stamp.mono_ms - receipts[0].sent.mono_ms <= TIMING_MODEL.scan_timeout_ms, "SCAN_DEADLINE")
    closing = bracket(receipts[-1])
    errors = {}
    cutoff, earlier, _ = build_markets(receipts, first, closing, stamp, symbols, errors=errors, reused=reused,
                                       warmup_frames=warmup_frames)
    require(errors == publication.get("symbol_errors", {}), "PUBLICATION_SYMBOL_RESULT")
    durable = Sample(**json.loads(row["durable_stamp"]))
    check_elapsed(stamp, durable, TIMING_MODEL)
    require(durable.mono_ms - receipts[0].sent.mono_ms <= TIMING_MODEL.scan_timeout_ms, "SCAN_DEADLINE")
    _, visible, markets = build_markets(receipts, first, closing, durable, symbols, errors={}, reused=reused,
                                        warmup_frames=warmup_frames)
    require(cutoff == publication["bar_cutoff_ms"] and earlier == publication["as_of_ms"]
            and visible == row["visible_ms"], "PUBLICATION_CLOCK")
    return first, closing, receipts, cutoff, visible, markets, reused


def advance_revision(prior, row_sha, receipt_id):
    if prior is None:
        return 1, row_sha, receipt_id, None, None
    version, prior_sha, prior_receipt, _, _ = prior
    if prior_sha == row_sha:
        return prior
    return version + 1, row_sha, receipt_id, prior_sha, prior_receipt


def prior_candle_revisions(db, row, symbol, frame, candles):
    """Use only earlier durable publications in the same market lineage."""
    opened = {candle.open_ms for candle, _ in candles}
    prior = {}
    rows = db.execute(
        """SELECT d.id,d.request,d.response,d.raw,p.payload,p.sha256
           FROM debits d JOIN runs r ON r.id=d.scan JOIN publications p ON p.scan=d.scan
           WHERE d.route=? AND r.state='COMPLETE' AND r.stage='S3_PLAN_A'
           AND r.origin=? AND p.scan<? AND p.visible_ms<=?
           AND json_extract(d.request,'$.params.symbol')=?
           AND json_extract(d.request,'$.params.interval')=?
           AND json_extract(d.request,'$.params.endTime')>=?
           AND json_extract(d.request,'$.params.startTime')<=?
           ORDER BY p.visible_ms,p.scan""",
        (KLINES, row["origin"], row["scan"], row["visible_ms"], symbol, frame, min(opened), max(opened)),
    )
    for item in rows:
        payload = item["payload"].encode()
        require(sha256(payload).hexdigest() == item["sha256"], "CANDLE_REVISION_PUBLICATION_DIGEST")
        publication = json_body(payload)
        request = Request(**json.loads(item["request"]))
        request.validate(1, parse_symbols(publication.get("symbols", SYMBOLS)))
        response = json.loads(item["response"])
        raw = item["raw"]
        raw_sha = sha256(raw).hexdigest()
        ref = next((ref for ref in publication["receipts"] if ref["receipt_id"] == item["id"]), None)
        require(ref is not None and ref["request"] == request.data()
                and raw_sha == response["body_sha256"] == ref["raw_sha256"],
                "CANDLE_REVISION_RECEIPT_BINDING")
        if symbol in publication.get("symbol_errors", {}):
            continue
        require(response["status"] == 200, "CANDLE_REVISION_RECEIPT_BINDING")
        for candle, row_sha in normalize.candles(request, json_body(raw)):
            if candle.open_ms in opened:
                prior[candle.open_ms] = advance_revision(prior.get(candle.open_ms), row_sha, item["id"])
    return prior


def admit_bar(candle: Candle, row_sha: str, receipt: Receipt, visible_ms: int, prior=None) -> Bar:
    revision, _, _, previous_sha, previous_receipt = advance_revision(prior, row_sha, receipt.seq)
    return Bar(
        open_ms=candle.open_ms,
        end_ms=candle.end_ms_exclusive,
        open=candle.open,
        high=candle.high,
        low=candle.low,
        close=candle.close,
        volume=candle.base_volume,
        source={
            "receipt_id": receipt.seq, "source_row_sha256": row_sha,
            "source_publication": "UNKNOWN", "finality": "COMPLETE",
            "close_ms_inclusive": candle.close_ms_inclusive, "raw_sha256": receipt.body_sha,
            "source_available_venue_ms": visible_ms, "revision": revision,
            "previous_revision_sha256": previous_sha, "previous_receipt_id": previous_receipt,
        },
    )


def seed_relocated_lineage(evidence_path, decision_path, *, legacy_path, origin):
    """Bind a relocated legacy ledger to its verified, unchanged decision history.

    Caller must quiesce writers and hold both scan locks. No historical row is rewritten.
    """
    from .reader import CoreJournalReader

    evidence_path, decision_path = Path(evidence_path), Path(decision_path)
    require(evidence_path.is_file() and decision_path.is_file(), "LINEAGE_MIGRATION_STORE_MISSING")
    expected = digest([origin, str(Path(legacy_path).absolute())])
    cards = CoreJournalReader(decision_path).cards()
    receipts = [card["evaluation_receipt"] for card in cards if card.get("evaluation_receipt") is not None]
    require(bool(receipts) and all(r["source_origin"] == origin and r["source_lineage"] == expected
                                  for r in receipts), "LINEAGE_MIGRATION_HISTORY_CONFLICT")
    ledger = BudgetLedger(evidence_path)
    with ledger.connection(write=True) as db:
        require(not db.execute("SELECT 1 FROM runs WHERE origin<>? LIMIT 1", (origin,)).fetchone(),
                "LINEAGE_MIGRATION_ORIGIN_CONFLICT")
        for r in receipts:
            row = db.execute("SELECT p.sha256,r.origin,r.state FROM publications p JOIN runs r ON r.id=p.scan "
                             "WHERE p.scan=?", (r["source_scan_id"],)).fetchone()
            require(row and tuple(row) == (r["source_publication_sha256"], origin, "COMPLETE"),
                    "LINEAGE_MIGRATION_PUBLICATION_CONFLICT")
        bind_source_lineage(db, origin, expected)
    return {"source_lineage": expected, "verified_cards": len(receipts)}


class CausalAdapter:
    def __init__(self, path, *, lineage_origin=None):
        self.path = Path(path).absolute()
        self.lineage_origin = lineage_origin

    def qualified_symbols(self, scan=None):
        with read_store(self.path) as db:
            row = publication_row(db, scan, None)
            if row is None:
                raise DecisionError("NO_DURABLE_PUBLICATION_AS_OF")
            _, (_, _, _, _, _, markets, _) = self._validated_publication(db, row)
            return tuple(markets)

    def rejected_reference(self, *, scan, as_of_ms):
        return None

    def read(self, symbol, *, scan=None, as_of_ms=None):
        return self._read(symbol, scan, as_of_ms, research=False)

    def read_research(self, symbol, *, scan=None, as_of_ms=None):
        """Expose the complete finalized publication window for research discovery."""
        research, _ = self.read_views(symbol, scan=scan, as_of_ms=as_of_ms)
        return research

    def read_views(self, symbol, *, scan=None, as_of_ms=None):
        """Return the full research and original B2 views of one verified publication."""
        return self._read(symbol, scan, as_of_ms, research=True)

    def _read(self, symbol, scan, as_of_ms, *, research):
        if not is_symbol(symbol):
            raise DecisionError("UNQUALIFIED_SYMBOL")
        with self._publication(scan, as_of_ms) as (db, row):
            return self._market(db, row, symbol, research=research)

    def read_views_batch(self, symbols, *, scan, as_of_ms=None):
        """Return all requested full/legacy pairs from one pinned SQLite snapshot."""
        try:
            symbols = parse_symbols(symbols)
        except SourceBlocked as exc:
            raise DecisionError("INVALID_SYMBOL_UNIVERSE") from exc
        if type(scan) is not int or scan <= 0:
            raise DecisionError("PINNED_SCAN_REQUIRED")
        with self._publication(scan, as_of_ms) as (db, row):
            verified = self._validated_publication(db, row)
            return {symbol: self._market(db, row, symbol, research=True, verified=verified)
                    for symbol in symbols}

    @contextmanager
    def _publication(self, scan, as_of_ms):
        try:
            with read_store(self.path) as db:
                row = publication_row(db, scan, as_of_ms)
                if row is None:
                    raise DecisionError("NO_DURABLE_PUBLICATION_AS_OF")
                yield db, row
        except (SourceBlocked, ValueError, TypeError, KeyError, sqlite3.Error, OSError) as exc:
            if isinstance(exc, DecisionError):
                raise
            raise DecisionError("SOURCE_EVIDENCE_INVALID", str(exc)) from exc

    def _validated_publication(self, db, row):
        publication = json_body(row["payload"].encode())
        origin = row["origin"]
        lane = ORIGINS.get(origin)
        require(lane and (self.lineage_origin is None or origin == self.lineage_origin)
                and publication["origin"] == origin and publication["lane"] == lane, "ORIGIN_BINDING")
        require(sha256(row["payload"].encode()).hexdigest() == row["sha256"]
                and publication["schema"] == PUBLICATION and publication["evidence_class"] == "PERSONAL_PUBLIC_MARKET"
                and publication["stage"] == row["stage"] and publication["run_id"] == row["run_id"]
                and publication["scope_sha256"] == row["scope_sha"] and publication["scan"] == row["scan"],
                "PUBLICATION_DIGEST_OR_BINDING")
        if row["stage"] == "S2_CANARY":
            raise DecisionError("CANARY_NOT_EVALUATED")
        return publication, rebuild_publication(db, row, publication)

    def _market(self, db, row, symbol, *, research=False, verified=None):
        publication, (_, _, receipts, cutoff, visible, markets, reused) = (
            verified if verified is not None else self._validated_publication(db, row)
        )
        origin = row["origin"]
        lane = ORIGINS[origin]
        if symbol not in markets:
            raise DecisionError("UNQUALIFIED_SYMBOL", symbol)
        parsed, context = markets[symbol]
        raw_frames = kline_receipts(receipts)
        warmup_frames = publication_warmup_frames(publication)
        bars = {}
        for name in INTERVALS:
            candles = frame_candles(symbol, name, cutoff, raw_frames, reused, warmup_frames=warmup_frames)
            history = parsed[name]
            if not research:
                candles = candles[-WARM_BARS:]
                history = history[-WARM_BARS:]
            prior = prior_candle_revisions(db, row, symbol, name, history)
            bars[name] = tuple(
                admit_bar(candle, row_sha, receipt, visible, prior.get(candle.open_ms))
                for candle, row_sha, receipt in candles
            )
        source = {
            "schema": RECEIPT, "adapter": ADAPTER, "source_origin": origin, "source_lane": lane,
            "source_scan_id": row["scan"], "source_publication_sha256": row["sha256"],
            "source_published_venue_ms": visible, "bar_cutoff_venue_ms": cutoff,
            "source_lineage": source_lineage(db, origin, self.path),
            "raw_receipts": deepcopy(publication["receipts"]) if verified is not None else publication["receipts"],
            "warnings": [QA, "NOT_GENUINE_MARKET"] if lane == QA else [],
        }
        legacy_source = source
        if "collection" in publication:
            refs = publication["collection"]["reused"]
            source["reused_kline_receipts"] = deepcopy(refs) if verified is not None else refs
            legacy_refs = sorted(
                [evidence[2].seq, opened]
                for (_, frame), rows in reused.items()
                for opened, evidence in rows.items()
                if opened >= completed_end(frame, cutoff) - WARM_BARS * INTERVALS[frame]
            )
            legacy_source = {**source, "reused_kline_receipts": legacy_refs}
        legacy_bars = {frame: rows[-WARM_BARS:] for frame, rows in bars.items()}
        legacy = Market(symbol, visible, cutoff, legacy_source, legacy_bars, context, True)
        if not research:
            return legacy
        return Market(symbol, visible, cutoff, source, bars, context, True), legacy
