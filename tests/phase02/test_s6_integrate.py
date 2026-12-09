"""I02: Real end-to-end integration tests (RollingCache -> radar_snapshot -> AgentFacade -> Feishu/Hermes)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as Data

import pytest

from quant_agent_bridge.context_reader import validate_query_response
from quant_agent_bridge.facade import AgentFacade
from quant_agent_bridge.feishu_card import render_card
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_core.cli import evaluate
from quant_core.collector import ORIGIN_GENUINE, collect
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.market_context import FundingPoint, OiPoint, RollingVpAccumulator
from quant_core.model import digest
from quant_core.radar_runtime import radar_state_path
from quant_core.radar_snapshot import (
    SnapshotError,
    admit_offline_kline_rows,
    admit_publication_bars,
    build_snapshot,
    publish_snapshot,
)
from quant_core.reader import CoreJournalReader
from quant_core.rolling_cache import FRAMES_MS, RETENTION_OPENS, CacheError, RollingCache, WriteBar
from quant_transport.budget import BudgetLedger
from quant_transport.routes import KLINES
from quant_transport.scope import SYSTEM_CA, Budget, FundingPolicy, Scope, TransportProfile
from quant_transport.transport_v3 import PROFILE, Reply

ASSETS = Path(__file__).resolve().parents[2] / "packages/quant_agent_bridge/hermes_assets"
UNIT_CERT_SHA = "e" * 64
PUB_SHA = "f" * 64
TICK = Decimal("0.10")
E_BASE = 1_735_689_600_000  # Exact 5m & 1h & 4h & 1d boundary (2025-01-01T00:00:00Z).


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_raw_kline_rows(frame: str, count: int, end_ms: int, *, base_price: Decimal = Decimal("100.0")) -> list[list[object]]:
    width = FRAMES_MS[frame]
    start_ms = end_ms - count * width
    rows: list[list[object]] = []
    for idx in range(count):
        open_ms = start_ms + idx * width
        close_incl = open_ms + width - 1
        # Deterministic smooth swing wave so pivots, pools, ATR, VP, and compression are all well-formed.
        wave = Decimal((idx % 24) - 12) * Decimal("0.25")
        drift = Decimal(idx % 7) * Decimal("0.10")
        o = base_price + wave
        c = base_price + wave + drift - Decimal("0.20")
        hi = max(o, c) + Decimal("0.60")
        lo = min(o, c) - Decimal("0.50")
        vol = Decimal("100.0") + Decimal(idx % 19) * Decimal("3.5")
        qvol = (vol * c).quantize(Decimal("0.01"))
        # Vary taker buy ratio deterministically so 48-bar variance has non-zero 24h baseline std.
        ratio_num = Decimal(30 + ((idx * 7 + (idx // 12) * 13) % 41))
        tbv = (vol * ratio_num / Decimal(100)).quantize(Decimal("0.001"))
        tbqv = (qvol * ratio_num / Decimal(100)).quantize(Decimal("0.01"))
        rows.append([
            open_ms,
            format(o, "f"),
            format(hi, "f"),
            format(lo, "f"),
            format(c, "f"),
            format(vol, "f"),
            close_incl,
            format(qvol, "f"),
            100 + (idx % 50),
            format(tbv, "f"),
            format(tbqv, "f"),
            "0",
        ])
    return rows


def _populate_offline_cache(
    cache: RollingCache,
    symbol: str,
    end_ms: int,
    *,
    basis: str = "SYNTHETIC",
    counts: dict[str, int] | None = None,
) -> dict[str, str]:
    target_counts = dict(RETENTION_OPENS) if counts is None else counts
    source_shas: dict[str, str] = {}
    all_bars: list[WriteBar] = []
    for frame, cnt in target_counts.items():
        if cnt <= 0:
            continue
        width = FRAMES_MS[frame]
        frame_end = (end_ms // width) * width
        raw_rows = _make_raw_kline_rows(frame, cnt, frame_end)
        raw_bytes = json.dumps(raw_rows, separators=(",", ":")).encode("utf-8")
        src_sha = hashlib.sha256(raw_bytes).hexdigest()
        source_shas[frame] = src_sha
        admitted = admit_offline_kline_rows(
            symbol=symbol,
            frame=frame,
            raw_source_bytes=raw_bytes,
            expected_source_sha=src_sha,
            basis=basis,
        )
        all_bars.extend(admitted)
    if all_bars:
        cache.ingest(tuple(all_bars))
    return source_shas


def _make_verified_oi_series(symbol: str, hour_ms: int, *, namespace: str = "RESEARCH_OFFLINE") -> tuple[list[OiPoint], list[str], list[dict[str, object]]]:
    step = FRAMES_MS["5m"]
    # Cover both lag5 (hour-1h-5m..hour-5m) and lag15 (hour-1h-15m..hour-15m): 15 points total.
    start_ms = hour_ms - 3_600_000 - 900_000
    base_asset = symbol.removesuffix("USDT")
    pts: list[OiPoint] = []
    shas: list[str] = []
    cert_avail = start_ms
    for i in range(15):
        ev = start_ms + i * step
        qty = Decimal("1000.0") + Decimal(i) * Decimal("5.0")
        rcpt = ev + 5_000 if namespace == "LIVE_PUBLIC" else None
        avail = ev + 5_000 if namespace == "LIVE_PUBLIC" else ev
        pts.append(
            OiPoint(
                symbol=symbol,
                event_ms=ev,
                available_ms=avail,
                receipt_ms=rcpt,
                quantity=qty,
                notional=qty * Decimal("100.0"),
                unit="BASE",
                base_asset=base_asset,
                base_per_contract=None,
                unit_evidence_sha=UNIT_CERT_SHA,
                unit_available_ms=cert_avail,
            )
        )
        shas.append(hashlib.sha256(f"oi-{symbol}-{ev}".encode()).hexdigest())
    certs = [
        {
            "certificate_sha": UNIT_CERT_SHA,
            "symbol": symbol,
            "unit": "BASE",
            "base_asset": base_asset,
            "base_per_contract": None,
            "valid_from_ms": start_ms,
            "valid_to_ms": hour_ms,
            "available_ms": cert_avail,
            "lane": namespace,
        }
    ]
    return pts, shas, certs


def _load_hermes_plugin(monkeypatch):
    session = ModuleType("gateway.session_context")
    session._SESSION_TURN_EVENT = ContextVar("turn", default=None)
    bound: dict[str, str] = {}
    session.bound_session_env = lambda key: bound.get(key, "")
    monkeypatch.setitem(sys.modules, session.__name__, session)
    spec = importlib.util.spec_from_file_location("test_s6_int_quant_s5", ASSETS / "plugins/quant-s5/__init__.py")
    assert spec is not None and spec.loader is not None
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(plugin)
    return plugin, session._SESSION_TURN_EVENT, bound


def test_i02_full_synthetic_e2e_cache_snapshot_bridge_card_and_hermes(tmp_path, private_state, write_card, monkeypatch):
    """Full real pipeline: RollingCache -> build_snapshot -> publish_snapshot -> AgentFacade -> render_card + Hermes."""
    symbol = "ETHUSDT"
    stamp = E_BASE + 120_000
    card = write_card(status="WATCH", stamp=stamp, lane="SYNTHETIC_QA_ONLY", symbol=symbol)
    decision_sha_before = _sha256_file(private_state / "decision.sqlite")

    cache_root = tmp_path / "cache_offline"
    cache_root.mkdir(mode=0o700)
    cache = RollingCache(cache_root, "RESEARCH_OFFLINE", create=True)
    _populate_offline_cache(cache, symbol, E_BASE, basis="SYNTHETIC")

    oi_pts, oi_shas, certs = _make_verified_oi_series(symbol, E_BASE, namespace="RESEARCH_OFFLINE")
    funding_pts = [FundingPoint(symbol=symbol, event_ms=E_BASE, available_ms=E_BASE, receipt_ms=None, rate=Decimal("0.0001"))]
    funding_shas = [hashlib.sha256(b"funding-eth-0").hexdigest()]

    envelope = build_snapshot(
        cache,
        card=card,
        bar_cutoff_ms=E_BASE,
        tick=TICK,
        oi=oi_pts,
        funding=funding_pts,
        evidence={
            "publication_sha": PUB_SHA,
            "observation_shas": oi_shas + funding_shas,
            "unit_certificates": certs,
            "basis": "SYNTHETIC",
        },
    )
    assert envelope["schema"] == "S6_CARD_CONTEXT_V1"
    assert envelope["card_id"] == card["card_id"]
    ctx = envelope["context"]
    assert ctx["context_status"] == "OK"
    assert ctx["context_reason"] == ""
    assert ctx["namespace"] == "RESEARCH_OFFLINE"
    assert ctx["basis"] == "SYNTHETIC"
    assert ctx["features"]["oi"]["values"]["lag5"]["status"] == "OK"
    assert ctx["features"]["oi"]["values"]["lag15"]["status"] == "OK"

    published_path = publish_operator_snapshot(private_state, envelope)
    assert published_path == radar_state_path(private_state) / "radar-v2" / "card-context" / f"{card['card_id']}.json"
    assert (os.stat(published_path).st_mode & 0o777) == 0o600
    assert os.stat(published_path).st_nlink == 1

    # Decision journal must remain bit-for-bit untouched.
    assert _sha256_file(private_state / "decision.sqlite") == decision_sha_before

    # Real AgentFacade query by symbol and card_id.
    facade = AgentFacade(private_state)
    resp_sym = facade.query("market_context", symbol=symbol)
    resp_id = facade.query("market_context", card_id=card["card_id"])
    assert resp_sym == resp_id
    validate_query_response(resp_sym, card=card, card_lane="SYNTHETIC")
    assert resp_sym["reason"] == ""
    assert resp_sym["account"] == "UNAVAILABLE"
    assert resp_sym["market_status"] == card["market_status"]
    assert resp_sym["context"] == ctx

    # Real Feishu render_card: zero B2 header/status/plan/account drift.
    v1_card = render_card(card)
    v2_card = render_card(card, market_context=resp_sym)
    assert v2_card["header"] == v1_card["header"]
    v1_titles = [el["text"]["content"] for el in v1_card["elements"] if el.get("tag") == "div" and el["text"]["tag"] == "lark_md"]
    v2_titles = [el["text"]["content"] for el in v2_card["elements"] if el.get("tag") == "div" and el["text"]["tag"] == "lark_md"]
    assert "**行情雷达 V2 · 扫描时观察**" in v2_titles
    assert v2_titles.index("**行情雷达 V2 · 扫描时观察**") == v2_titles.index("**时间与新鲜度**") - 1
    assert [t for t in v2_titles if t != "**行情雷达 V2 · 扫描时观察**"] == v1_titles
    assert v2_card["elements"][-1] == v1_card["elements"][-1]

    # Real Hermes quant_query handler roundtrip.
    plugin, turn, bound = _load_hermes_plugin(monkeypatch)
    policy_path = tmp_path / "feishu-approved.json"
    sender_open_id = "ou_s6_int_sender"
    actor_id = "actor_s6_int"
    policy_path.write_text(json.dumps({sender_open_id: {}}), encoding="utf-8")
    policy_path.chmod(0o600)
    monkeypatch.setattr(plugin, "STATE", private_state)
    monkeypatch.setattr(plugin, "POLICY", policy_path)
    source = Data(platform=Data(value="feishu"), chat_id=HOME_CHAT, is_bot=False)
    event = Data(source=source, text="查询 ETH 雷达V2", internal=False, message_id="om_int_1", sender_id=lambda: actor_id)
    event.raw_message = Data(
        event=Data(
            sender=Data(sender_id=Data(open_id=sender_open_id, user_id=actor_id), sender_type="user"),
            message=Data(create_time=str(stamp), message_id="om_int_1", chat_id=HOME_CHAT),
        )
    )
    bound.update({"HERMES_SESSION_PLATFORM": "feishu", "HERMES_SESSION_CHAT_ID": HOME_CHAT, "HERMES_SESSION_ACTOR_ID": actor_id})
    assert plugin.capture_ingress(event) is None
    event.raw_message = None
    turn.set(event)

    tools: dict[str, object] = {}

    class RegCtx:
        def register_hook(self, name, fn):
            pass

        def register_tool(self, *, name, toolset, schema, handler):
            tools[name] = handler

    plugin.register(RegCtx())
    hermes_out = json.loads(tools["quant_query"]({"kind": "market_context", "symbol": symbol}))
    assert hermes_out == resp_sym


def test_i02_simulated_genuine_rc2_receipt_admission_and_lane_isolation(tmp_path, write_card, monkeypatch):
    """Verify RC2 genuine receipt admission (offline TLS fixture), lane isolation, and LIVE_PUBLIC binding."""
    state_dir = tmp_path / "genuine_sim_state"
    state_dir.mkdir(mode=0o700)
    ev_db = state_dir / "market_evidence.sqlite"

    class GenuineFixtureTransport(FixtureTransport):
        def __init__(self, clock, scope):
            super().__init__(clock)
            self._scope = scope

        def send(self, spend, deadline):
            spend.ledger.begin_wire(spend, self._scope)
            reply = super().send(spend, deadline)
            tls_proof = {
                "profile": PROFILE,
                "mode": "DIRECT",
                "verification": "CERT_REQUIRED_AND_HOSTNAME",
                "sni": "fapi.binance.com",
                "ca_bundle_sha256": SYSTEM_CA,
                "tls_version": "TLSv1.3",
                "certificate_sha256": "1" * 64,
                "peer": "13.226.1.1",
                "peer_port": 443,
                "connect_target": None,
            }
            return Reply(reply.status, reply.headers, reply.body, tls_proof)

    clock = FixtureClock(1_735_689_720_000)
    now = clock.sample().wall_ms
    scope = Scope(
        "S3_PLAN_A",
        "sim-genuine-run-1",
        now - 1,
        now + 60_001,
        TransportProfile("DIRECT", None),
        Path("/"),
        SYSTEM_CA,
        FundingPolicy("OWNER_EMPIRICAL_CONSERVATIVE_CAP", 5, None, "Offline simulated genuine fixture"),
        Budget(39, 240, 80, 600, 10),
        digest("sim-genuine-run-1"),
    )
    ledger = BudgetLedger(ev_db, clock=clock, boot="sim-genuine")
    publication = collect(ledger, scope, GenuineFixtureTransport(clock, scope), origin=ORIGIN_GENUINE)
    cards = evaluate(state_dir, publication["scan"], origin=ORIGIN_GENUINE)
    btc_card = next(c for c in cards if c["symbol"] == "BTCUSDT")
    assert btc_card["evidence"] == "PERSONAL_PUBLIC_MARKET_GENUINE"

    # Exercise the real Relay writer and restart recovery against the durable genuine-shaped
    # publication, while keeping the target in an isolated Workspace directory.
    from quant_agent_bridge import production_history
    from quant_agent_bridge.public_history import read_projected_bars

    class InlineThread:
        def __init__(self, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(production_history, "Thread", InlineThread)
    real_project = production_history.project_publication
    project_calls = []

    def tracked_project(state, current_cards, target):
        project_calls.append(target)
        return real_project(state, current_cards, target)

    monkeypatch.setattr(production_history, "project_publication", tracked_project)
    history_workspace = tmp_path / "relay-workspace"
    history_workspace.mkdir(mode=0o700)
    history_path = history_workspace / "public_history_4h.json"
    history_facade = Data(
        state=state_dir,
        public_history_path=history_path,
        latest_cards=lambda: cards,
    )
    refresher = production_history.HistoryRefresher(
        history_facade, authorized=lambda: True, min_interval=0,
    )
    refresher.tick()
    assert history_path.is_file() and project_calls == [history_path]
    assert len(read_projected_bars(history_path, btc_card, frame="4h")) >= 6
    refresher.last_check = 0.0
    refresher.tick()
    assert project_calls == [history_path]  # Same process does not reproject the same publication.

    restarted = production_history.HistoryRefresher(
        history_facade, authorized=lambda: True, min_interval=0,
    )
    restarted.tick()
    assert project_calls == [history_path, history_path]
    assert len(read_projected_bars(history_path, btc_card, frame="4h")) >= 6

    # Cross-lane rejection: RESEARCH_OFFLINE must refuse ORIGIN_GENUINE publication.
    with pytest.raises(SnapshotError) as exc_cross:
        admit_publication_bars(ev_db, "BTCUSDT", namespace="RESEARCH_OFFLINE", scan=publication["scan"])
    assert exc_cross.value.code == "LANE_ISOLATION_VIOLATION"

    # Admit genuine Plan A publication read-only into LIVE_PUBLIC RollingCache.
    admitted = admit_publication_bars(ev_db, "BTCUSDT", namespace="LIVE_PUBLIC", scan=publication["scan"])
    assert admitted.namespace == "LIVE_PUBLIC"
    assert admitted.basis == "DURABLE_PUBLICATION"
    assert admitted.publication_sha == btc_card["evaluation_receipt"]["source_publication_sha256"]
    assert len(admitted.bars) == 32 * 5  # 32 Plan A bars across 5 frames.
    assert all(b.receipt_ms is not None and b.taker_buy_volume is not None for b in admitted.bars)

    cache_root = tmp_path / "cache_live"
    cache_root.mkdir(mode=0o700)
    live_cache = RollingCache(cache_root, "LIVE_PUBLIC", create=True)
    live_cache.ingest(admitted.bars)

    # Also test that a private RESEARCH_OFFLINE unit certificate cannot qualify LIVE_PUBLIC OI!
    end_ms = ((admitted.bar_cutoff_ms - 2000) // FRAMES_MS["5m"]) * FRAMES_MS["5m"]
    hour_ms = (end_ms // FRAMES_MS["1h"]) * FRAMES_MS["1h"]
    oi_pts, oi_shas, bad_certs = _make_verified_oi_series("BTCUSDT", hour_ms, namespace="LIVE_PUBLIC")
    bad_certs[0]["lane"] = "RESEARCH_OFFLINE"  # Private fixture cert must NOT qualify production OI!

    env = build_snapshot(
        live_cache,
        card=btc_card,
        bar_cutoff_ms=admitted.bar_cutoff_ms,
        tick=admitted.tick,
        oi=oi_pts,
        funding=admitted.funding,
        evidence={
            "publication_sha": admitted.publication_sha,
            "observation_shas": oi_shas + list(admitted.funding_shas),
            "unit_certificates": bad_certs,
        },
    )
    ctx = env["context"]
    assert ctx["namespace"] == "LIVE_PUBLIC"
    assert ctx["basis"] == "DURABLE_PUBLICATION"
    # Plan A has 32 bars/frame -> activity (12x5m) is OK, longer horizons report FEATURE_WARMUP.
    assert ctx["features"]["activity"]["status"] == "OK"
    assert ctx["features"]["vp7"]["status"] == "FEATURE_WARMUP"
    assert ctx["features"]["regime"]["status"] == "FEATURE_WARMUP"
    # Private fixture cert rejected -> OI degrades to UNIT_UNKNOWN (taker-only)!
    assert ctx["features"]["oi"]["status"] == "DATA_UNAVAILABLE"
    assert ctx["features"]["oi"]["values"]["lag5"]["status"] == "UNIT_UNKNOWN"

    publish_operator_snapshot(state_dir, env)
    facade = AgentFacade(state_dir)
    q = facade.query("market_context", card_id=btc_card["card_id"])
    assert q["reason"] == ""
    assert q["context"]["basis"] == "DURABLE_PUBLICATION"
    rendered = render_card(btc_card, market_context=q)
    assert rendered["header"] == render_card(btc_card)["header"]
    full_text = json.dumps(rendered, ensure_ascii=False)
    assert "持久公开快照（LIVE_PUBLIC / DURABLE_PUBLICATION）" in full_text
    assert "单位未核实" in full_text

    # Tampered raw receipt bytes in evidence DB must be rejected before WriteBar construction.
    tampered_db = tmp_path / "tampered_evidence.sqlite"
    shutil.copyfile(ev_db, tampered_db)
    con = sqlite3.connect(tampered_db)
    con.execute("UPDATE debits SET raw=CAST('[]' AS BLOB) WHERE route=?", (KLINES,))
    con.commit()
    con.close()
    with pytest.raises(SnapshotError):
        admit_publication_bars(tampered_db, "BTCUSDT", namespace="LIVE_PUBLIC", scan=publication["scan"])


def test_i02_archive_final_bar_rejected_by_bridge_reader(tmp_path, private_state, write_card):
    """ARCHIVE_FINAL_BAR is valid offline research output but Bridge must reject attaching it to Feishu cards."""
    symbol = "SOLUSDT"
    card = write_card(status="NO_SETUP", stamp=E_BASE + 60_000, lane="SYNTHETIC_QA_ONLY", symbol=symbol)
    cache_root = tmp_path / "cache_archive"
    cache_root.mkdir(mode=0o700)
    cache = RollingCache(cache_root, "RESEARCH_OFFLINE", create=True)
    _populate_offline_cache(cache, symbol, E_BASE, basis="ARCHIVE_FINAL_BAR", counts={"5m": 400, "15m": 96, "1h": 168, "4h": 90, "1d": 45})

    env = build_snapshot(
        cache,
        card=card,
        bar_cutoff_ms=E_BASE,
        tick=TICK,
        evidence={"publication_sha": PUB_SHA, "basis": "ARCHIVE_FINAL_BAR"},
    )
    assert env["context"]["basis"] == "ARCHIVE_FINAL_BAR"
    publish_operator_snapshot(private_state, env)

    # Bridge reader MUST refuse ARCHIVE_FINAL_BAR attachment to a Feishu card.
    resp = AgentFacade(private_state).query("market_context", card_id=card["card_id"])
    assert resp["reason"] == "CONTEXT_INVALID"
    assert resp["context"] is None


def test_i02_interior_conflict_audit_resolve_invalidate_restore_and_pit_replay(tmp_path, write_card):
    """Interior conflict -> binary search suffix survival -> invalidate -> restore + PIT invariance + accumulator parity."""
    symbol = "BTCUSDT"
    t1 = E_BASE + 10_000
    t2 = E_BASE + 20_000
    t3 = E_BASE + 30_000
    t4 = E_BASE + 40_000
    card_t1 = write_card(status="WATCH", stamp=t1, lane="SYNTHETIC_QA_ONLY", symbol=symbol)
    card_t2 = write_card(status="WATCH", stamp=t2, lane="SYNTHETIC_QA_ONLY", symbol=symbol)
    card_t3 = write_card(status="WATCH", stamp=t3, lane="SYNTHETIC_QA_ONLY", symbol=symbol)
    card_t4 = write_card(status="WATCH", stamp=t4, lane="SYNTHETIC_QA_ONLY", symbol=symbol)

    cache_root = tmp_path / "cache_pit"
    cache_root.mkdir(mode=0o700)
    cache = RollingCache(cache_root, "RESEARCH_OFFLINE", create=True)
    _populate_offline_cache(cache, symbol, E_BASE, basis="SYNTHETIC")

    # T1: Clean full window, all OHLCV features OK.
    acc = RollingVpAccumulator()
    env_t1_before = build_snapshot(
        cache, card=card_t1, bar_cutoff_ms=E_BASE, tick=TICK,
        evidence={"publication_sha": PUB_SHA}, accumulator=acc,
    )
    assert env_t1_before["context"]["features"]["vp7"]["status"] == "OK"
    assert env_t1_before["context"]["features"]["vp14"]["status"] == "OK"
    assert env_t1_before["context"]["features"]["compression"]["status"] == "OK"

    # T2: Inject conflicting 5m bar 2500 bars before E_BASE (outside 2016-bar vp7, inside 4032-bar vp14!).
    conflict_open = E_BASE - 2500 * FRAMES_MS["5m"]
    conflict_bar = WriteBar(
        symbol=symbol,
        frame="5m",
        open_ms=conflict_open,
        close_ms=conflict_open + FRAMES_MS["5m"],
        available_ms=t2,
        open=Decimal("105.0"),
        high=Decimal("106.0"),
        low=Decimal("104.0"),
        close=Decimal("105.5"),
        volume=Decimal("120.0"),
        quote_volume=Decimal("12660.00"),
        trade_count=150,
        taker_buy_volume=Decimal("60.0"),
        taker_buy_quote_volume=Decimal("6330.00"),
        basis="SYNTHETIC",
        receipt_ms=None,
        source_sha="2" * 64,
        row_sha="3" * 64,
    )
    gen_conflict = cache.ingest((conflict_bar,))
    assert gen_conflict > env_t1_before["context"]["generation"]

    # PIT replay at T1 MUST remain byte-identical to before the T2 conflict!
    env_t1_after_conflict = build_snapshot(
        cache, card=card_t1, bar_cutoff_ms=E_BASE, tick=TICK,
        evidence={"publication_sha": PUB_SHA},
    )
    assert env_t1_after_conflict == env_t1_before

    # At T2: vp14 sees DATA_GAP:5m while binary search yields 2499-bar suffix so vp7 (2016) & compression (336) stay OK!
    env_t2 = build_snapshot(
        cache, card=card_t2, bar_cutoff_ms=E_BASE, tick=TICK,
        evidence={"publication_sha": PUB_SHA}, accumulator=acc,
    )
    assert env_t2["context"]["candle_completeness"]["5m"]["observed"] == 2499
    assert env_t2["context"]["candle_completeness"]["5m"]["reason"] == "DATA_GAP:5m"
    assert env_t2["context"]["features"]["vp7"]["status"] == "OK"
    assert env_t2["context"]["features"]["compression"]["status"] == "OK"
    assert env_t2["context"]["features"]["vp14"]["status"] == "DATA_GAP"
    assert env_t2["context"]["features"]["vp14"]["reason"] == "DATA_GAP:5m"

    # T3: Audited INVALIDATE keeps DATA_GAP:5m and advances generation/source_sha.
    cache.resolve(symbol, "5m", conflict_open, expected_rev=2, choose_rev=None, audit_ms=t3, evidence_sha="4" * 64)
    env_t3 = build_snapshot(
        cache, card=card_t3, bar_cutoff_ms=E_BASE, tick=TICK,
        evidence={"publication_sha": PUB_SHA}, accumulator=acc,
    )
    assert env_t3["context"]["features"]["vp14"]["status"] == "DATA_GAP"
    assert env_t3["context"]["generation"] > env_t2["context"]["generation"]
    assert env_t3["context"]["source_sha"] != env_t2["context"]["source_sha"]

    # T4: Audited RESTORE of rev=1 (identical OHLCV!) restores vp14=OK, advances generation & source_sha,
    # and accumulator produces byte-identical VP values to stateless!
    cache.resolve(symbol, "5m", conflict_open, expected_rev=3, choose_rev=1, audit_ms=t4, evidence_sha="5" * 64)
    env_t4_acc = build_snapshot(
        cache, card=card_t4, bar_cutoff_ms=E_BASE, tick=TICK,
        evidence={"publication_sha": PUB_SHA}, accumulator=acc,
    )
    env_t4_stateless = build_snapshot(
        cache, card=card_t4, bar_cutoff_ms=E_BASE, tick=TICK,
        evidence={"publication_sha": PUB_SHA},
    )
    assert env_t4_acc == env_t4_stateless
    assert env_t4_acc["context"]["features"]["vp14"]["status"] == "OK"
    assert env_t4_acc["context"]["features"]["vp14"]["values"] == env_t1_before["context"]["features"]["vp14"]["values"]
    assert env_t4_acc["context"]["generation"] > env_t3["context"]["generation"]
    assert env_t4_acc["context"]["source_sha"] != env_t1_before["context"]["source_sha"]

    # Future unit certificate (unit_available_ms > T1) must NOT alter T1 source_sha!
    oi_pts, oi_shas, _ = _make_verified_oi_series(symbol, E_BASE, namespace="RESEARCH_OFFLINE")
    oi_unknown = [
        OiPoint(
            symbol=p.symbol, event_ms=p.event_ms, available_ms=p.available_ms, receipt_ms=None,
            quantity=p.quantity, notional=p.notional, unit="UNKNOWN",
        )
        for p in oi_pts
    ]
    oi_future_cert = [
        OiPoint(
            symbol=p.symbol, event_ms=p.event_ms, available_ms=p.available_ms, receipt_ms=None,
            quantity=p.quantity, notional=p.notional, unit="BASE", base_asset="BTC",
            unit_evidence_sha=UNIT_CERT_SHA, unit_available_ms=t1 + 5_000,
        )
        for p in oi_pts
    ]
    env_no_cert = build_snapshot(
        cache, card=card_t1, bar_cutoff_ms=E_BASE, tick=TICK,
        oi=oi_unknown, evidence={"publication_sha": PUB_SHA, "observation_shas": oi_shas},
    )
    env_future_cert = build_snapshot(
        cache, card=card_t1, bar_cutoff_ms=E_BASE, tick=TICK,
        oi=oi_future_cert,
        evidence={"publication_sha": PUB_SHA, "observation_shas": oi_shas, "unit_certificate_shas": [UNIT_CERT_SHA]},
    )
    assert env_future_cert["context"]["source_sha"] == env_no_cert["context"]["source_sha"]
    assert env_future_cert["context"] == env_no_cert["context"]


def test_i02_publish_idempotency_binding_conflict_temp_reconcile_and_corruption(tmp_path, private_state, write_card):
    """Idempotent retry, BINDING_CONFLICT on differing content, abandoned temp recovery, and corruption fail-closed."""
    symbol = "ETHUSDT"
    card = write_card(status="EXECUTABLE", stamp=E_BASE + 60_000, lane="SYNTHETIC_QA_ONLY", symbol=symbol)
    cache_root = tmp_path / "cache_pub"
    cache_root.mkdir(mode=0o700)
    cache = RollingCache(cache_root, "RESEARCH_OFFLINE", create=True)
    _populate_offline_cache(cache, symbol, E_BASE, basis="SYNTHETIC", counts={"5m": 400, "15m": 96, "1h": 168, "4h": 90, "1d": 45})

    env1 = build_snapshot(cache, card=card, bar_cutoff_ms=E_BASE, tick=TICK, evidence={"publication_sha": PUB_SHA})
    path1 = publish_operator_snapshot(private_state, env1)
    original_bytes = path1.read_bytes()

    # Equal-digest retry is idempotent.
    path2 = publish_operator_snapshot(private_state, env1)
    assert path2 == path1
    assert path1.read_bytes() == original_bytes

    # Differing content for same card_id -> BINDING_CONFLICT, original preserved.
    env2 = build_snapshot(cache, card=card, bar_cutoff_ms=E_BASE, tick=TICK, evidence={"publication_sha": "9" * 64})
    assert env2["context_sha"] != env1["context_sha"]
    with pytest.raises(SnapshotError) as exc_conflict:
        publish_operator_snapshot(private_state, env2)
    assert exc_conflict.value.code == "BINDING_CONFLICT"
    assert path1.read_bytes() == original_bytes

    # Simulated crash between os.link and os.unlink(tmp): nlink=2 causes Bridge to skip, then retry reconciles.
    abandoned_tmp = path1.parent / f".{card['card_id']}.99999.deadbeef.tmp"
    os.link(path1, abandoned_tmp)
    assert os.stat(path1).st_nlink == 2
    facade = AgentFacade(private_state)
    assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"

    publish_operator_snapshot(private_state, env1)
    assert not abandoned_tmp.exists()
    assert os.stat(path1).st_nlink == 1
    assert facade.query("market_context", card_id=card["card_id"])["reason"] == ""

    # Corruption fail-closed: tamper one byte in sidecar -> CONTEXT_INVALID with zero leaked bytes.
    path1.write_bytes(original_bytes[:-1] + b" ")
    bad_resp = facade.query("market_context", card_id=card["card_id"])
    assert bad_resp["reason"] == "CONTEXT_INVALID"
    assert bad_resp["context"] is None

    # Corrupt RollingCache SQLite -> build_snapshot fails closed with CacheError.
    cache.path.write_bytes(b"corrupted-not-sqlite-header" * 100)
    with pytest.raises(CacheError):
        build_snapshot(cache, card=card, bar_cutoff_ms=E_BASE, tick=TICK, evidence={"publication_sha": PUB_SHA})


def test_i02_readonly_operator_copy_replay_without_mutation(tmp_path, core_state):
    """Verify read-only compatibility replay on an external pre-copied operator state or RC2 Plan A state."""
    env_copy = os.environ.get("QUANT_S6_OPERATOR_COPY_DIR")
    if env_copy:
        src_dir = Path(env_copy)
        src_dec = src_dir / "decision.sqlite"
        src_ev = src_dir / "market_evidence.sqlite"
        assert src_dec.is_file() and src_ev.is_file()
        expected_ns = "LIVE_PUBLIC"
    else:
        src_dir, _, _ = core_state
        src_dec = src_dir / "decision.sqlite"
        src_ev = src_dir / "market_evidence.sqlite"
        expected_ns = "RESEARCH_OFFLINE"

    dec_before = _sha256_file(src_dec)
    ev_before = _sha256_file(src_ev)

    copy_state = tmp_path / "operator_readonly_copy"
    copy_state.mkdir(mode=0o700)
    shutil.copyfile(src_dec, copy_state / "decision.sqlite")
    shutil.copyfile(src_ev, copy_state / "market_evidence.sqlite")
    os.chmod(copy_state / "decision.sqlite", 0o600)
    os.chmod(copy_state / "market_evidence.sqlite", 0o600)

    reader = CoreJournalReader(copy_state / "decision.sqlite")
    cards = reader.cards()
    assert cards, "Copied decision journal has no cards"
    latest = cards[-1]
    symbol = latest["symbol"]

    # Before publishing any sidecar, an initialized empty Radar root reports CONTEXT_ABSENT.
    radar_state_path(copy_state).mkdir(mode=0o700)
    facade = AgentFacade(copy_state)
    absent = facade.query("market_context", card_id=latest["card_id"])
    assert absent["reason"] == "CONTEXT_ABSENT"
    assert absent["context"] is None
    assert absent["market_status"] == latest["market_status"]

    # Admit stored scan from the read-only copy into an isolated temporary RollingCache.
    receipt = latest.get("evaluation_receipt") or {}
    scan_id = receipt.get("source_scan_id")
    if scan_id is not None:
        ns = "LIVE_PUBLIC" if latest.get("evidence") == "PERSONAL_PUBLIC_MARKET_GENUINE" else expected_ns
        admitted = admit_publication_bars(
            copy_state / "market_evidence.sqlite",
            symbol,
            namespace=ns,
            scan=scan_id,
        )
        cache_root = tmp_path / "op_cache"
        cache_root.mkdir(mode=0o700)
        cache = RollingCache(cache_root, ns, create=True)
        cache.ingest(admitted.bars)

        env = build_snapshot(
            cache,
            card=latest,
            bar_cutoff_ms=admitted.bar_cutoff_ms,
            tick=admitted.tick,
            funding=admitted.funding,
            evidence={
                "publication_sha": admitted.publication_sha,
                "observation_shas": list(admitted.funding_shas),
            },
        )
        # Plan A evidence has 32 bars/frame -> graceful FEATURE_WARMUP without fabricating bars!
        assert env["context"]["features"]["vp7"]["status"] == "FEATURE_WARMUP"
        assert env["context"]["features"]["vp14"]["status"] == "FEATURE_WARMUP"
        assert env["context"]["features"]["activity"]["status"] == "OK"
        publish_operator_snapshot(copy_state, env)

        found = facade.query("market_context", card_id=latest["card_id"])
        assert found["reason"] == ""
        assert found["market_status"] == latest["market_status"]
        v1 = render_card(latest)
        v2 = render_card(latest, market_context=found)
        assert v2["header"] == v1["header"]

    # Strict invariance check on source SQLite files!
    assert _sha256_file(src_dec) == dec_before
    assert _sha256_file(src_ev) == ev_before


def publish_operator_snapshot(operator_state: Path, envelope: dict[str, Any]) -> Path:
    radar_root = radar_state_path(operator_state)
    radar_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    radar_root.chmod(0o700)
    return publish_snapshot(radar_root, envelope)
