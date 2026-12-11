"""Phase 01 regressions for rate-window rollover, bootstrap, and CA admission."""

import errno
import json
from dataclasses import replace

import pytest
from loopback import serve_proxy, serve_venue
from support import CLI, fresh_dir, scope_document, via_pty, write_scope
from test_runtime import pki, result_from_pty, worker  # Reuse the sealed loopback PKI fixture.

from quant_core.cli import offline_scope, scan_result
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_transport.budget import MINUTE, BudgetLedger
from quant_transport.routes import INSTRUMENTS, TIME, SourceBlocked
from quant_transport.transport_v3 import pinned_context

__all__ = ['pki']


class HeaderFixture(FixtureTransport):
    def __init__(self, clock, headers=None, pause_before_second_ms=0):
        super().__init__(clock)
        self.headers = headers or {}
        self.pause_before_second_ms = pause_before_second_ms
        self.calls = []

    def send(self, spend, deadline):
        index = len(self.calls) + 1
        if index == 2:
            self.clock.advance(self.pause_before_second_ms)
        reply = super().send(spend, deadline)
        self.calls.append((spend.request.route, self.clock.venue_ms, self.clock.wall_ms))
        if index not in self.headers:
            return reply
        return replace(reply, headers={**reply.headers, "x-mbx-used-weight-1m": str(self.headers[index])})


def setup_scan(tmp_path, *, stage="S2_CANARY", venue_ms=1_735_689_720_000, wall_offset_ms=0, headroom=10):
    clock = FixtureClock(venue_ms)
    clock.wall_ms = venue_ms + wall_offset_ms
    state = fresh_dir(tmp_path, "state")
    ledger = BudgetLedger(state / "market_evidence.sqlite", clock=clock, boot="minimal-fix")
    scope = offline_scope(stage, clock)
    return clock, ledger, replace(scope, budget=replace(scope.budget, headroom_weight=headroom))


def telemetry(conn, event):
    return [json.loads(row[0]) for row in conn.execute("SELECT detail FROM telemetry WHERE code=?", (event,))]


@pytest.mark.parametrize("wall_offset_ms", [-230, 0, 230])
def test_utc_rollover_tolerates_clock_offset_without_releasing_usage(tmp_path, wall_offset_ms):
    clock, ledger, scope = setup_scan(tmp_path, venue_ms=1_735_689_659_850, wall_offset_ms=wall_offset_ms)
    wire = HeaderFixture(clock, {1: 10, 2: 2}, pause_before_second_ms=240)
    publication = collect(ledger, scope, wire, origin=ORIGIN_FIXTURE)
    assert publication["attempts"] == 2 and publication["retry"] == 0
    assert [call[0] for call in wire.calls] == [TIME, INSTRUMENTS]
    (_, first_venue, first_wall), (_, second_venue, second_wall) = wire.calls
    assert first_venue // MINUTE + 1 == second_venue // MINUTE
    assert (first_wall // MINUTE == second_wall // MINUTE) == (wall_offset_ms != 0)
    with ledger.connection() as db:
        row = db.execute("SELECT state,issue FROM runs WHERE id=?", (publication["scan"],)).fetchone()
        assert tuple(row) == ("COMPLETE", None)
        assert list(ledger._window(db, clock.sample(), MINUTE)) == [2, 2]
        assert ledger._get(db, "header_60000")[0] == 10
        assert ledger._get(db, "raw_header_60000")[0] == 2
        assert ledger._venue_usage(db, clock.sample(), MINUTE, 2) == 11
        expected = [{"header": 2, "previous": 10, "window_ms": MINUTE, "wall_ms": second_wall}]
        assert telemetry(db, "weight_header_rollover_boundary") == (expected if wall_offset_ms else [])
        assert telemetry(db, "weight_header_regression") == []


@pytest.mark.parametrize("drop", [2, 3])
def test_midwindow_regression_keeps_original_threshold_and_single_use(tmp_path, drop):
    clock, ledger, scope = setup_scan(tmp_path, venue_ms=1_735_689_670_000)
    wire = HeaderFixture(clock, {1: 10, 2: 10 - drop}, pause_before_second_ms=50)
    if drop == 2:
        result = collect(ledger, scope, wire, origin=ORIGIN_FIXTURE)
        assert result["attempts"] == 2 and result["retry"] == 0
    else:
        with pytest.raises(SourceBlocked, match="^WEIGHT_HEADER_REGRESSION$"):
            collect(ledger, scope, wire, origin=ORIGIN_FIXTURE)
    with pytest.raises(SourceBlocked, match="^RUN_ID_ALREADY_SPENT$"):
        collect(ledger, scope, wire, origin=ORIGIN_FIXTURE)
    assert len(wire.calls) == 2
    with ledger.connection() as db:
        row = db.execute("SELECT state,issue FROM runs").fetchone()
        assert tuple(row) == (("COMPLETE", None) if drop == 2 else ("FAILED", "WEIGHT_HEADER_REGRESSION"))
        assert telemetry(db, "weight_header_rollover_boundary") == []
        assert telemetry(db, "weight_header_regression") == [
            {"header": 10 - drop, "regression": drop, "window_ms": MINUTE},
        ]
        assert ledger._get(db, "header_60000")[0] == 10
        assert ledger._venue_usage(db, clock.sample(), MINUTE, 2) == 11


@pytest.mark.parametrize("headroom", [63, 64, 100])
def test_cold_start_excess_headroom_leaves_run_id_and_dispatch_unused(tmp_path, headroom):
    clock, ledger, scope = setup_scan(tmp_path, headroom=headroom)
    wire = HeaderFixture(clock)
    with pytest.raises(SourceBlocked) as failure:
        collect(ledger, scope, wire, origin=ORIGIN_FIXTURE)
    assert failure.value.code == "COLD_START_HEADROOM_EXCEEDS_BOOTSTRAP"
    assert failure.value.detail == "headroom_weight must be <= 62 until exchangeInfo initializes venue_limits"
    with ledger.connection() as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM debits").fetchone()[0] == 0
        assert ledger._get(db, "venue_limits") is None
    assert wire.calls == []
    corrected = replace(scope, budget=replace(scope.budget, headroom_weight=62))
    publication = collect(ledger, corrected, wire, origin=ORIGIN_FIXTURE)
    assert publication["run_id"] == scope.run_id and publication["attempts"] == 2


def test_bootstrap_headroom_62_allows_later_s3_with_headroom_100(tmp_path):
    clock, ledger, canary = setup_scan(tmp_path, headroom=62)
    wire = HeaderFixture(clock)
    first = collect(ledger, canary, wire, origin=ORIGIN_FIXTURE)
    assert scan_result(first)["market_status"] == "NOT_EVALUATED" and first["attempts"] == 2
    with ledger.connection() as db:
        assert ledger._get(db, "venue_limits") == {"60000": 2400}
    scope = offline_scope("S3_PLAN_A", clock)
    scope = replace(scope, budget=replace(scope.budget, headroom_weight=100))
    result = collect(ledger, scope, wire, origin=ORIGIN_FIXTURE)
    assert result["attempts"] == 39 and result["total_weight"] == 57 and result["retry"] == 0
    assert len(wire.calls) == 41


def test_ca_leaf_symlink_has_structured_error_and_zero_cli_connections(tmp_path, pki):
    ca, _ = pki
    vault = fresh_dir(tmp_path, "scope")
    leaf_link = vault / "ca-link.pem"
    leaf_link.symlink_to(ca)
    with serve_proxy(0, reply=b"HTTP/1.1 502 Refused\r\n\r\n") as proxy:
        doc = scope_document(leaf_link, proxy.server_address[1], stage="S2_CANARY")
        with pytest.raises(SourceBlocked) as failure:
            pinned_context(leaf_link, doc["ca_bundle_sha256"])
        assert failure.value.code == "CA_BUNDLE_OPEN_FAILED"
        assert isinstance(failure.value.__cause__, OSError) and failure.value.__cause__.errno == errno.ELOOP
        path = write_scope(vault / "scope.json", doc)
        code, output, token = via_pty([str(CLI), "scan", "--live", "--scope", str(path)])
        assert code == 2 and token is not None, output
        assert json.loads(output.strip().splitlines()[-1])["error"] == "CA_BUNDLE_OPEN_FAILED"
        assert proxy.records == []


def test_regular_pinned_pem_still_establishes_loopback_tls(tmp_path, pki):
    ca, leaves = pki
    vault = fresh_dir(tmp_path, "scope")
    state = fresh_dir(tmp_path, "state")
    with serve_venue(leaves["good"]) as venue, serve_proxy(venue.server_address[1]) as proxy:
        path = write_scope(vault / "scope.json", scope_document(ca, proxy.server_address[1], stage="S2_CANARY"))
        result = result_from_pty(via_pty(worker(path, state)))
        assert result["attempts"] == 2 and result["retry"] == 0
        assert len(proxy.records) == 2 and [call["route"] for call in venue.records] == [TIME, INSTRUMENTS]


def test_cold_start_first_response_overshoot_blocks_exchange_info(tmp_path):
    clock, ledger, scope = setup_scan(tmp_path, headroom=10)
    wire = HeaderFixture(clock, {1: 55})
    with pytest.raises(SourceBlocked, match="^SHARED_IP_HEADROOM_EXCEEDED$"):
        collect(ledger, scope, wire, origin=ORIGIN_FIXTURE)
    assert [call[0] for call in wire.calls] == [TIME]
    with ledger.connection() as db:
        assert db.execute("SELECT count(*) FROM publications").fetchone()[0] == 0
        assert ledger._get(db, "header_60000")[0] == 55
        assert ledger._get(db, "venue_limits") is None


@pytest.mark.parametrize(("stage", "attempts", "terminal_header", "next_blocked"), [
    ("S2_CANARY", 2, 55, False),
    ("S2_CANARY", 2, 595, True),
    ("S3_PLAN_A", 39, 595, True),
])
def test_terminal_overshoot_keeps_publication_and_enforces_next_effective_ceiling(
    tmp_path, stage, attempts, terminal_header, next_blocked,
):
    clock, ledger, scope = setup_scan(tmp_path, stage=stage)
    wire = HeaderFixture(clock, {attempts: terminal_header})
    pub = collect(ledger, scope, wire, origin=ORIGIN_FIXTURE)
    assert pub["attempts"] == attempts and pub["retry"] == 0
    with ledger.connection() as db:
        assert db.execute("SELECT state FROM runs").fetchone()[0] == "COMPLETE"
        assert db.execute("SELECT count(*) FROM publications").fetchone()[0] == 1
        assert ledger._get(db, "header_60000")[0] == terminal_header
        assert ledger._get(db, "venue_limits") == {"60000": 2400}
    followup = offline_scope("S2_CANARY", clock)
    next_wire = HeaderFixture(clock)
    if next_blocked:
        with pytest.raises(SourceBlocked, match="^SHARED_IP_HEADROOM_EXCEEDED$"):
            collect(ledger, followup, next_wire, origin=ORIGIN_FIXTURE)
        assert next_wire.calls == []
        clock.advance(MINUTE)
    else:
        # 55 exceeds the bootstrap ceiling, but still fits the now-initialized ceiling.
        next_wire.weight = terminal_header
    fresh = offline_scope("S2_CANARY", clock)
    assert collect(ledger, fresh, next_wire, origin=ORIGIN_FIXTURE)["attempts"] == 2
