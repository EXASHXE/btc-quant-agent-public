"""Offline runtime integration tests for C1 (authoritative causal ATR & geometry) and C2 (V4 + Hermes)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sqlite3
from threading import Event

import pytest

from quant_agent_bridge.advisory_policy import AdvisoryEligibilityPolicyV1, AdvisoryMetadataV1
from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_agent_bridge.context_reader import (
    ATR_EXTENSION_SCHEMA,
    ATR_UNIT,
    FEATURE_ORDER,
    canonical_json_bytes,
    canonical_sha256,
    extract_verified_atr,
    read_card_context,
    validate_envelope,
    validate_query_response,
)
from quant_agent_bridge.event_advisory import (
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_VERIFIED,
    FixtureAdvisoryV2Backend,
    build_authoritative_numbers,
    build_causal_advisory_context,
    validate_event_advisory_v2,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy
from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.feishu_card import (
    render_opportunity_candidate,
    with_unified_review_buttons,
)
from quant_agent_bridge.feishu_interaction import FeishuGatewayIngress, FeishuInteraction
from quant_agent_bridge.feishu_sender import FeishuConfig, FeishuSender
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.hermes_runs_client import ADVISORY_SESSION, CREDENTIAL_NAME
from quant_agent_bridge.manual_journal import ManualTradeJournal
from quant_agent_bridge.opportunity_watchlist import OpportunityWatchlist
from quant_agent_bridge.outbox import CardUpdateKey, CardUpdateOutbox
from quant_agent_bridge.trade_memory import TradeMemory
from quant_agent_bridge.unified_opportunity_view import (
    RENDER_MODE_DUAL_CARD,
    RENDER_MODE_UNIFIED_PREMIUM_V4,
    build_unified_opportunity_view,
)
from quant_core.account_context import AccountSnapshot
from quant_core.admission import CausalAdapter
from quant_core.cli import offline_scope
from quant_core.collector import GENUINE, ORIGIN_FIXTURE, ORIGIN_GENUINE, collect
from quant_core.engine_v1 import Engine
from quant_core.event_bus import EventBus, EventBusPolicy
from quant_core.fixtures import FixtureClock
from quant_core.journal import Journal
from quant_core.market_context.context import build_causal_atr_extension, build_market_context
from quant_core.market_context.contracts import FRAMES_MS, SCHEMA_VERSION
from quant_core.model import CARD, DEFAULT_POLICY, digest
from quant_core.monitoring_contracts import AccountContextV1, utc_timestamp
from quant_core.portfolio_risk import OwnerRiskPolicy
from quant_core.position_guardian import PositionGuardian
from quant_core.radar_runtime import assemble_contexts, radar_state_path
from quant_core.radar_snapshot import SnapshotError, build_snapshot, publish_snapshot
from quant_core.rolling_cache import RollingCache, WriteBar
from quant_core.strategy_b2_adapter import LegacyB2Adapter, verify_b2_byte_parity
from quant_core.strategy_contracts import KNOWN_SYMBOLS
from quant_core.strategy_runtime import CausalAdapterInputProvider, SharedGenerationSnapshotAdapter
from quant_transport.budget import BudgetLedger
from quant_transport.routes import DAILY_USE_SYMBOLS, SYMBOLS

from loopback import running
from test_v13_w1_engine_core import TICK, _TrendTransport
from test_w2_g2_native_runtime_5sym import load_infra
from test_w2b1_triage_sizing_llm_guardian import _fresh_account, _orders

RUN_ID = "run_" + "c" * 32
SENDER = "ou_runtime_integration_owner"
GATEWAY_KEY = b"synthetic-runtime-gateway-key-0001"
ACTION_KEY = b"synthetic-runtime-action-key-00001"


def _write_bar(symbol: str, frame: str, open_ms: int, close_price: Decimal, *, spread: Decimal, avail_ms: int | None = None, basis: str = "SYNTHETIC") -> WriteBar:
    width = FRAMES_MS[frame]
    close_ms = open_ms + width
    eff_avail = close_ms if avail_ms is None else avail_ms
    return WriteBar(
        symbol=symbol,
        frame=frame,
        open_ms=open_ms,
        close_ms=close_ms,
        available_ms=eff_avail,
        open=close_price,
        high=close_price + spread,
        low=close_price - spread,
        close=close_price,
        volume=Decimal("100"),
        quote_volume=close_price * Decimal("100"),
        trade_count=50,
        taker_buy_volume=Decimal("55"),
        taker_buy_quote_volume=close_price * Decimal("55"),
        basis=basis,
        receipt_ms=None,
        source_sha="1" * 64,
        row_sha=digest([symbol, frame, open_ms, format(close_price, "f")]),
    )


def _synth_card(*, symbol="BTCUSDT", as_of_ms=TICK + 20_000, cutoff_ms=TICK, card_id=None, pub_sha=None, lane="SYNTHETIC"):
    pub = pub_sha or "a" * 64
    ep = digest(["ep", symbol, cutoff_ms])
    cid = card_id or digest(["card", symbol, cutoff_ms, pub])
    is_genuine = lane == "GENUINE"
    ev_str = GENUINE if is_genuine else "SYNTHETIC_QA_ONLY"
    origin = ORIGIN_GENUINE if is_genuine else ORIGIN_FIXTURE
    return {
        "schema": CARD,
        "card_id": cid,
        "symbol": symbol,
        "strategy": "B2_TREND_SETUP_V1",
        "policy": DEFAULT_POLICY.data(),
        "episode_id": ep,
        "evaluated_ms": as_of_ms,
        "market_status": "WATCH",
        "episode_state": "WATCH",
        "strategy_evaluated": True,
        "evidence": ev_str,
        "reasons": ["INDEPENDENT_15M_PENDING"],
        "episode": {
            "episode_id": ep,
            "symbol": symbol,
            "group_id": ep,
            "direction": "LONG",
            "expires_at_ms": as_of_ms + 3_600_000,
            "state": "WATCH",
        },
        "plan": {
            "direction": "LONG",
            "entry_low": "60000.0",
            "entry_high": "60200.0",
            "hard_stop": "59000.0",
            "targets": [
                {"label": "TP1", "price": "62000.0", "net_r": "1.60"},
                {"label": "TP2", "price": "63500.0", "net_r": "2.90"},
            ],
        },
        "card_context": {
            "quote": {"values": {"bidPrice": "60090.0", "askPrice": "60110.0"}, "age_ms": 120},
            "mark": {"values": {"markPrice": "60100.0", "lastFundingRate": "0.0001"}, "age_ms": 150},
        },
        "evaluation_receipt": {
            "source_lane": ev_str,
            "source_origin": origin,
            "source_published_venue_ms": as_of_ms,
            "bar_cutoff_venue_ms": cutoff_ms,
            "source_scan_id": 7,
            "source_publication_sha256": pub,
            "source_lineage": "b" * 64,
        },
    }


def test_c1_atr_extension_producer_reader_compatibility_and_negatives(private_state):
    """C1: Causal ATR exported via versioned optional extension; MarketContextV1 stays 9 features; legacy readable."""
    end_ms = (TICK // FRAMES_MS["4h"]) * FRAMES_MS["4h"]
    as_of_ms = end_ms + 15_000
    card = _synth_card(as_of_ms=as_of_ms, cutoff_ms=end_ms)

    # 20 contiguous finalized 1H and 4H bars => ATR14 valid on both frames.
    h1_bars = tuple(
        _write_bar("BTCUSDT", "1h", end_ms - (20 - i) * FRAMES_MS["1h"], Decimal("60000") + Decimal(i * 10), spread=Decimal("120"))
        for i in range(20)
    )
    h4_bars = tuple(
        _write_bar("BTCUSDT", "4h", end_ms - (20 - i) * FRAMES_MS["4h"], Decimal("60000") + Decimal(i * 25), spread=Decimal("300"))
        for i in range(20)
    )
    cache = RollingCache(private_state, "RESEARCH_OFFLINE", create=True)
    cache.ingest((*h1_bars, *h4_bars))
    env = build_snapshot(
        cache,
        card=card,
        bar_cutoff_ms=end_ms,
        tick=Decimal("0.1"),
        evidence={"publication_sha": card["evaluation_receipt"]["source_publication_sha256"], "basis": "SYNTHETIC"},
    )
    # QUANT_MARKET_CONTEXT_V1 strictly keeps exact 9 features & unchanged context_sha.
    assert env["context"]["schema_version"] == SCHEMA_VERSION
    assert tuple(env["context"]["features"].keys()) == FEATURE_ORDER
    assert len(env["context"]["features"]) == 9
    assert env["context_sha"] == canonical_sha256(env["context"])
    assert "extensions" in env and "extensions_sha" in env
    assert env["extensions"]["atr_v1"]["schema"] == ATR_EXTENSION_SCHEMA
    assert env["extensions_sha"] == canonical_sha256(env["extensions"])
    validate_envelope(env)

    publish_snapshot(private_state, env)
    resp = read_card_context(private_state, card, card_lane="SYNTHETIC")
    assert resp["reason"] == ""
    validate_query_response(resp, card=card, card_lane="SYNTHETIC")
    atr4 = extract_verified_atr(resp, frame="4h")
    atr1 = extract_verified_atr(resp, frame="1h")
    assert atr4 is not None and atr1 is not None
    assert atr4["unit"] == ATR_UNIT and atr1["unit"] == ATR_UNIT
    assert atr4["period"] == 14 and atr4["event_ms"] == end_ms and atr4["available_ms"] <= as_of_ms
    assert atr4["source_sha"] == env["context"]["source_sha"]
    assert Decimal(atr4["value"]) > 0 and Decimal(atr1["value"]) > 0

    # Flows directly into unified view, causal advisory context, and authoritative numbers.
    view = build_unified_opportunity_view(card, market_context=resp)
    assert view.market_state.atr_4h == atr4["value"]
    assert view.market_state.atr_1h == atr1["value"]
    assert view.market_state.atr_source == "RADAR_V2_ATR_EXT_V1"
    assert view.market_state.atr_unit == ATR_UNIT
    assert view.market_state.stop_to_atr_ratio is not None
    assert view.market_state.liquidity_source == "QUOTE_OBSERVED_ONLY"
    assert "流动性未证" in view.market_state.orderbook_label
    assert view.entry_kind == "BAND"

    from quant_core.collector import completed_end
    ev = classify_candidate_events(card, resp, tick_ms=completed_end("5m", end_ms))[0]
    causal = build_causal_advisory_context(ev, card=card, market_context=resp)
    assert causal["atr"]["status"] == "AVAILABLE"
    assert causal["atr"]["atr_4h"] == atr4["value"]
    assert causal["atr"]["atr_1h"] == atr1["value"]
    assert causal["atr"]["unit"] == ATR_UNIT
    nums = build_authoritative_numbers(ev, card=card, market_context=resp)
    assert nums["atr_4h"] == Decimal(atr4["value"])
    assert nums["atr_1h"] == Decimal(atr1["value"])

    # Old legacy 5-key envelope without extensions stays readable.
    legacy_card = _synth_card(as_of_ms=as_of_ms, cutoff_ms=end_ms, card_id="e" * 64)
    legacy_env = {
        "schema": "S6_CARD_CONTEXT_V1",
        "card_id": legacy_card["card_id"],
        "card_sha": canonical_sha256(legacy_card),
        "context_sha": env["context_sha"],
        "context": env["context"],
    }
    publish_snapshot(private_state, legacy_env)
    legacy_resp = read_card_context(private_state, legacy_card, card_lane="SYNTHETIC")
    assert legacy_resp["reason"] == ""
    assert "context_extensions" not in legacy_resp
    assert extract_verified_atr(legacy_resp, frame="4h") is None

    # Tampered extensions_sha or future available_ms must fail closed.
    bad_ext_sha = dict(env, extensions_sha="0" * 64)
    with pytest.raises(SnapshotError, match="INVALID_ENVELOPE"):
        publish_snapshot(private_state, bad_ext_sha)

    tampered = json.loads(canonical_json_bytes(env).decode("utf-8"))
    tampered["extensions"]["atr_v1"]["frames"]["4h"]["available_ms"] = as_of_ms + 1
    tampered["extensions_sha"] = canonical_sha256(tampered["extensions"])
    bad_path = private_state / "radar-v2" / "card-context" / f"{card['card_id']}.json"
    bad_path.unlink()
    bad_path.write_bytes(canonical_json_bytes(tampered))
    bad_path.chmod(0o600)
    assert read_card_context(private_state, card, card_lane="SYNTHETIC")["reason"] == "CONTEXT_INVALID"


def test_c1_atr_unavailable_for_future_late_gap_insufficient_and_zero_range():
    """Future, late, gapped, insufficient (<15), and zero-ATR bars must remain unavailable."""
    end_ms = (TICK // FRAMES_MS["4h"]) * FRAMES_MS["4h"]
    as_of_ms = end_ms + 5_000
    common = dict(
        symbol="BTCUSDT",
        namespace="RESEARCH_OFFLINE",
        basis="SYNTHETIC",
        as_of_ms=as_of_ms,
        end_ms=end_ms,
        source_sha="9" * 64,
        generation=1,
        issues={},
    )
    # Insufficient (<15 bars): 10 bars
    short_4h = tuple(
        _write_bar("BTCUSDT", "4h", end_ms - (10 - i) * FRAMES_MS["4h"], Decimal("60000"), spread=Decimal("100"))
        for i in range(10)
    )
    # Gap (skip bar index 12) + future bar + late bar
    gapped_1h = tuple(
        _write_bar("BTCUSDT", "1h", end_ms - (20 - i) * FRAMES_MS["1h"], Decimal("60000"), spread=Decimal("50"))
        for i in range(20)
        if i != 12
    ) + (
        _write_bar("BTCUSDT", "1h", end_ms, Decimal("60000"), spread=Decimal("50")),  # future
        _write_bar("BTCUSDT", "1h", end_ms - FRAMES_MS["1h"], Decimal("60000"), spread=Decimal("50"), avail_ms=as_of_ms + 1),  # late
    )
    ext = build_causal_atr_extension(bars={"4h": short_4h, "1h": gapped_1h[:-1]}, **common)
    assert ext["frames"]["4h"]["status"] == "FEATURE_WARMUP"
    assert ext["frames"]["4h"]["value"] is None and ext["frames"]["4h"]["available_ms"] is None
    assert ext["frames"]["1h"]["status"] == "DATA_GAP"
    assert ext["frames"]["1h"]["value"] is None and ext["frames"]["1h"]["available_ms"] is None

    # Zero-range bars -> zero ATR -> INVALID_INPUT / unavailable
    flat_4h = tuple(
        _write_bar("BTCUSDT", "4h", end_ms - (20 - i) * FRAMES_MS["4h"], Decimal("60000"), spread=Decimal("0"))
        for i in range(20)
    )
    # Late bar on newest bar -> tail gap -> unavailable
    late_1h = tuple(
        _write_bar(
            "BTCUSDT", "1h", end_ms - (20 - i) * FRAMES_MS["1h"], Decimal("60000"), spread=Decimal("50"),
            avail_ms=(as_of_ms + 10_000 if i == 19 else None),
        )
        for i in range(20)
    )
    ext2 = build_causal_atr_extension(bars={"4h": flat_4h, "1h": late_1h}, **common)
    assert ext2["frames"]["4h"]["status"] == "INVALID_INPUT" and ext2["frames"]["4h"]["value"] is None
    assert ext2["frames"]["1h"]["status"] == "DATA_GAP" and ext2["frames"]["1h"]["value"] is None


def test_c1_volatility_proxy_vs_router_v2_and_b2_unchanged_parity(private_state, monkeypatch):
    """Compression z is labeled as taker-flow variance proxy unless Router V2 volatility is present; B2 parity & GET counts unchanged."""
    clock = FixtureClock(TICK + 20_000)
    wire = _TrendTransport(clock)
    budget = BudgetLedger(private_state / "market_evidence.sqlite", clock=clock, boot="c1-parity")
    pub = collect(budget, offline_scope("S3_PLAN_A", clock, DAILY_USE_SYMBOLS), wire, origin=ORIGIN_FIXTURE)
    assert (pub["attempts"], pub["total_weight"]) == (63, 93)
    now_ms = pub["as_of_ms"]
    monkeypatch.setattr("quant_core.engine_v1.time.time_ns", lambda: now_ms * 1_000_000)
    adapter = CausalAdapter(budget.path)
    gen = CausalAdapterInputProvider(evidence_db=budget.path).acquire(cycle_ms=now_ms, symbols=DAILY_USE_SYMBOLS)
    direct = Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    shared = Journal(private_state / "b2-parity.sqlite", create=True, policy=DEFAULT_POLICY)
    b2 = LegacyB2Adapter()
    controls = []
    for sym in DAILY_USE_SYMBOLS:
        c = Engine(adapter, direct).evaluate(sym, scan=pub["scan"])
        r = b2.evaluate_legacy(sym, adapter=SharedGenerationSnapshotAdapter(gen), journal=shared, scan=pub["scan"])
        assert verify_b2_byte_parity(c, r, ignore_recorded_wall_ms=False)["raw_byte_parity"]
        controls.append(c)
    assembled = assemble_contexts(private_state, pub, controls, origin=ORIGIN_FIXTURE)
    assert all(row["cache"] == "INGESTED" for row in assembled)
    root = radar_state_path(private_state)
    ctx_resp = read_card_context(root, controls[0], card_lane="SYNTHETIC", symbols=DAILY_USE_SYMBOLS)
    assert extract_verified_atr(ctx_resp, frame="4h") is not None

    # Without router_state -> taker-flow proxy or unavailable, never plain Router V2 volatility
    view_proxy = build_unified_opportunity_view(controls[0], market_context=ctx_resp, symbols=DAILY_USE_SYMBOLS)
    assert view_proxy.market_state.volatility_source in ("TAKER_FLOW_VARIANCE_PROXY", "UNAVAILABLE")
    # With verified Router V2 state -> true Router V2 volatility & liquidity labels
    view_router = build_unified_opportunity_view(
        controls[0],
        market_context=ctx_resp,
        symbols=DAILY_USE_SYMBOLS,
        router_state={"volatility": "LOW", "liquidity": "NORMAL"},
    )
    assert view_router.market_state.volatility_source == "ROUTER_V2"
    assert "Router V2" in view_router.market_state.volatility_label
    assert view_router.market_state.liquidity_source == "ROUTER_V2"
    assert "流动性正常" in view_router.market_state.orderbook_label


@pytest.mark.parametrize("render_mode", [RENDER_MODE_UNIFIED_PREMIUM_V4, RENDER_MODE_DUAL_CARD])
def test_c2_run_radar_selects_hermes_loopback_client_for_both_render_modes(private_state, monkeypatch, render_mode):
    """C2: run_radar._run_event_advisory uses hermes_loopback_advisory_backend; horizon V4 wires risk_policy, leverage & anchor."""
    run_radar = load_infra(monkeypatch, "run_radar")
    horizon = load_infra(monkeypatch, "horizon_advisory")
    cadence = load_infra(monkeypatch, "cadence_policy")

    clock = FixtureClock(TICK + 20_000)
    wire = _TrendTransport(clock)
    budget = BudgetLedger(private_state / "market_evidence.sqlite", clock=clock, boot="c2-runtime")
    pub = collect(budget, offline_scope("S3_PLAN_A", clock, KNOWN_SYMBOLS), wire, origin=ORIGIN_FIXTURE)
    now_ms = pub["as_of_ms"]
    monkeypatch.setattr("quant_core.engine_v1.time.time_ns", lambda: now_ms * 1_000_000)
    adapter = CausalAdapter(budget.path)
    direct = Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    controls = [Engine(adapter, direct).evaluate(sym, scan=pub["scan"]) for sym in KNOWN_SYMBOLS]
    assemble_contexts(private_state, pub, controls, origin=ORIGIN_FIXTURE)

    root = radar_state_path(private_state)
    ledger = cadence.TickLedger(root / "recurrence.sqlite")
    risk = _fresh_account(available="10000", initial="0", now=now_ms)
    acct_ctx = AccountContextV1(
        schema="QUANT_ACCOUNT_CONTEXT_V1", status="FRESH", as_of_utc=risk.captured_utc,
        gross_exposure_usdt=risk.gross_exposure_usdt, net_exposure_usdt=risk.net_exposure_usdt,
        effective_leverage=risk.effective_leverage, initial_margin_usdt=risk.initial_margin_usdt,
        available_margin_usdt=risk.available_margin_usdt,
    )
    account = AccountSnapshot(acct_ctx, (), risk, (), _orders(now=now_ms))
    owner = AdvisoryEligibilityPolicyV1.owner_personal_advisory_pilot(
        owner_authorization_ref="OWNER-FIXTURE-C2", policy_version="1.3",
    )
    gen = CausalAdapterInputProvider(evidence_db=budget.path).acquire(cycle_ms=now_ms, symbols=KNOWN_SYMBOLS)
    source = pub | {"publication_sha256": gen.source_publication_sha256}
    summary_hz, horizon_cards, horizon_contexts, horizon_events = horizon.plan_horizon_advisories(
        private_state, root, ledger, controls, source,
        policy=owner, terms={s: (Decimal("10"), Decimal("0.005")) for s in KNOWN_SYMBOLS},
        account=account, tick=TICK, now_ms=now_ms, max_events=2,
    )
    assert summary_hz["horizon_assessment"]["coverage_status"] == "MULTI_HORIZON_COMPLETE"
    assert len(horizon_events) >= 1
    first_event = horizon_events[0]
    first_card, first_ctx = horizon_cards[first_event.source_card_id]
    first_binding = horizon_contexts[first_event.source_card_id]
    # Verify explicit invalidation == hard_stop semantics, risk_policy, leverage=10 -> 10x, router_state
    assert first_card["plan"]["invalidation_price"] == first_card["plan"]["hard_stop"]
    assert first_card["plan"]["stop_semantics"] == "INVALIDATION_ALIASED_AS_HARD_STOP"
    assert isinstance(first_binding["risk_policy"], OwnerRiskPolicy)
    assert first_binding["instrument_leverage"] == Decimal("10")
    assert first_binding["router_state"] is not None

    # Mock ephemeral loopback Hermes Runs server (never touching live :8642)
    seen_requests = []

    class HermesHandler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _send(self, code, payload, headers=()):
            raw = json.dumps(payload).encode()
            self.send_response(code)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            assert self.headers["Authorization"] == "Bearer c2-synthetic-hermes-token"
            if self.path.endswith("/stop"):
                return self._send(200, {"run_id": RUN_ID})
            assert self.path == "/v1/runs"
            assert self.headers["X-Hermes-Session-Key"] == ADVISORY_SESSION
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen_requests.append(body)
            self._send(202, {"run_id": RUN_ID, "status": "started", "replayed": False},
                       (("X-Hermes-Session-Key", ADVISORY_SESSION),))

        def do_GET(self):
            assert self.path == "/v1/runs/" + RUN_ID
            prompt = seen_requests[-1]["input"].encode("utf-8")
            output = FixtureAdvisoryV2Backend().generate(
                prompt, model_requested="gpt-fixture", max_input_tokens=16_384,
                max_output_tokens=2048, timeout_ms=500,
            ).output.decode("utf-8")
            self._send(200, {
                "run_id": RUN_ID, "object": "hermes.run", "status": "completed",
                "output": output,
                "runtime": {"provider": "local-hermes", "model": "gpt-fixture"},
                "usage": {"input_tokens": 120, "output_tokens": 80},
            })

    cred_dir = private_state / "hermes-creds"
    cred_dir.mkdir(mode=0o700)
    cred_file = cred_dir / CREDENTIAL_NAME
    cred_file.write_bytes(b"c2-synthetic-hermes-token\n")
    cred_file.chmod(0o600)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))

    bus = EventBus(root / "c2_events.sqlite", EventBusPolicy(enabled=True))
    bus.publish((first_event,), now_ms=now_ms)
    advisory_policy = EventAdvisoryPolicy(
        enabled=True,
        advisory_version="v2",
        render_mode=render_mode,
        native_provider="local-hermes",
        model_requested="gpt-fixture",
        max_input_tokens=16_384,
        max_output_tokens=2048,
        max_events_per_cycle=2,
    )

    with running(HTTPServer(("127.0.0.1", 0), HermesHandler)) as server:
        monkeypatch.setattr("quant_agent_bridge.hermes_runs_client.PORT", server.server_port)
        outcomes = run_radar._run_event_advisory(
            bus, advisory_policy, root, None, set(), KNOWN_SYMBOLS,
            authorized=lambda: True, clock_ms=lambda: now_ms,
            events=(first_event,), tick=TICK,
            horizon_cards=horizon_cards, horizon_contexts=horizon_contexts,
        )
    assert len(seen_requests) == 1
    assert seen_requests[0]["provider"] == "local-hermes"
    assert seen_requests[0]["model"] == "gpt-fixture"
    # Verify private account data is NOT leaked into model input
    assert "available_margin_usdt" not in seen_requests[0]["input"]
    assert "10000" not in seen_requests[0]["input"]

    assert len(outcomes) == 1
    out = outcomes[0]
    assert out.get("render_mode", RENDER_MODE_DUAL_CARD) == render_mode
    assert out["card_a_delivery_ready"] is True
    assert out["delivery_label"] == DELIVERY_LABEL_VERIFIED
    if render_mode == RENDER_MODE_DUAL_CARD:
        assert out["card_a"] is not None and out["card_b"] is not None
        assert out.get("card_unified") is None
        return

    assert out["card_unified"] is not None and out["card_a"] is None and out["card_b"] is None
    text = json.dumps(out["card_unified"], ensure_ascii=False)
    assert "10x" in text
    assert "分批减仓比例：未提供（UNAVAILABLE）" in text
    assert "移动止损规则：未提供（UNAVAILABLE）" in text
    assert "硬止损 / 失效同位" in text
    assert "50/30/20" not in text and "TP1 50%" not in text and "减仓50%" not in text  # Never fabricated demo 50/30/20


def test_c2_anchor_recording_monotonic_update_and_callback_guards(private_state, monkeypatch):
    """C2: Unified send records initial anchor+rev1; monotonic update, terminal lock, and callback revision/ignore guards."""
    end_ms = (TICK // FRAMES_MS["4h"]) * FRAMES_MS["4h"]
    as_of_ms = end_ms + 15_000
    card = _synth_card(as_of_ms=as_of_ms, cutoff_ms=end_ms, lane="GENUINE")

    # Write genuine card into Journal via official publish API so AgentFacade can read it
    from quant_core.journal import Journal
    journal = Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    with journal.connect(write=True) as db:
        journal.add_episode(db, card["episode"])
        journal.publish(
            db,
            card,
            [("PUBLICATION", {"evaluated_venue_ms": card["evaluated_ms"], "status": card["market_status"]})],
        )
    feishu_cfg = {
        "app_id": "cli_test_c2", "app_secret": "secret_c2_only",
        "receive_id": HOME_CHAT, "receive_id_type": "chat_id",
    }
    feishu_raw = json.dumps(feishu_cfg).encode()
    feishu_path = private_state / "feishu.json"
    feishu_path.write_bytes(feishu_raw)
    feishu_path.chmod(0o600)
    feishu_sha = canonical_sha256(feishu_cfg)
    import hashlib
    feishu_raw_sha = hashlib.sha256(feishu_raw).hexdigest()

    sent_payloads = []

    def fake_post_json(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_synthetic_c2_0001"}
        sent_payloads.append(body)
        return 200, {"code": 0, "data": {"message_id": "om_c2_anchor_001"}}

    monkeypatch.setattr("quant_agent_bridge.feishu_sender.post_json", fake_post_json)
    monkeypatch.setattr("quant_agent_bridge.feishu_sender.time.time_ns", lambda: (as_of_ms + 1000) * 1_000_000)

    facade = AgentFacade(private_state)
    sender = FeishuSender(facade)
    sent = sender.send_unified_opportunity(
        card=card,
        expected_receive_id=HOME_CHAT,
        expected_config_sha256=feishu_raw_sha,
        authorized=lambda: True,
        clock_ms=lambda: as_of_ms + 1000,
        deadline_ms=as_of_ms + 120_000,
    )
    assert sent["status"] == "SENT"
    assert sent["message_id"] == "om_c2_anchor_001"
    assert sent["anchor_recorded"] is True
    assert len(sent_payloads) == 1

    # Replay is idempotent (zero second send)
    replay = sender.send_unified_opportunity(
        card=card,
        expected_receive_id=HOME_CHAT,
        expected_config_sha256=feishu_raw_sha,
        authorized=lambda: True,
        clock_ms=lambda: as_of_ms + 2000,
        deadline_ms=as_of_ms + 120_000,
    )
    assert replay["status"] == "ALREADY_SENT"
    assert len(sent_payloads) == 1

    # Verify durable anchor & rev=1 in CardUpdateOutbox
    upd_box = CardUpdateOutbox(private_state)
    anchor_status = upd_box.current_status("om_c2_anchor_001")
    assert anchor_status["current_revision"] == 1
    assert anchor_status["episode_id"] == card["episode_id"]
    assert anchor_status["receive_id"] == HOME_CHAT

    # Monotonic revision=2 update via explicit opt-in mock transport succeeds; rev=1 conflict/stale fails
    updated = sender.update_unified_card(
        original_message_id="om_c2_anchor_001",
        revision=2,
        card=card,
        expected_receive_id=HOME_CHAT,
        expected_config_sha256=feishu_raw_sha,
        authorized=lambda: True,
        clock_ms=lambda: as_of_ms + 3000,
        deadline_ms=as_of_ms + 120_000,
        enable_card_update=True,
        update_transport=lambda msg_id, rendered, key, cfg: (200, {"code": 0}),
    )
    assert updated["status"] == "UPDATED" and updated["revision"] == 2

    # Build revision-bound unified buttons at rev=1 (now stale!) and rev=2 (current)
    rendered_v4 = render_opportunity_candidate(card, render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4)["card_unified"]
    btn_rev1 = with_unified_review_buttons(
        rendered_v4, card, chat_id=HOME_CHAT, sender_open_id=SENDER, signing_key=ACTION_KEY, revision=1,
    )
    btn_rev2 = with_unified_review_buttons(
        rendered_v4, card, chat_id=HOME_CHAT, sender_open_id=SENDER, signing_key=ACTION_KEY, revision=2,
    )
    val_rev1 = btn_rev1["body"]["elements"][-2]["columns"][0]["elements"][0]["value"]
    val_rev2_skip = btn_rev2["body"]["elements"][-2]["columns"][1]["elements"][0]["value"]

    policy_path = private_state / "paired.json"
    policy_path.write_text(json.dumps({SENDER: {"role": "owner"}}))
    policy_path.chmod(0o600)
    interaction = FeishuInteraction(
        policy=policy_path,
        facade=facade,
        watchlist=OpportunityWatchlist(private_state / "watchlist.sqlite"),
        journal=ManualTradeJournal(private_state / "journal.sqlite"),
        memory=TradeMemory(private_state / "memory.sqlite"),
        market_context=facade.market_context,
    )
    # Default-off ingress rejects unified callback when allow_unified_callbacks=False
    ingress_off = FeishuGatewayIngress(
        interaction, nonce_store=private_state / "nonces_off.sqlite",
        gateway_key=GATEWAY_KEY, action_key=ACTION_KEY, clock_ms=lambda: as_of_ms + 5000,
    )
    cb_doc = {
        "schema": "2.0", "header": {"event_type": "card.action.trigger", "create_time": str(as_of_ms + 4000)},
        "event": {"operator": {"open_id": SENDER}, "action": {"value": val_rev2_skip},
                  "context": {"open_chat_id": HOME_CHAT, "open_message_id": "om_c2_anchor_001"}},
    }
    cb_bytes = json.dumps(cb_doc).encode()
    ts = str(as_of_ms + 5000)
    nonce = "synthetic-nonce-c2-0001"
    sig = hmac.digest(GATEWAY_KEY, f"QUANT_FEISHU_GATEWAY_V1\n{ts}\n{nonce}\n".encode() + cb_bytes, "sha256").hex()
    with pytest.raises(BridgeError, match="FEISHU_UNIFIED_CALLBACK_DEFAULT_OFF"):
        ingress_off.handle(cb_bytes, timestamp=ts, nonce=nonce, signature=sig)

    # Enabled ingress enforces revision & accepts current skip; rejects stale rev=1
    origin = FeishuOrigin(SENDER, HOME_CHAT, "om_cb_1", as_of_ms + 5000)
    with pytest.raises(BridgeError, match="REVIEW_CALLBACK_STALE_REVISION"):
        interaction.handle_unified_callback(origin, val_rev1, signing_key=ACTION_KEY)

    ingress_on = FeishuGatewayIngress(
        interaction, nonce_store=private_state / "nonces_on.sqlite",
        gateway_key=GATEWAY_KEY, action_key=ACTION_KEY, clock_ms=lambda: as_of_ms + 5000,
        allow_unified_callbacks=True,
    )
    skip_res = ingress_on.handle(cb_bytes, timestamp=ts, nonce=nonce, signature=sig)
    assert skip_res["data"]["state"] == "SKIP"
    assert skip_res["trade_execution_enabled"] is False
    assert skip_res["suppresses_guardian_critical_alerts"] is False

    # Ignore/skip NEVER suppresses Position Guardian critical alert
    guardian_report = PositionGuardian().evaluate(now_ms=as_of_ms + 6000, account=None, positions=())
    crit_alert = next(a for a in guardian_report.alerts if a.severity == "CRITICAL")
    bus = EventBus(private_state / "guard_bus.sqlite", EventBusPolicy(enabled=True))
    gate = EventAdvisoryGate(bus, EventAdvisoryPolicy(enabled=True, advisory_version="v2"), FixtureAdvisoryV2Backend())
    crit_out = gate.emit_critical_alert(crit_alert, clock_ms=lambda: as_of_ms + 6000, delivery_authorized=True)
    assert crit_out["bypass_llm"] is True and crit_out["card_a_delivery_ready"] is True

    # Terminal transition rev=3 locks out further callbacks & resurrection
    term_card = dict(card, market_status="INVALID", episode=dict(card["episode"], state="INVALID"))
    term_res = sender.update_unified_card(
        original_message_id="om_c2_anchor_001",
        revision=3,
        card=term_card,
        expected_receive_id=HOME_CHAT,
        expected_config_sha256=feishu_raw_sha,
        authorized=lambda: True,
        clock_ms=lambda: as_of_ms + 7000,
        deadline_ms=as_of_ms + 120_000,
        enable_card_update=True,
        update_transport=lambda msg_id, rendered, key, cfg: (200, {"code": 0}),
    )
    assert term_res["status"] == "UPDATED" and term_res["lifecycle_status"] == "INVALID"
    with pytest.raises(BridgeError, match="CARD_UPDATE_TERMINAL_RESURRECTION"):
        sender.update_unified_card(
            original_message_id="om_c2_anchor_001",
            revision=4,
            card=card,
            expected_receive_id=HOME_CHAT,
            expected_config_sha256=feishu_raw_sha,
            authorized=lambda: True,
            clock_ms=lambda: as_of_ms + 8000,
            deadline_ms=as_of_ms + 120_000,
            enable_card_update=True,
            update_transport=lambda msg_id, rendered, key, cfg: (200, {"code": 0}),
        )
    with pytest.raises(BridgeError, match="REVIEW_CALLBACK_TERMINAL_FORBIDDEN"):
        interaction.handle_unified_callback(
            FeishuOrigin(SENDER, HOME_CHAT, "om_cb_2", as_of_ms + 8000),
            val_rev2_skip,
            signing_key=ACTION_KEY,
        )


def test_c2_c3_unified_summary_isolation_and_dual_card_rollback_policy():
    """C2/C3: Verify UNIFIED_PREMIUM_V4 disables legacy per-symbol summary selection while DUAL_CARD rolls back cleanly."""
    from quant_agent_bridge.proactive_analysis import delivery_selection

    # Synthetic plan with both a 4H summary event and an active WATCH candidate
    card_watch = _synth_card(symbol="BTCUSDT", as_of_ms=TICK + 15_000, cutoff_ms=TICK + 10_000, lane="GENUINE")
    card_no_setup = _synth_card(symbol="ETHUSDT", as_of_ms=TICK + 15_000, cutoff_ms=TICK + 10_000, lane="GENUINE")
    card_no_setup["market_status"] = "NO_SETUP"
    card_no_setup["episode_id"] = None
    card_no_setup["episode_state"] = None
    plan = {
        "tick_ms": TICK,
        "facts": [
            {"symbol": "BTCUSDT", "card_id": card_watch["card_id"]},
            {"symbol": "ETHUSDT", "card_id": card_no_setup["card_id"]},
        ],
        "events": [
            {"id": "e" * 64, "code": "NEW_WATCH", "symbol": "BTCUSDT", "important": False},
            {"id": "f" * 64, "code": "FOUR_HOUR_SUMMARY", "symbol": None, "important": False},
        ],
        "missing_symbols": [],
    }
    cards = [card_watch, card_no_setup]

    # Legacy DUAL_CARD rollback: sends per-symbol cards including NO_SETUP summary
    sel_dual = delivery_selection(plan, cards, include_summary=True, aggregate_summary=False)
    assert [c["symbol"] for c, _ in sel_dual] == ["BTCUSDT", "ETHUSDT"]
    assert any(ev["code"] == "FOUR_HOUR_SUMMARY" for _, evs in sel_dual for ev in evs)

    # Opt-in UNIFIED_PREMIUM_V4: omits per-symbol FOUR_HOUR_SUMMARY from Card A selection (handled by aggregate summary)
    # while still keeping candidate NEW_WATCH event ready (and never double-sent once unified_b2_card_ids filters it).
    sel_unified = delivery_selection(plan, cards, include_summary=True, aggregate_summary=True)
    assert [c["symbol"] for c, _ in sel_unified] == ["BTCUSDT"]
    assert all(ev["code"] != "FOUR_HOUR_SUMMARY" for _, evs in sel_unified for ev in evs)

    # Verify run_feishu_ingress keeps enable_unified_callbacks default-off
    import inspect
    import sys
    infra = str(Path(__file__).resolve().parents[2] / "infrastructure" / "s6-radar")
    if infra not in sys.path:
        sys.path.insert(0, infra)
    import run_feishu_ingress
    src = inspect.getsource(run_feishu_ingress.main)
    assert 'config.get("enable_unified_callbacks", False)' in src
    assert "allow_unified_callbacks=enable_unified_callbacks" in src
    pol_default = EventAdvisoryPolicy.parse({"enabled": False})
    assert pol_default.render_mode == RENDER_MODE_DUAL_CARD
    with pytest.raises(ValueError, match="INVALID_EVENT_ADVISORY_POLICY"):
        EventAdvisoryPolicy.parse({"enabled": False, "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4})
    pol_v4 = EventAdvisoryPolicy.parse(
        {"enabled": False, "advisory_version": "v2", "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4}
    )
    assert pol_v4.render_mode == RENDER_MODE_UNIFIED_PREMIUM_V4
