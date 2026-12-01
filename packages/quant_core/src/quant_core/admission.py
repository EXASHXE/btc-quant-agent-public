"""Verify the durable receipt sequence before exposing a B2 Market."""

import json
import re
import sqlite3
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from quant_transport.budget import APP_ID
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
    CANARY, ORIGIN_FIXTURE, ORIGIN_GENUINE, ORIGIN_LOOPBACK, ORIGINS, PUBLICATION, QA,
    Receipt, bracket, build_markets, initial_limits, plan_a, receipt_body,
)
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


def read_receipts(db, row, publication, binding):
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
    expected = [*CANARY, *plan_a(first.lower_ms, symbols)]
    require(expected == [receipt.request for receipt in receipts], "PLAN_ORDER_MISMATCH")
    weight = sum(receipt.weight for receipt in receipts)
    require(weight == publication["total_weight"] <= binding["budget"]["max_weight"]
            and len(receipts) <= binding["budget"]["max_requests"], "SCAN_BUDGET")
    return first, receipts


def rebuild_publication(db, row, publication):
    """Verify the durable source and reproduce both qualification passes."""
    binding = json.loads(row["scope"])
    symbols = parse_symbols(binding.get("symbols", SYMBOLS))
    first, receipts = read_receipts(db, row, publication, binding)
    initial_limits(receipts[1])
    stamp = Sample(**publication["observed_before_publish"])
    check_elapsed(receipts[-1].received, stamp, TIMING_MODEL)
    require(stamp.mono_ms - receipts[0].sent.mono_ms <= TIMING_MODEL.scan_timeout_ms, "SCAN_DEADLINE")
    closing = bracket(receipts[-1])
    errors = {}
    cutoff, earlier, _ = build_markets(receipts, first, closing, stamp, symbols, errors=errors)
    require(errors == publication.get("symbol_errors", {}), "PUBLICATION_SYMBOL_RESULT")
    durable = Sample(**json.loads(row["durable_stamp"]))
    check_elapsed(stamp, durable, TIMING_MODEL)
    require(durable.mono_ms - receipts[0].sent.mono_ms <= TIMING_MODEL.scan_timeout_ms, "SCAN_DEADLINE")
    _, visible, markets = build_markets(receipts, first, closing, durable, symbols, errors={})
    require(cutoff == publication["bar_cutoff_ms"] and earlier == publication["as_of_ms"]
            and visible == row["visible_ms"], "PUBLICATION_CLOCK")
    return first, closing, receipts, cutoff, visible, markets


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


class CausalAdapter:
    def __init__(self, path, *, lineage_origin=None):
        self.path = Path(path).absolute()
        self.lineage_origin = lineage_origin

    def qualified_symbols(self, scan=None):
        with read_store(self.path) as db:
            row = publication_row(db, scan, None)
            if row is None:
                raise DecisionError("NO_DURABLE_PUBLICATION_AS_OF")
            _, (_, _, _, _, _, markets) = self._validated_publication(db, row)
            return tuple(markets)

    def rejected_reference(self, *, scan, as_of_ms):
        return None

    def read(self, symbol, *, scan=None, as_of_ms=None):
        if not is_symbol(symbol):
            raise DecisionError("UNQUALIFIED_SYMBOL")
        try:
            with read_store(self.path) as db:
                row = publication_row(db, scan, as_of_ms)
                if row is None:
                    raise DecisionError("NO_DURABLE_PUBLICATION_AS_OF")
                return self._market(db, row, symbol)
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

    def _market(self, db, row, symbol):
        publication, (_, _, receipts, cutoff, visible, markets) = self._validated_publication(db, row)
        origin = row["origin"]
        lane = ORIGINS[origin]
        if symbol not in markets:
            raise DecisionError("UNQUALIFIED_SYMBOL", symbol)
        parsed, context = markets[symbol]
        raw_frames = {(r.request.params.get("symbol"), r.request.params.get("interval")): r
                      for r in receipts if r.request.route == KLINES}
        bars = {}
        for name in INTERVALS:
            receipt = raw_frames[symbol, name]
            candles = parsed[name]
            prior = prior_candle_revisions(db, row, symbol, name, candles)
            bars[name] = tuple(
                admit_bar(candle, row_sha, receipt, visible, prior.get(candle.open_ms))
                for candle, row_sha in candles
            )
        source = {
            "schema": RECEIPT, "adapter": ADAPTER, "source_origin": origin, "source_lane": lane,
            "source_scan_id": row["scan"], "source_publication_sha256": row["sha256"],
            "source_published_venue_ms": visible, "bar_cutoff_venue_ms": cutoff,
            "source_lineage": digest([origin, str(self.path)]), "raw_receipts": publication["receipts"],
            "warnings": [QA, "NOT_GENUINE_MARKET"] if lane == QA else [],
        }
        return Market(symbol, visible, cutoff, source, bars, context, True)
