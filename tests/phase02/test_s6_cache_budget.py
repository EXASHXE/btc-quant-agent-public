"""Offline tests for C01 (RC2 route/weight contracts) and C02 (budget & plan_chunks)."""

from __future__ import annotations

import json
import socket
import uuid
from hashlib import sha256

import pytest

from quant_core.collector import CANARY, ORIGIN_FIXTURE, collect, completed_end, plan_a
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.rolling_cache import CacheError, plan_chunks
from quant_transport.budget import BudgetLedger, encode
from quant_transport.routes import (
    DEPTH,
    DEPTH_WEIGHTS,
    FUNDING,
    FUNDING_WINDOW_MS,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    OI,
    OI_HISTORY,
    OI_PERIOD_MS,
    QUOTE,
    SYMBOLS,
    TICKER,
    TIME,
    Request,
    SourceBlocked,
)
from quant_transport.scope import Budget, FundingPolicy, Scope, TransportProfile, personal_scope
from quant_transport.transport_v3 import Reply, TransportV3


@pytest.fixture(autouse=True)
def block_all_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("OFFLINE_TEST_FORBIDS_SOCKET_OR_WIRE")

    monkeypatch.setattr(socket, "socket", _forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", _forbidden)
    monkeypatch.setattr(TransportV3, "send", _forbidden)


def _offline_scope(
    clock: FixtureClock,
    *,
    stage: str = "S3_PLAN_A",
    max_requests: int = 39,
    max_weight: int = 240,
    rolling_requests: int = 80,
    rolling_weight: int = 600,
    headroom_weight: int = 10,
    funding_debit: int = 5,
) -> Scope:
    now = clock.sample().wall_ms
    ident = f"c02-{uuid.uuid4().hex}"
    return Scope(
        stage=stage,
        run_id=ident,
        not_before_ms=now - 1,
        expires_ms=now + 60_001,
        transport_profile=TransportProfile("DIRECT", None),
        ca_bundle_path=None,
        ca_bundle_sha256="0" * 64,
        funding=FundingPolicy(
            "OWNER_EMPIRICAL_CONSERVATIVE_CAP",
            funding_debit,
            None,
            "Offline C02 test scope",
        ),
        budget=Budget(
            max_requests=max_requests,
            max_weight=max_weight,
            rolling_requests=rolling_requests,
            rolling_weight=rolling_weight,
            headroom_weight=headroom_weight,
        ),
        sha256=sha256(ident.encode()).hexdigest(),
    )


def _debit(
    ledger: BudgetLedger,
    scan: int,
    scope: Scope,
    clock: FixtureClock,
    request: Request | None = None,
    *,
    weight: int | None = 1,
    status: int = 200,
    headers: dict[str, str] | None = None,
):
    spend = ledger.reserve(scan, scope, request or Request(TIME, {}))
    extra = {} if weight is None else {"x-mbx-used-weight-1m": str(weight)}
    ledger.receive(spend, Reply(status, {**extra, **(headers or {})}, b"{}"), clock.sample())
    return spend


# ---------------------------------------------------------------------------
# C01: RC2 routes, weights, parameter/window/host/verb boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "expected_weight"),
    [(1, 1), (99, 1), (100, 2), (499, 2), (500, 5), (1000, 5), (1001, 10), (1500, 10)],
)
@pytest.mark.parametrize("frame", tuple(INTERVALS))
def test_c01_kline_weight_tiers_and_inclusive_open_bounds(
    frame: str, limit: int, expected_weight: int
) -> None:
    width = INTERVALS[frame]
    start = 1_735_689_600_000 // width * width
    end = start + (limit - 1) * width
    req = Request(
        KLINES,
        {
            "symbol": "BTCUSDT",
            "interval": frame,
            "startTime": start,
            "endTime": end,
            "limit": limit,
        },
    )
    weight, raw = req.validate(5)
    assert weight == expected_weight
    assert raw.startswith(b"GET /fapi/v1/klines?")
    assert b"Host: fapi.binance.com\r\n" in raw


def test_c01_kline_rejects_limit_1501_exclusive_close_and_invalid_forms() -> None:
    width = INTERVALS["5m"]
    start = 1_735_689_600_000

    # limit=1501 exceeds max 1500
    over = Request(
        KLINES,
        {
            "symbol": "BTCUSDT",
            "interval": "5m",
            "startTime": start,
            "endTime": start + 1500 * width,
            "limit": 1501,
        },
    )
    with pytest.raises(SourceBlocked, match="FORBIDDEN_KLINE_WINDOW"):
        over.validate(1)

    # endTime = close_ms (exclusive) instead of inclusive open_ms fails alignment / count
    close_end = Request(
        KLINES,
        {
            "symbol": "BTCUSDT",
            "interval": "5m",
            "startTime": start,
            "endTime": start + 32 * width,
            "limit": 32,
        },
    )
    with pytest.raises(SourceBlocked, match="FORBIDDEN_KLINE_WINDOW"):
        close_end.validate(1)

    bad_cases = [
        ("FORBIDDEN_LIMIT", {"limit": 0, "endTime": start}),
        ("FORBIDDEN_LIMIT", {"limit": True, "endTime": start}),
        ("FORBIDDEN_TIME_WINDOW", {"startTime": 0, "endTime": start}),
        ("FORBIDDEN_TIME_WINDOW", {"startTime": start + width, "endTime": start, "limit": 1}),
        ("FORBIDDEN_TIME_WINDOW", {"endTime": 2**63}),
        ("FORBIDDEN_TIME_WINDOW", {"startTime": True}),
        ("FORBIDDEN_INTERVAL", {"interval": "3m"}),
        ("FORBIDDEN_KLINE_WINDOW", {"startTime": start + 1, "endTime": start + 1}),
        ("FORBIDDEN_SYMBOL", {"symbol": "DOGEUSDT"}),
    ]
    base = {
        "symbol": "BTCUSDT",
        "interval": "5m",
        "startTime": start,
        "endTime": start,
        "limit": 1,
    }
    for code, patch in bad_cases:
        with pytest.raises(SourceBlocked, match=code):
            Request(KLINES, {**base, **patch}).validate(1)


def test_c01_oi_history_funding_depth_fixed_and_transport_boundaries() -> None:
    now = 1_735_689_600_000

    # OI history: max valid limit=500 and span=5*300_000, weight=0
    oi_ok = Request(
        OI_HISTORY,
        {
            "symbol": "ETHUSDT",
            "period": "5m",
            "startTime": now - 5 * OI_PERIOD_MS,
            "endTime": now,
            "limit": 500,
        },
    )
    assert oi_ok.validate(5)[0] == 0

    for bad_patch in (
        {"limit": 501},
        {"startTime": now - 5 * OI_PERIOD_MS - 1},
        {"period": "15m"},
    ):
        with pytest.raises(SourceBlocked, match="FORBIDDEN_OI_WINDOW"):
            Request(OI_HISTORY, {**oi_ok.params, **bad_patch}).validate(5)

    # Funding rate: max valid limit=1000 and span=259_200_000, weight=d
    fund_ok = Request(
        FUNDING,
        {
            "symbol": "SOLUSDT",
            "startTime": now - FUNDING_WINDOW_MS,
            "endTime": now,
            "limit": 1000,
        },
    )
    assert fund_ok.validate(7)[0] == 7
    for bad_patch, bad_d in (
        ({"limit": 1001}, 5),
        ({"startTime": now - FUNDING_WINDOW_MS - 1}, 5),
        ({}, 0),
        ({}, True),
    ):
        with pytest.raises(SourceBlocked, match="FORBIDDEN_FUNDING_WINDOW_OR_DEBIT"):
            Request(FUNDING, {**fund_ok.params, **bad_patch}).validate(bad_d)

    # Depth weight map
    for limit, expected_w in DEPTH_WEIGHTS.items():
        assert Request(DEPTH, {"symbol": "BTCUSDT", "limit": limit}).validate(1)[0] == expected_w
    for bad_limit in (1, 15, 25, 250, 1500):
        with pytest.raises(SourceBlocked, match="FORBIDDEN_DEPTH_LIMIT"):
            Request(DEPTH, {"symbol": "BTCUSDT", "limit": bad_limit}).validate(1)
    with pytest.raises(SourceBlocked, match="FORBIDDEN_LIMIT"):
        Request(DEPTH, {"symbol": "BTCUSDT", "limit": True}).validate(1)

    # Fixed routes
    assert Request(TIME, {}).validate(1)[0] == 1
    assert Request(INSTRUMENTS, {}).validate(1)[0] == 1
    assert Request(TICKER, {"symbol": "BTCUSDT"}).validate(1)[0] == 1
    assert Request(QUOTE, {"symbol": "BTCUSDT"}).validate(1)[0] == 2
    assert Request(OI, {"symbol": "BTCUSDT"}).validate(1)[0] == 1
    assert Request(MARK, {"symbol": "BTCUSDT"}).validate(1)[0] == 1

    # Host, port, verb, route, and query-key rejections
    with pytest.raises(SourceBlocked, match="FORBIDDEN_ROUTE"):
        Request(TIME, {}, method="POST").validate(1)
    with pytest.raises(SourceBlocked, match="FORBIDDEN_ROUTE"):
        Request("/fapi/v1/order", {"symbol": "BTCUSDT"}).validate(1)
    with pytest.raises(SourceBlocked, match="ORIGIN_NOT_APPROVED"):
        Request(TIME, {}, host="api.binance.com").validate(1)
    with pytest.raises(SourceBlocked, match="ORIGIN_NOT_APPROVED"):
        Request(TIME, {}, port=80).validate(1)
    with pytest.raises(SourceBlocked, match="ORIGIN_NOT_APPROVED"):
        Request(TIME, {}, port=True).validate(1)
    with pytest.raises(SourceBlocked, match="FORBIDDEN_QUERY"):
        Request(TIME, {"extra": 1}).validate(1)
    with pytest.raises(SourceBlocked, match="FORBIDDEN_QUERY"):
        Request(TICKER, {}).validate(1)


# ---------------------------------------------------------------------------
# C02: Plan A, Budget.parse, BudgetLedger guards, and offline plan_chunks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("d", [1, 5, 10, 50])
def test_c02_plan_a_exact_call_count_weight_and_canary(tmp_path, d: int) -> None:
    cutoff = 1_735_689_720_000
    assert len(CANARY) == 2
    assert sum(r.validate(d)[0] for r in CANARY) == 2

    full = (*CANARY, *plan_a(cutoff))
    assert len(full) == 39
    assert sum(r.validate(d)[0] for r in full) == 42 + 3 * d

    kline_reqs = [r for r in full if r.route == KLINES]
    assert len(kline_reqs) == 15
    for req in kline_reqs:
        frame = str(req.params["interval"])
        width = INTERVALS[frame]
        end = completed_end(frame, cutoff)
        count = {"1d": 64, "4h": 96, "1h": 168, "15m": 64, "5m": 64}[frame]
        assert req.params["limit"] == count
        assert req.params["startTime"] == end - count * width
        assert req.params["endTime"] == end - width

    state = tmp_path / "offline_collect"
    state.mkdir(mode=0o700)
    clock = FixtureClock(cutoff)
    ledger = BudgetLedger(state / "ledger.sqlite", clock=clock, boot="c02")
    scope = _offline_scope(clock, stage="S3_PLAN_A", funding_debit=d)
    pub = collect(ledger, scope, FixtureTransport(clock), origin=ORIGIN_FIXTURE)
    assert pub["attempts"] == 39
    assert pub["total_weight"] == 42 + 3 * d


def test_c02_budget_parse_bounds_and_canary_narrowing(tmp_path) -> None:
    valid = {
        "max_requests": 39,
        "max_weight": 240,
        "rolling_60s": {"requests": 39, "weight": 241},
        "headroom_weight": 1,
    }
    parsed = Budget.parse(valid)
    assert (parsed.max_requests, parsed.max_weight, parsed.headroom_weight) == (39, 240, 1)
    assert Budget.parse({
        "max_requests": 2,
        "max_weight": 2,
        "rolling_60s": {"requests": 600, "weight": 600},
        "headroom_weight": 598,
    }).headroom_weight == 598

    bad_payloads = [
        ("INVALID_SCAN_REQUEST_CAP", {**valid, "max_requests": 1}),
        ("INVALID_SCAN_REQUEST_CAP", {**valid, "max_requests": 40}),
        ("INVALID_SCAN_WEIGHT_CAP", {**valid, "max_weight": 1}),
        ("INVALID_SCAN_WEIGHT_CAP", {**valid, "max_weight": 241}),
        ("INVALID_ROLLING_REQUEST_CAP", {**valid, "rolling_60s": {"requests": 38, "weight": 241}}),
        ("INVALID_ROLLING_REQUEST_CAP", {**valid, "rolling_60s": {"requests": 601, "weight": 241}}),
        ("INVALID_ROLLING_WEIGHT_CAP", {**valid, "rolling_60s": {"requests": 39, "weight": 239}}),
        ("INVALID_ROLLING_WEIGHT_CAP", {**valid, "rolling_60s": {"requests": 39, "weight": 601}}),
        ("HEADROOM_REQUIRED", {**valid, "headroom_weight": 0}),
        ("HEADROOM_REQUIRED", {**valid, "headroom_weight": 600}),
        ("HEADROOM_EXCEEDS_CAPACITY", {**valid, "rolling_60s": {"requests": 39, "weight": 240}}),
    ]
    for code, payload in bad_payloads:
        with pytest.raises(SourceBlocked, match=code):
            Budget.parse(payload)

    state = tmp_path / "personal"
    state.mkdir(mode=0o700)
    cfg = state / "config.json"
    scope = personal_scope(cfg, "S2_CANARY", 1_735_689_720_000)
    assert (scope.budget.max_requests, scope.budget.max_weight) == (2, 2)


def test_c02_cold_margin_rolling_family_pending_failed_stop_and_cooldown(tmp_path) -> None:
    state = tmp_path / "ledger_state"
    state.mkdir(mode=0o700)

    # Cold start margin: headroom 62 passes (2 <= 64-62), headroom 63 fails
    clock = FixtureClock(1_735_689_720_000)
    ledger = BudgetLedger(state / "cold.sqlite", clock=clock, boot="boot-1")
    ok_scope = _offline_scope(
        clock, stage="S2_CANARY", max_requests=2, max_weight=2, rolling_weight=64, headroom_weight=62
    )
    bad_scope = _offline_scope(
        clock, stage="S2_CANARY", max_requests=2, max_weight=2, rolling_weight=65, headroom_weight=63
    )
    with pytest.raises(SourceBlocked, match="COLD_START_HEADROOM_EXCEEDS_BOOTSTRAP"):
        ledger.claim(bad_scope, "fixture")
    scan = ledger.claim(ok_scope, "fixture")

    # Exact rolling cap, +1 fail, and expiration at 60000ms (strictly newer > now - 60000)
    _debit(ledger, scan, ok_scope, clock, weight=1)
    _debit(ledger, scan, ok_scope, clock, weight=2)
    clock.advance(59_999)
    with pytest.raises(SourceBlocked, match="SCAN_BUDGET"):
        ledger.reserve(scan, ok_scope, Request(TIME, {}))

    next_scope = _offline_scope(
        clock, max_requests=10, max_weight=10, rolling_requests=2, rolling_weight=64, headroom_weight=62
    )
    scan2 = ledger.claim(next_scope, "fixture")
    with pytest.raises(SourceBlocked, match="ROLLING_REQUEST_CAP"):
        ledger.reserve(scan2, next_scope, Request(TIME, {}))

    clock.advance(1)  # total 60_000ms since first two debits -> expired
    _debit(ledger, scan2, next_scope, clock, weight=1)

    # Pending dispatch blocks subsequent reserve
    w_scope = _offline_scope(
        clock, max_requests=10, max_weight=10, rolling_requests=10, rolling_weight=64, headroom_weight=62
    )
    scan3 = ledger.claim(w_scope, "fixture")
    pending_spend = ledger.reserve(scan3, w_scope, Request(TIME, {}))
    with pytest.raises(SourceBlocked, match="INCOMPLETE_PRIOR_DISPATCH"):
        ledger.reserve(scan3, w_scope, Request(TIME, {}))
    # Failed HTTP 500 still consumes its debit permanently
    with pytest.raises(SourceBlocked, match="VENUE_HTTP_STATUS"):
        ledger.receive(pending_spend, Reply(500, {}, b"{}"), clock.sample())
    with pytest.raises(SourceBlocked, match="ROLLING_WEIGHT_CAP"):
        ledger.reserve(scan3, w_scope, Request(TIME, {}))

    # Family caps: OI_HISTORY 1000 at weight 0, FUNDING_SHARED 500
    clock.advance(61_000)
    fam_ledger = BudgetLedger(state / "family.sqlite", clock=clock, boot="boot-1")
    fam_scope = _offline_scope(clock, max_requests=39, max_weight=240, rolling_weight=600, headroom_weight=10)
    fscan = fam_ledger.claim(fam_scope, "fixture")
    oi_req = Request(
        OI_HISTORY,
        {
            "symbol": "BTCUSDT",
            "period": "5m",
            "startTime": clock.venue_ms - 300_000,
            "endTime": clock.venue_ms,
            "limit": 5,
        },
    )
    fund_req = Request(
        FUNDING,
        {
            "symbol": "BTCUSDT",
            "startTime": clock.venue_ms - 300_000,
            "endTime": clock.venue_ms,
            "limit": 5,
        },
    )
    stamp = clock.sample()
    with fam_ledger.connection(write=True) as conn:
        hist_id = conn.execute(
            "INSERT INTO runs(run_id,scope_sha,stage,origin,scope,started_ms,state) "
            "VALUES (?,?,?,?,?,?,'COMPLETE')",
            ("hist-fam", fam_scope.sha256, "S3_PLAN_A", "fixture", "{}", stamp.wall_ms - 120_000),
        ).lastrowid
        conn.executemany(
            "INSERT INTO debits(scan,route,request,weight,family,boot,wall,mono,response,raw) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(hist_id, OI_HISTORY, encode(oi_req.data()), 0, "OI_HISTORY", "boot-1",
              stamp.wall_ms - 120_000, stamp.mono_ms - 120_000, "{}", b"{}")] * 999
            + [(hist_id, FUNDING, encode(fund_req.data()), 5, "FUNDING_SHARED", "boot-1",
                stamp.wall_ms - 120_000, stamp.mono_ms - 120_000, "{}", b"{}")] * 499,
        )
    assert _debit(fam_ledger, fscan, fam_scope, clock, oi_req, weight=None).weight == 0
    with pytest.raises(SourceBlocked, match="FAMILY_REQUEST_CAP"):
        fam_ledger.reserve(fscan, fam_scope, oi_req)
    assert _debit(fam_ledger, fscan, fam_scope, clock, fund_req, weight=None).weight == 5
    with pytest.raises(SourceBlocked, match="FAMILY_REQUEST_CAP"):
        fam_ledger.reserve(fscan, fam_scope, fund_req)

    # 429 cooldown and sticky 403/418/451 stop
    cd_ledger = BudgetLedger(state / "cooldown.sqlite", clock=clock, boot="boot-1")
    cd_scope = _offline_scope(clock, stage="S2_CANARY", max_requests=2, max_weight=2)
    cd_scan = cd_ledger.claim(cd_scope, "fixture")
    with pytest.raises(SourceBlocked, match="VENUE_COOLDOWN"):
        _debit(cd_ledger, cd_scan, cd_scope, clock, status=429, headers={"retry-after": "60"})
    with pytest.raises(SourceBlocked, match="VENUE_COOLDOWN"):
        cd_ledger.claim(_offline_scope(clock, stage="S2_CANARY", max_requests=2, max_weight=2), "fixture")
    clock.advance(60_000)
    cd_ledger.claim(_offline_scope(clock, stage="S2_CANARY", max_requests=2, max_weight=2), "fixture")

    for status in (403, 418, 451):
        st_ledger = BudgetLedger(state / f"stop_{status}.sqlite", clock=clock, boot="boot-1")
        st_scope = _offline_scope(clock, stage="S2_CANARY", max_requests=2, max_weight=2)
        st_scan = st_ledger.claim(st_scope, "fixture")
        with pytest.raises(SourceBlocked, match="STICKY_VENUE_STOP"):
            _debit(st_ledger, st_scan, st_scope, clock, status=status)
        clock.advance(86_400_000)
        with pytest.raises(SourceBlocked, match="STICKY_VENUE_STOP"):
            st_ledger.claim(_offline_scope(clock, stage="S2_CANARY", max_requests=2, max_weight=2), "fixture")


def test_c02_plan_chunks_caps_sparse_spans_and_2016_4032_counts() -> None:
    width = INTERVALS["5m"]
    t0 = 1_735_689_600_000

    # 0 chunks
    assert plan_chunks("BTCUSDT", "5m", (), max_requests=2, max_weight=10) == ()
    assert plan_chunks("BTCUSDT", "5m", ((t0, t0 + 10 * width),), max_requests=0, max_weight=10) == ()
    assert plan_chunks("BTCUSDT", "5m", ((t0, t0 + 10 * width),), max_requests=2, max_weight=0) == ()
    assert plan_chunks("BTCUSDT", "5m", ((t0, t0 + 100 * width),), max_requests=2, max_weight=1) == ()

    # 1 chunk via max_requests=1 or max_weight=2
    c1 = plan_chunks("BTCUSDT", "5m", ((t0, t0 + 1000 * width),), max_requests=1, max_weight=10)
    assert len(c1) == 1
    assert c1[0].params == {
        "symbol": "BTCUSDT",
        "interval": "5m",
        "startTime": t0,
        "endTime": t0 + 498 * width,
        "limit": 499,
    }
    assert c1[0].validate(1)[0] == 2

    # Global cap of 2 chunks even when max_requests=10, max_weight=100
    c2 = plan_chunks("ETHUSDT", "5m", ((t0, t0 + 2016 * width),), max_requests=10, max_weight=100)
    assert len(c2) == 2
    assert c2[0].params["startTime"] == t0
    assert c2[0].params["endTime"] == t0 + 498 * width
    assert c2[1].params["startTime"] == t0 + 499 * width
    assert c2[1].params["endTime"] == t0 + 997 * width
    assert sum(r.validate(1)[0] for r in c2) == 4

    # Sparse spans visited oldest-first even if supplied unsorted; stop before exceeding max_weight
    s_late = (t0 + 600 * width, t0 + 700 * width)  # 100 bars -> weight 2
    s_early = (t0, t0 + 10 * width)  # 10 bars -> weight 1
    sparse = plan_chunks("SOLUSDT", "5m", (s_late, s_early), max_requests=2, max_weight=3)
    assert len(sparse) == 2
    assert sparse[0].params["startTime"] == t0
    assert sparse[0].params["limit"] == 10
    assert sparse[1].params["startTime"] == t0 + 600 * width
    assert sparse[1].params["limit"] == 100
    assert sum(r.validate(1)[0] for r in sparse) == 3

    sparse_tight = plan_chunks("SOLUSDT", "5m", (s_late, s_early), max_requests=2, max_weight=2)
    assert len(sparse_tight) == 1
    assert sparse_tight[0].params["limit"] == 10

    # Iterative planning across empty 2016 (5 calls / 9 weight) and 4032 (9 calls / 17 weight)
    for count, expected_calls, expected_weight in ((2016, 5, 9), (4032, 9, 17)):
        total_calls = 0
        total_weight = 0
        for symbol in SYMBOLS:
            cursor = t0
            end = t0 + count * width
            sym_reqs: list[Request] = []
            while cursor < end:
                batch = plan_chunks(symbol, "5m", ((cursor, end),), max_requests=2, max_weight=10)
                assert 1 <= len(batch) <= 2
                sym_reqs.extend(batch)
                last_end = int(batch[-1].params["endTime"])
                cursor = last_end + width
            assert len(sym_reqs) == expected_calls
            w = sum(r.validate(1)[0] for r in sym_reqs)
            assert w == expected_weight
            total_calls += len(sym_reqs)
            total_weight += w
        assert (total_calls, total_weight) == (3 * expected_calls, 3 * expected_weight)

    # Invalid span inputs
    for bad in (
        ((t0 + 1, t0 + width),),
        ((t0, t0),),
        ((0, width),),
        ((t0, t0 + 2 * width), (t0 + width, t0 + 3 * width)),
        ((True, t0 + width),),
    ):
        with pytest.raises(CacheError):
            plan_chunks("BTCUSDT", "5m", bad, max_requests=2, max_weight=10)
    with pytest.raises(CacheError):
        plan_chunks("BTCUSDT", "5m", [(t0, t0 + width)], max_requests=2, max_weight=10)  # type: ignore[arg-type]
    assert json.loads(json.dumps({"ok": True}))["ok"] is True
