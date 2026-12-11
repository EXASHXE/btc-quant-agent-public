"""Local rate counters, crash/boot recovery, and Decimal funding edge cases."""

import json
import os
from dataclasses import replace

import pytest
from support import fresh_dir

from quant_core.cli import offline_scope
from quant_core.fixtures import FixtureClock
from quant_core.model import HOUR, D, Market, Policy
from quant_core.normalize import observation
from quant_core.risk_v1 import funding_model
from quant_transport.budget import MINUTE, BudgetLedger, encode
from quant_transport.clock import Sample, VenueTime
from quant_transport.routes import (
    DEPTH,
    FUNDING,
    KLINES,
    OI_HISTORY,
    QUOTE,
    TIME,
    Request,
    SourceBlocked,
)
from quant_transport.scope import FundingPolicy
from quant_transport.transport_v3 import Reply


def ledger_fixture(tmp_path):
    state = fresh_dir(tmp_path, "budget")
    clock = FixtureClock(1_735_689_738_000)
    db = BudgetLedger(state / "market_evidence.sqlite", clock=clock, boot="boot-old")
    return clock, db, offline_scope("S3_PLAN_A", clock)


def debit(db, scan, scope, clock, request=None, *, weight=1, status=200, headers=None):
    spend = db.reserve(scan, scope, request or Request(TIME, {}))
    extra = {} if weight is None else {"x-mbx-used-weight-1m": str(weight)}
    db.receive(spend, Reply(status, {**extra, **(headers or {})}, b"{}"), clock.sample())
    return spend


@pytest.mark.parametrize(("header", "blocked"), [(14, False), (54, True)])
def test_shared_ip_budget_is_reconciled_without_reset(tmp_path, header, blocked):
    clock, db, scope = ledger_fixture(tmp_path)
    scan = db.claim(scope, "fixture")
    debit(db, scan, scope, clock, weight=header)
    with db.connection() as conn:
        entry = conn.execute("SELECT detail FROM telemetry WHERE code='external_weight_observed'").fetchone()
        assert json.loads(entry[0])["header"] == header
    if blocked:
        with pytest.raises(SourceBlocked, match="SHARED_IP_HEADROOM_EXCEEDED"):
            db.reserve(scan, scope, Request(TIME, {}))
    else:
        debit(db, scan, scope, clock, weight=header - 2)
        debit(db, scan, scope, clock, weight=header + 2)
        with db.connection() as conn:
            assert conn.execute("SELECT count(*) FROM telemetry WHERE code='weight_header_regression'").fetchone()[0] == 1
            assert json.loads(conn.execute("SELECT value FROM settings WHERE key='header_60000'").fetchone()[0])[0] == header + 2


@pytest.mark.parametrize("quote_header", [2, None, 40], ids=["lower", "absent", "higher"])
def test_bookticker_preserves_main_engine_weight_baseline(tmp_path, quote_header):
    clock, db, scope = ledger_fixture(tmp_path)
    scan = db.claim(scope, "fixture")
    depth = debit(db, scan, scope, clock, Request(DEPTH, {"symbol": "BTCUSDT", "limit": 5}), weight=32)
    clock.advance(1000)
    quote = debit(db, scan, scope, clock, Request(QUOTE, {"symbol": "BTCUSDT"}), weight=quote_header)

    with db.connection() as conn:
        weight, response = conn.execute("SELECT weight,response FROM debits WHERE id=?", (quote.seq,)).fetchone()
        assert weight == 2
        assert json.loads(response)["headers"] == (
            {} if quote_header is None else {"x-mbx-used-weight-1m": str(quote_header)}
        )
        assert db._get(conn, "raw_header_60000")[0] == 32
        assert db._get(conn, "header_60000")[:2] == [32, depth.seq]
        assert db._venue_usage(conn, clock.sample(), MINUTE, 4) == 34
        assert not conn.execute("SELECT 1 FROM telemetry WHERE code='weight_header_regression'").fetchone()
        observed = [json.loads(row[0])["header"] for row in conn.execute(
            "SELECT detail FROM telemetry WHERE code='external_weight_observed' ORDER BY id"
        )]
        assert observed == ([32, 40] if quote_header == 40 else [32])

    clock.advance(1000)
    closing = debit(db, scan, scope, clock, weight=35)
    with db.connection() as conn:
        assert db._get(conn, "raw_header_60000")[0] == 35
        assert db._get(conn, "header_60000")[:2] == [35, closing.seq]


def test_midwindow_regression_after_bookticker_still_blocks_time(tmp_path):
    clock, db, scope = ledger_fixture(tmp_path)
    scan = db.claim(scope, "fixture")
    debit(db, scan, scope, clock, Request(DEPTH, {"symbol": "BTCUSDT", "limit": 5}), weight=32)
    clock.advance(1000)
    debit(db, scan, scope, clock, Request(QUOTE, {"symbol": "BTCUSDT"}), weight=2)
    clock.advance(1000)
    with pytest.raises(SourceBlocked, match="^WEIGHT_HEADER_REGRESSION$"):
        debit(db, scan, scope, clock, weight=29)


def test_exchange_info_limit_and_rolling_limits_enforced(tmp_path):
    clock, db, scope = ledger_fixture(tmp_path)
    scan = db.claim(scope, "fixture")
    db.update_venue_limits({"60000": 12})
    debit(db, scan, scope, clock, weight=1)
    debit(db, scan, scope, clock, weight=2)
    with pytest.raises(SourceBlocked, match="VENUE_WEIGHT_LIMIT"):
        db.reserve(scan, scope, Request(TIME, {}))


def params(route, now):
    data = {"symbol": "BTCUSDT", "limit": 5, "startTime": now - 300_000, "endTime": now}
    if route == OI_HISTORY:
        data["period"] = "5m"
    return data


@pytest.mark.parametrize("funding_header", [None, 12], ids=["absent", "present"])
def test_funding_weight_header_is_optional(tmp_path, funding_header):
    clock, db, scope = ledger_fixture(tmp_path)
    scope = replace(scope, funding=replace(scope.funding, assumed_debit_d=7))
    scan = db.claim(scope, "fixture")
    initial = debit(db, scan, scope, clock, weight=3)
    request = Request(FUNDING, params(FUNDING, clock.venue_ms))
    funding = debit(db, scan, scope, clock, request, weight=funding_header,
                    headers={"content-type": "application/json"})

    with db.connection() as conn:
        charged = conn.execute("SELECT weight,family FROM debits WHERE id=?", (funding.seq,)).fetchone()
        assert tuple(charged) == (scope.funding.assumed_debit_d, "FUNDING_SHARED")
        observed = [3, initial.seq] if funding_header is None else [funding_header, funding.seq]
        assert db._get(conn, "header_60000")[:2] == observed

    subsequent = debit(db, scan, scope, clock, weight=13)
    with db.connection() as conn:
        assert db._get(conn, "header_60000")[:2] == [13, subsequent.seq]


def test_funding_rejects_present_but_invalid_weight_header(tmp_path):
    clock, db, scope = ledger_fixture(tmp_path)
    scan = db.claim(scope, "fixture")
    request = Request(FUNDING, params(FUNDING, clock.venue_ms))
    with pytest.raises(SourceBlocked, match="WEIGHT_HEADER_MISSING_OR_INVALID"):
        debit(db, scan, scope, clock, request, weight="")


def test_klines_still_requires_weight_header(tmp_path):
    clock, db, scope = ledger_fixture(tmp_path)
    scan = db.claim(scope, "fixture")
    boundary = clock.venue_ms // 300_000 * 300_000
    request = Request(KLINES, {"symbol": "BTCUSDT", "interval": "5m", "limit": 1,
                               "startTime": boundary, "endTime": boundary})
    with pytest.raises(SourceBlocked, match="WEIGHT_HEADER_MISSING_OR_INVALID"):
        debit(db, scan, scope, clock, request, weight=None)


@pytest.mark.parametrize(("route", "family", "cap"),
                         [(OI_HISTORY, "OI_HISTORY", 1000), (FUNDING, "FUNDING_SHARED", 500)])
def test_independent_family_boundary(tmp_path, route, family, cap):
    clock, db, scope = ledger_fixture(tmp_path)
    scan = db.claim(scope, "fixture")
    request = Request(route, params(route, clock.venue_ms))
    stamp = clock.sample()
    with db.connection(write=True) as conn:
        # Seed recently completed charges outside the 60s rolling window.
        cursor = conn.execute(
            "INSERT INTO runs(run_id,scope_sha,stage,origin,scope,started_ms,state) VALUES (?,?,?,?,?,?,'COMPLETE')",
            ("historical", scope.sha256, "S3_PLAN_A", "fixture", "{}", stamp.wall_ms - 70_000),
        )
        previous = cursor.lastrowid
        conn.executemany(
            "INSERT INTO debits(scan,route,request,weight,family,boot,wall,mono,response,raw) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(previous, route, encode(request.data()), 0 if route == OI_HISTORY else 5, family, db.boot,
              stamp.wall_ms - 70_000, stamp.mono_ms - 70_000, "{}", b"{}")] * (cap - 1),
        )
    spend = debit(db, scan, scope, clock, request, weight=None)
    assert spend.weight == (0 if route == OI_HISTORY else 5)
    with pytest.raises(SourceBlocked, match="FAMILY_REQUEST_CAP"):
        db.reserve(scan, scope, request)
    other = FUNDING if route == OI_HISTORY else OI_HISTORY
    debit(db, scan, scope, clock, Request(other, params(other, clock.venue_ms)),
          weight=None if other == OI_HISTORY else 5)


@pytest.mark.parametrize("status", [403, 418, 451])
def test_sticky_stop_persists_even_after_boot_and_long_wait(tmp_path, status):
    clock, db, scope = ledger_fixture(tmp_path)
    scan = db.claim(scope, "fixture")
    with pytest.raises(SourceBlocked, match="STICKY_VENUE_STOP"):
        debit(db, scan, scope, clock, status=status)
    clock.advance(2 * 86_400_000)
    booted = BudgetLedger(db.path, clock=clock, boot="boot-new")
    with pytest.raises(SourceBlocked, match="STICKY_VENUE_STOP"):
        booted.claim(offline_scope("S2_CANARY", clock), "fixture")


def test_cooldown_across_reboot_expires_without_weight_pileup(tmp_path):
    clock, db, scope = ledger_fixture(tmp_path)
    scan = db.claim(scope, "fixture")
    with pytest.raises(SourceBlocked, match="VENUE_COOLDOWN"):
        debit(db, scan, scope, clock, status=429, headers={"retry-after": "120"})
    clock.advance(70_000)
    clock.monotonic_ms = 20
    booted = BudgetLedger(db.path, clock=clock, boot="boot-new")
    with pytest.raises(SourceBlocked, match="VENUE_COOLDOWN"):
        booted.claim(offline_scope("S2_CANARY", clock), "fixture")
    clock.advance(55_000)
    new_scope = offline_scope("S2_CANARY", clock)
    attempt = booted.claim(new_scope, "fixture")
    debit(booted, attempt, new_scope, clock)
    with booted.connection() as conn:
        assert booted._window(conn, clock.sample(), 60_000)[0] == 1


def test_durable_abrupt_exit_spend_disallows_run_replay(tmp_path):
    clock, db, scope = ledger_fixture(tmp_path)
    pid = os.fork()
    if pid == 0:
        scan = db.claim(scope, "fixture")
        db.reserve(scan, scope, Request(TIME, {}))
        os._exit(91)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 91
    db = BudgetLedger(db.path, clock=clock, boot=db.boot)
    with pytest.raises(SourceBlocked, match="RUN_ID_ALREADY_SPENT"):
        db.claim(scope, "fixture")
    with db.connection() as conn:
        state, pending = conn.execute(
            "SELECT r.state,d.response FROM runs r JOIN debits d ON r.id=d.scan"
        ).fetchone()
        assert state == "CLAIMED" and pending is None
    next_scope = offline_scope("S2_CANARY", clock)
    db.claim(next_scope, "fixture")
    with db.connection() as conn:
        assert conn.execute("SELECT state FROM runs WHERE run_id=?", (scope.run_id,)).fetchone()[0] == "ABANDONED"


def test_ceiling_upgrade_audits_prior_version_and_durable_single_wire_dispatch(tmp_path):
    clock, db, base = ledger_fixture(tmp_path)
    scope = replace(base, budget=replace(base.budget, max_weight=64))
    scan = db.claim(scope, "fixture")
    spend = db.reserve(scan, scope, Request(TIME, {}))
    db.begin_wire(spend, scope)
    with pytest.raises(SourceBlocked, match="SPEND_REQUIRED_OR_ALREADY_SENT"):
        db.begin_wire(spend, scope)
    newer = offline_scope("S3_PLAN_A", clock)
    db.claim(newer, "fixture")
    with db.connection() as conn:
        detail = json.loads(conn.execute("SELECT detail FROM telemetry WHERE code='scope_ceiling_changed' "
                                         "ORDER BY id DESC LIMIT 1").fetchone()[0])
        assert detail["prior"]["max_weight"] == 64 and detail["current"]["max_weight"] == 240


@pytest.mark.parametrize(("interval", "jitter", "special", "expected"),
                         [(1, 15, False, 1), (4, 15, False, 4), (8, 15, False, 8), (24, 15, False, 24),
                          (2, 15, False, None), (8, 15, True, None)])
def test_funding_cadence_buckets_exact_decimal_and_never_promotes_special(interval, jitter, special, expected):
    now = 1_735_689_720_000
    rows = [{"fundingRateType": "Regular" if not special or i != 1 else "Special",
             "source_ms": now - (3 - i) * interval * HOUR + (i % 2) * jitter} for i in range(3)]
    market = Market("BTCUSDT", now, now, {}, {}, {
        "funding": {"values": {"rows": rows}, "receipt_id": 1}, "mark": {"receipt_id": 2},
    }, True)
    mark = {"nextFundingTime": now + HOUR, "lastFundingRate": "0.00030", "markPrice": "100001.01"}
    cost, proof, issue = funding_model(mark, market, 1, D("100000.00"), Policy())
    assert proof["inferred_cadence_ms"] == (expected * HOUR if expected else None)
    assert issue == (None if expected else "FUNDING_CADENCE_UNESTABLISHED")
    assert cost == D("100001.01") * D("0.00030") * proof["modeled_crossings"]


def test_funding_parser_preserves_unknown_regular_special_and_optional_mark():
    now = 1_735_689_720_000
    request = Request(FUNDING, params(FUNDING, now))
    _, result = observation(request, [
        {"symbol": "BTCUSDT", "fundingTime": now - 3, "fundingRate": "0.00002", "rateType": "Regular", "markPrice": ""},
        {"symbol": "BTCUSDT", "fundingTime": now - 2, "fundingRate": "0.00003", "rateType": "Special", "markPrice": "99.1"},
        {"symbol": "BTCUSDT", "fundingTime": now - 1, "fundingRate": "0.00004"},
    ], "BTCUSDT")
    assert [r["fundingRateType"] for r in result["rows"]] == ["Regular", "Special", "UNKNOWN"]
    assert [r["markPrice"] for r in result["rows"]] == [None, D("99.1"), None]


def test_two_edge_clock_witnesses_widen_50ms_without_relaxing_wall_step():
    start = Sample(20_000, 10_000)
    first = VenueTime.bracket(start, Sample(20_005, 10_005), 20_000)
    other = VenueTime.bracket(Sample(20_055, 10_055), Sample(20_060, 10_060), 20_015)
    assert first.reconcile(other).lower_ms <= other.upper_ms + 50
    bad = VenueTime.bracket(Sample(20_300, 10_300), Sample(20_305, 10_305), 20_020)
    with pytest.raises(SourceBlocked, match="CLOCK_BRACKETS_DISAGREE"):
        first.reconcile(bad)


def test_official_evidence_and_owner_policy_are_distinct():
    valid = {"provenance": "OFFICIAL_VENDOR_DOCUMENTED_WEIGHT", "assumed_debit_d": 3,
             "official_evidence_sha256": "a" * 64, "owner_policy_note": None}
    assert FundingPolicy.parse(valid).assumed_debit_d == 3
    with pytest.raises(SourceBlocked, match="OFFICIAL_FUNDING_EVIDENCE_REQUIRED"):
        FundingPolicy.parse({**valid, "official_evidence_sha256": None})
