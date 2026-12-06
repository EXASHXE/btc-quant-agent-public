"""Offline verification suite for PKG-V13-CLIENT01-UNIFIED-FEISHU-HERMES-OFFLINE-20261203.

Covers:
1. Unified V4 JSON 2.0 pure renderer & typed aggregation (LONG/SHORT, WATCH/EXECUTABLE/INVALID/
   EXPIRED/NO_SETUP, unavailable risk vs actual risk profiles, decimal tick precision, varying
   weighted exit fractions, entry band vs reference, invalidation vs hard stop, net R vs gross R,
   all collapsible panels default-collapsed, historical/demo isolation).
2. Backward compatibility (DUAL_CARD fallback, B2 metadata-optional behavior, deterministic
   critical Guardian alerts bypassing LLM, no production default switch).
3. Authoritative fail-closed checks (stale AI, mismatched publication, forged/revoked metadata,
   AI cannot mutate geometry/qualification/risk/lifecycle, deterministic fallback).
4. Bounded offline Hermes loopback Runs client contract (protected credentials, synthetic token
   only, mock loopback fixture on ephemeral port, causal context without fabricated ATR or raw
   account IDs, ZERO/FAST/STRONG routing, waiting_for_approval stop, provider drift & timeout
   fallback).
5. Isolated card update primitives (default-off NOT_VERIFIED, original-message identity anchor,
   monotonic revisions, stale revision & conflict rejection, terminal resurrection rejection,
   update failure/ambiguity preservation, zero uncontrolled resend, reconciliation) and duplicate
   callback protection (HMAC audience/expiry/nonce replay/duplicate action_id/no trade actions).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import stat
from threading import Event, Thread
from time import monotonic

import pytest

from quant_agent_bridge.advisory_policy import (
    AdvisoryEligibilityPolicyV1,
    AdvisoryMetadataV1,
)
from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_agent_bridge.event_advisory import (
    CORE_CAUSAL_CONTEXT_INTERFACE_PROPOSAL,
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_VERIFIED,
    FixtureAdvisoryV2Backend,
    advisory_prompt_v2,
    build_authoritative_numbers,
    build_causal_advisory_context,
    fallback_advisory_v2,
    route_advisory_tier,
    verify_advisory_v2,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy
from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.feishu_card import (
    render_card,
    render_event_cards_v2,
    render_guardian_alert_card,
    render_opportunity_candidate,
    render_unified_opportunity_card,
    with_unified_review_buttons,
)
from quant_agent_bridge.feishu_interaction import (
    CALLBACK_AUTHORITY_DEFAULT_ENABLED,
    CALLBACK_AUTHORITY_VERIFICATION_STATUS,
    FeishuCallbackContractV1,
    FeishuGatewayIngress,
    FeishuInteraction,
)
from quant_agent_bridge.feishu_sender import (
    NATIVE_CARD_UPDATE_DEFAULT_ENABLED,
    NATIVE_CARD_UPDATE_VERIFICATION_STATUS,
    FeishuCardUpdateContractV1,
    FeishuSender,
)
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.hermes_runs_client import (
    ADVISORY_SESSION,
    CREDENTIAL_NAME,
    HERMES_RUNS_CONTRACT_V1,
    HermesRunsClient,
    RunsError,
    hermes_loopback_advisory_backend,
    make_tiered_advisory_request,
    scoped_credential,
)
from quant_agent_bridge.manual_journal import ManualTradeJournal
from quant_agent_bridge.opportunity_watchlist import OpportunityWatchlist
from quant_agent_bridge.outbox import CardUpdateKey, CardUpdateOutbox
from quant_agent_bridge.trade_memory import TradeMemory
from quant_core.event_bus import EventBus, EventBusPolicy
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, digest, encode
from quant_core.monitoring_contracts import (
    LockedAccountContextProvider,
    utc_timestamp,
)
from quant_core.portfolio_risk import (
    InstrumentConstraints,
    OwnerRiskPolicy,
    PositionSizingV1,
    size_position_fixed_r,
)
from quant_core.position_guardian import DELIVERY_LABEL_NO_LLM, GUARDIAN_ALERT_SCHEMA, GUARDIAN_DISCLAIMER, GuardianAlertV1

from test_i1_monitoring import TICK, genuine_card, radar_response
from test_w2_fix_b1_integration import NOW, _assessment
from test_w2b1_triage_sizing_llm_guardian import _fresh_account, _orders

SENDER = "ou_client01_owner"
OTHER = "ou_client01_other"
GATEWAY_KEY = b"synthetic-client01-gateway-key!!"
ACTION_KEY = b"synthetic-client01-action-key!!!"
SYNTH_TOKEN = "mock-client01-hermes-runs-token-only"
RUN_ID = "run_" + "a" * 32


def _collect_collapsibles(node) -> list[dict]:
    found: list[dict] = []
    if isinstance(node, dict):
        if node.get("tag") == "collapsible_panel":
            found.append(node)
        for val in node.values():
            found.extend(_collect_collapsibles(val))
    elif isinstance(node, list):
        for item in node:
            found.extend(_collect_collapsibles(item))
    return found


def _owner_policy(*, revoked: bool = False) -> AdvisoryEligibilityPolicyV1:
    return AdvisoryEligibilityPolicyV1.owner_personal_advisory_pilot(
        owner_authorization_ref="OWNER-CLIENT01-OFFLINE",
        policy_version="1.3",
        revoked=revoked,
    )


def _horizon_card_and_context(
    *,
    symbol: str = "BTCUSDT",
    status: str = "WATCH",
    direction: str = "LONG",
    strategy_id: str = "SWING_SHORT_TREND_V1",
    horizon_lane: str = "SWING_SHORT",
    entry_low: str = "119038.30",
    entry_high: str = "119038.30",
    hard_stop: str | None = None,
    invalidation_price: str | None = None,
    targets: list[dict] | None = None,
    scan: int = 1,
    tick: int = TICK,
    lane: str = "PERSONAL_PUBLIC_MARKET_GENUINE",
    regime: str = "1D_UP|4H_UP",
    expires_offset_ms: int = 3_600_000,
    funding_rate: str | None = "-0.000100",
    atr_4h: str | None = None,
):
    card = genuine_card(tick, symbol=symbol, status=status, scan=scan)
    if lane != "PERSONAL_PUBLIC_MARKET_GENUINE":
        card["evidence"] = lane
        card["evaluation_receipt"] = card["evaluation_receipt"] | {
            "source_lane": lane,
            "source_origin": "FIXTURE",
        }
    ep_id = digest(["client01-ep", symbol, strategy_id, direction, scan])
    card["episode_id"] = ep_id
    card["strategy"] = strategy_id
    card["strategy_id"] = strategy_id
    card["strategy_version"] = "1"
    card["horizon_lane"] = horizon_lane
    card["episode"] = {
        "episode_id": ep_id,
        "group_id": digest(["client01-grp", symbol]),
        "symbol": symbol,
        "direction": direction,
        "horizon_lane": horizon_lane,
        "expires_at_ms": card["evaluated_ms"] + expires_offset_ms,
        "state": status,
    }
    if hard_stop is None:
        hard_stop = "117641.30" if direction == "LONG" else "120435.30"
    if targets is None:
        if direction == "LONG":
            targets = [
                {"label": "TP1", "price": "121133.80", "exit_fraction": "0.50"},
                {"label": "TP2", "price": "122530.80", "exit_fraction": "0.30"},
            ]
        else:
            targets = [
                {"label": "TP1", "price": "116942.80", "exit_fraction": "0.50"},
                {"label": "TP2", "price": "115545.80", "exit_fraction": "0.30"},
            ]
    plan = {
        "direction": direction,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "hard_stop": hard_stop,
        "targets": targets,
    }
    if invalidation_price is not None:
        plan["invalidation_price"] = invalidation_price
    if atr_4h is not None:
        plan["atr_4h"] = atr_4h
    card["plan"] = plan
    mark_vals = {"markPrice": entry_low}
    if funding_rate is not None:
        mark_vals["lastFundingRate"] = funding_rate
    card["card_context"] = {
        "quote": {"age_ms": 800, "values": {"bidPrice": entry_low, "askPrice": entry_high}},
        "mark": {"age_ms": 900, "values": mark_vals},
    }
    card["card_id"] = digest(["client01-card", symbol, strategy_id, direction, scan, status, entry_low, hard_stop])
    context = radar_response(card, tick, regime=regime)
    if lane != "PERSONAL_PUBLIC_MARKET_GENUINE":
        context["context"] = context["context"] | {"namespace": "RESEARCH_OFFLINE", "basis": "SYNTHETIC"}
    return card, context


def _bound_metadata(
    card: dict,
    policy: AdvisoryEligibilityPolicyV1,
    *,
    sizing: PositionSizingV1 | None = None,
    conflict_tags: tuple[str, ...] = (),
    conflicting_ids: tuple[str, ...] = (),
    now_ms: int = NOW,
) -> AdvisoryMetadataV1:
    record = policy.qualification_for(card["strategy_id"], card["strategy_version"])
    decision = policy.evaluate(
        record,
        legacy_market_status=card["market_status"],
        requested_risk_profile=sizing.risk_profile if sizing and sizing.risk_profile else policy.default_risk_profile,
        conflict_tags=conflict_tags,
        conflicting_opportunity_ids=conflicting_ids,
        sizing=sizing,
        now_ms=now_ms,
        card=card,
    )
    return AdvisoryMetadataV1.from_decision(
        decision, authoritative_policy=policy, card=card, sizing=sizing,
    )


def _verified_advisory(card: dict, context: dict, *, meta: AdvisoryMetadataV1 | None = None, now_ms: int = NOW):
    event, = classify_candidate_events(card, context, tick_ms=TICK)
    account = LockedAccountContextProvider().read()
    tier, _ = route_advisory_tier(event, card=card, advisory_metadata=meta, now_ms=now_ms)
    if tier == "ZERO":
        tier = "FAST"
    prompt = advisory_prompt_v2(
        event, account, tier=tier, card=card, market_context=context, advisory_metadata=meta, now_ms=now_ms,
    )
    reply = FixtureAdvisoryV2Backend().generate(
        prompt, model_requested="fixture-v1", max_input_tokens=16_384, max_output_tokens=2048, timeout_ms=5000,
    )
    auth_nums = build_authoritative_numbers(event, card=card)
    advisory = verify_advisory_v2(
        reply,
        event,
        account,
        tier=tier,
        authoritative_numbers=auth_nums,
        model_requested="fixture-v1",
        now_ms=now_ms,
        max_output_tokens=2048,
        require_evidence_refs=True,
        advisory_metadata=meta,
    )
    return event, advisory


@contextmanager
def _mock_hermes_runs_server(*, behavior: str = "completed", model_echo: str | None = None, provider_echo: str = "fixture-provider"):
    """Isolated loopback-only Hermes Runs mock bound to ephemeral port 0 (never probes 8642)."""
    calls = []
    seen_payloads = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def _send(self, code: int, body: dict, headers: dict | None = None):
            raw = encode(body).encode("utf-8")
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            assert self.headers.get("Authorization") == "Bearer " + SYNTH_TOKEN
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw)
            calls.append(("POST", self.path))
            if self.path == f"/v1/runs/{RUN_ID}/stop":
                self._send(200, {"run_id": RUN_ID, "status": "stopping"})
                return
            assert self.path == "/v1/runs"
            assert self.headers.get("X-Hermes-Session-Key") == ADVISORY_SESSION
            assert self.headers.get("Idempotency-Key", "").startswith("quant-v1-")
            seen_payloads.append(body)
            if behavior == "admission_ambiguous":
                self.close_connection = True
                return
            self._send(
                202,
                {"run_id": RUN_ID, "status": "started", "replayed": False},
                {"X-Hermes-Session-Key": ADVISORY_SESSION},
            )

        def do_GET(self):
            assert self.headers.get("Authorization") == "Bearer " + SYNTH_TOKEN
            assert self.path == f"/v1/runs/{RUN_ID}"
            calls.append(("GET", self.path))
            if behavior == "waiting_for_approval":
                self._send(200, {"object": "hermes.run", "run_id": RUN_ID, "status": "waiting_for_approval"})
                return
            first_read = calls.count(("GET", self.path)) == 1
            if behavior == "transient_get_stall" and first_read:
                Event().wait(4.2)
                self._send(503, {})
                return
            if behavior == "blocked_get" or (behavior == "recover_terminal" and first_read):
                Event().wait(2)
                return
            if behavior == "slow":
                self._send(200, {"object": "hermes.run", "run_id": RUN_ID, "status": "running"})
                return
            if behavior == "failed":
                self._send(200, {"object": "hermes.run", "run_id": RUN_ID, "status": "failed"})
                return
            req_input = json.loads(seen_payloads[-1]["input"])
            reply = FixtureAdvisoryV2Backend(model_executed=model_echo or seen_payloads[-1]["model"]).generate(
                encode(req_input).encode("utf-8"),
                model_requested=seen_payloads[-1]["model"],
                max_input_tokens=16_384,
                max_output_tokens=2048,
                timeout_ms=5000,
            )
            self._send(
                200,
                {
                    "object": "hermes.run",
                    "run_id": RUN_ID,
                    "status": "completed",
                    "session_id": "mock-hermes-session-1",
                    "runtime": {
                        "provider": provider_echo,
                        "model": model_echo or seen_payloads[-1]["model"],
                        "route_source": "loopback_fixture",
                    },
                    "usage": {"input_tokens": 412, "output_tokens": 128, "total_tokens": 540},
                    "output": reply.output.decode("utf-8"),
                },
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield port, calls, seen_payloads
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.fixture
def synth_credentials(tmp_path: Path) -> Path:
    directory = tmp_path / "creds"
    directory.mkdir(mode=0o700)
    token_file = directory / CREDENTIAL_NAME
    token_file.write_text(SYNTH_TOKEN, encoding="ascii")
    token_file.chmod(0o400)
    return directory


# ---------------------------------------------------------------------------
# 1. Unified V4 JSON 2.0 Renderer: LONG / SHORT / Precision / Fractions / Panels
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("direction,regime,expected_header,expected_sign", [
    ("LONG", "1D_UP|4H_UP", "turquoise", "−"),
    ("SHORT", "1D_DOWN|4H_DOWN", "orange", "+"),
])
def test_unified_v4_long_and_short_semantic_style_and_collapsed_defaults(
    direction, regime, expected_header, expected_sign,
):
    policy = _owner_policy()
    card, context = _horizon_card_and_context(direction=direction, regime=regime)
    meta = _bound_metadata(card, policy)
    event, advisory = _verified_advisory(card, context, meta=meta)

    result = render_opportunity_candidate(
        card,
        market_context=context,
        event=event,
        advisory=advisory,
        advisory_metadata=meta,
        authoritative_policy=policy,
        risk_policy=OwnerRiskPolicy.from_profile("CONSERVATIVE_PILOT"),
        now_ms=NOW,
    )
    assert result["render_mode"] == "UNIFIED_PREMIUM_V4"
    v4 = result["card_unified"]
    assert v4["schema"] == "2.0"
    assert v4["config"]["update_multi"] is True
    assert "style" not in v4["config"]
    assert v4["header"]["template"] == expected_header
    expected_dir = "多" if direction == "LONG" else "空"
    assert f"BTCUSDT · {expected_dir} · 观察中" == v4["header"]["title"]["content"]

    # Every collapsible panel MUST default to collapsed (expanded == False)
    panels = _collect_collapsibles(v4)
    assert len(panels) == 2
    assert all(panel["expanded"] is False for panel in panels)
    titles = [panel["header"]["title"]["content"] for panel in panels]
    assert titles == ["L1 · 分析详情", "L2 · 工程与审计"]

    blob = json.dumps(v4, ensure_ascii=False)
    assert "UNVALIDATED" in blob
    assert "ADVISORY_ELIGIBLE" in blob
    assert "TRADE=DISABLED" in blob
    assert "UTC+8" in blob
    assert f"{expected_sign}1.17%" in blob
    assert "0.25%–0.50%" in blob
    assert "LLM_VERIFIED" in blob
    # Exact weighted scenarios for 50%/30%/20% @ +1.50R/+2.50R
    assert "−1.00R" in blob and "+0.25R" in blob and "+1.30R" in blob


def test_varying_tp_fractions_tick_precision_entry_band_and_unavailable_fields():
    policy = _owner_policy()
    # Sub-cent token with 6 decimal tick precision, entry band, distinct invalidation vs hard stop,
    # 40% / 40% / 20% exit fractions, and explicit Net R on TP1 only.
    card, context = _horizon_card_and_context(
        symbol="HYPEUSDT",
        direction="LONG",
        entry_low="0.004200",
        entry_high="0.004250",
        hard_stop="0.004100",
        invalidation_price="0.004050",
        targets=[
            {"label": "TP1", "price": "0.004550", "net_r": "1.92", "exit_fraction": "0.40"},
            {"label": "TP2", "price": "0.004850", "exit_fraction": "0.40"},
        ],
        funding_rate=None,
    )
    meta = _bound_metadata(card, policy)
    result = render_opportunity_candidate(
        card,
        market_context=context,
        advisory_metadata=meta,
        authoritative_policy=policy,
        now_ms=NOW,
    )
    view = result["view"]
    v4 = result["card_unified"]
    blob = json.dumps(v4, ensure_ascii=False)

    # Exact tick precision preserved verbatim (no 2-decimal truncation!)
    assert "0.004200" in blob
    assert "0.004250" in blob
    assert "0.004100" in blob
    assert "0.004050" in blob
    assert "0.004550" in blob
    assert "0.004850" in blob
    # Entry band vs reference distinguished
    assert view.is_entry_band is True
    assert "入场区间" in blob
    # Hard stop vs invalidation distinguished (V5 separates 计划止损价 in L0 and 结构失效位 in L1)
    assert view.stop_semantics == "DISTINCT_HARD_STOP_AND_INVALIDATION"
    assert "计划止损价" in blob
    assert "结构失效位 0.004050" in blob
    # Net R vs Gross R distinguished
    assert "净 1.92R / 毛 2.00R" in blob
    assert "净 未提供R / 毛 4.00R" in blob
    # Varying exit fractions 40%/40%/20% -> exact integer weights (2, 2, 1)
    assert [(lbl, w) for lbl, _, w in view.exit_allocation.segments] == [("TP1", 2), ("TP2", 2), ("尾仓", 1)]
    assert "减仓 40%" in blob
    # Unavailable fields stay unavailable (ATR, leverage cap, sizing quantity/risk)
    assert view.market_state.atr_4h is None
    assert view.risk.quantity is None
    assert view.risk.leverage_cap == "未提供"
    assert "仓位暂不可用" in blob and "未提供" in blob

    # When NO exit fractions are supplied, NEVER hardcode 50%/30%/20%
    card_no_frac, ctx_no_frac = _horizon_card_and_context(
        symbol="ETHUSDT",
        entry_low="3200.50",
        entry_high="3200.50",
        hard_stop="3120.00",
        targets=[
            {"label": "TP1", "price": "3321.25"},
            {"label": "TP2", "price": "3401.75"},
        ],
    )
    meta_nf = _bound_metadata(card_no_frac, policy)
    res_nf = render_opportunity_candidate(
        card_no_frac, market_context=ctx_no_frac, advisory_metadata=meta_nf, authoritative_policy=policy, now_ms=NOW,
    )
    assert res_nf["view"].exit_allocation.available is False
    nf_blob = json.dumps(res_nf["card_unified"], ensure_ascii=False)
    assert "减仓" not in nf_blob
    assert "减仓50%" not in nf_blob and "TP1 50%" not in nf_blob and "119,038.30" not in nf_blob


@pytest.mark.parametrize(
    ("raw_leverage", "expected"),
    [
        (Decimal("1"), "1x"),
        (Decimal("3"), "3x"),
        (Decimal("3.0"), "3x"),
        (Decimal("3.50"), "3.5x"),
        (Decimal("10"), "10x"),
        (Decimal("20"), "20x"),
        (Decimal("100"), "100x"),
        ("10", "10x"),
        ("10.00", "10x"),
    ],
)
def test_integer_and_decimal_leverage_formatting_preserves_trailing_integer_zeros(raw_leverage, expected):
    from quant_agent_bridge.unified_opportunity_view import build_unified_opportunity_view

    policy = _owner_policy()
    card, _ = _horizon_card_and_context(symbol="BTCUSDT")
    meta = _bound_metadata(card, policy)
    view = build_unified_opportunity_view(
        card, advisory_metadata=meta, authoritative_policy=policy, instrument_leverage=raw_leverage, now_ms=NOW,
    )
    assert view.risk.leverage_cap == expected


def test_actual_risk_profile_sizing_not_fixed_two_percent():
    policy = _owner_policy()
    acct = _fresh_account(equity="10000", available="10000", initial="0", gross="0", net="0", lev="0", count=0, now=NOW)
    inst = InstrumentConstraints(Decimal("0.001"), Decimal("0.1"), Decimal("0.001"), Decimal("10"))
    pilot = OwnerRiskPolicy.from_profile("CONSERVATIVE_PILOT", per_trade_risk_pct=Decimal("0.005"), max_portfolio_risk_pct=Decimal("0.02"))
    sized = size_position_fixed_r(
        account=acct,
        positions=(),
        symbol="BTCUSDT",
        direction="LONG",
        entry_price="100000.0",
        stop_price="99000.0",
        instrument=inst,
        policy=pilot,
        open_orders=_orders(now=NOW),
        now_ms=NOW,
        instrument_leverage="3",
        maintenance_margin_rate="0.005",
    )
    assert sized.status == "OK"
    card, context = _horizon_card_and_context(
        entry_low="100000.0", entry_high="100000.0", hard_stop="99000.0",
        targets=[{"label": "TP1", "price": "101500.0"}, {"label": "TP2", "price": "102500.0"}],
    )
    meta = _bound_metadata(card, policy, sizing=sized)
    res = render_opportunity_candidate(
        card,
        market_context=context,
        advisory_metadata=meta,
        authoritative_policy=policy,
        sizing=sized,
        risk_policy=pilot,
        instrument_leverage="3",
        now_ms=NOW,
    )
    blob = json.dumps(res["card_unified"], ensure_ascii=False)
    assert sized.quantity in blob
    assert "0.50%" in blob and "0.25%–0.50%" in blob
    assert "3x" in blob
    assert "CONSERVATIVE_PILOT" in blob


# ---------------------------------------------------------------------------
# 2. Terminal / Historical Isolation / Dual Mode / Guardian / B2 Compatibility
# ---------------------------------------------------------------------------


def test_watch_terminal_and_historical_demo_isolation():
    policy = _owner_policy()
    # Historical demo card: clearly expired & no state-writing actions allowed
    hist_card, hist_ctx = _horizon_card_and_context()
    hist_meta = _bound_metadata(hist_card, policy)
    hist = render_opportunity_candidate(
        hist_card,
        market_context=hist_ctx,
        advisory_metadata=hist_meta,
        authoritative_policy=policy,
        now_ms=NOW,
        is_historical_demo=True,
    )
    assert hist["view"].is_historical_demo is True
    assert hist["view"].is_expired is True
    assert hist["view"].allow_state_writing_actions is False
    hist_blob = json.dumps(hist["card_unified"], ensure_ascii=False)
    assert "历史已过期" in hist_blob and "非实时信号" in hist_blob and "历史演示" in hist_blob
    with pytest.raises(BridgeError, match="^REVIEW_CALLBACK_HISTORICAL_FORBIDDEN$"):
        with_unified_review_buttons(
            hist["card_unified"], hist_card, chat_id=HOME_CHAT, sender_open_id=SENDER,
            signing_key=ACTION_KEY, view=hist["view"], is_historical_demo=True,
        )

    # Terminal INVALID card: red template, no state-writing actions allowed
    inv_card, inv_ctx = _horizon_card_and_context(status="INVALID", scan=2)
    # B2 card in INVALID status (metadata optional for frozen B2)
    inv_b2 = genuine_card(TICK, symbol="BTCUSDT", status="INVALID", scan=3)
    inv_b2_ctx = radar_response(inv_b2, TICK)
    inv_res = render_opportunity_candidate(inv_b2, market_context=inv_b2_ctx, now_ms=NOW)
    assert inv_res["view"].is_terminal is True
    assert inv_res["view"].allow_state_writing_actions is False
    assert inv_res["card_unified"]["header"]["template"] == "red"
    with pytest.raises(BridgeError, match="^REVIEW_CALLBACK_CARD_INVALID$"):
        with_unified_review_buttons(
            inv_res["card_unified"], inv_b2, chat_id=HOME_CHAT, sender_open_id=SENDER,
            signing_key=ACTION_KEY, view=inv_res["view"],
        )

    # Synthetic card blocked from state-writing buttons by default
    syn_card, syn_ctx = _horizon_card_and_context(lane="SYNTHETIC_QA_ONLY", scan=4)
    syn_meta = _bound_metadata(syn_card, policy)
    syn_res = render_opportunity_candidate(
        syn_card, market_context=syn_ctx, advisory_metadata=syn_meta, authoritative_policy=policy, now_ms=NOW,
    )
    assert syn_res["view"].evidence_lane == "SYNTHETIC"
    assert syn_res["view"].allow_state_writing_actions is False
    assert "SYNTHETIC" in json.dumps(syn_res["card_unified"], ensure_ascii=False)
    with pytest.raises(BridgeError, match="^REVIEW_CALLBACK_SYNTHETIC_FORBIDDEN$"):
        with_unified_review_buttons(
            syn_res["card_unified"], syn_card, chat_id=HOME_CHAT, sender_open_id=SENDER,
            signing_key=ACTION_KEY, view=syn_res["view"],
        )


def test_dual_card_fallback_b2_compatibility_and_guardian_bypass():
    # Production default policy remains DUAL_CARD (no production default switch)
    assert EventAdvisoryPolicy().render_mode == "DUAL_CARD"

    # Frozen B2 card works with DUAL_CARD and UNIFIED_PREMIUM_V4 without requiring new-strategy metadata
    b2_card = genuine_card(TICK, symbol="BTCUSDT", status="WATCH")
    b2_ctx = radar_response(b2_card, TICK)
    b2_event, = classify_candidate_events(b2_card, b2_ctx, tick_ms=TICK)
    dual = render_opportunity_candidate(b2_card, render_mode="DUAL_CARD", market_context=b2_ctx, event=b2_event)
    expected_dual = render_event_cards_v2(b2_card, b2_ctx, b2_event)
    assert dual["card_a"] == expected_dual["card_a"] == render_card(b2_card, market_context=b2_ctx)
    assert dual["card_b"] is None and dual["card_unified"] is None

    # Critical Guardian alert remains strictly deterministic NO_LLM
    alert = GuardianAlertV1(
        schema=GUARDIAN_ALERT_SCHEMA,
        alert_id=digest(["client01-guardian"]),
        generated_utc=utc_timestamp(NOW),
        alert_type="UNPROTECTED_POSITION",
        severity="CRITICAL",
        symbol="BTCUSDT",
        is_off_universe=False,
        protection_status="UNPROTECTED",
        mark_price="100000",
        liquidation_price="90000",
        exchange_observed_stops=(),
        exchange_observed_order_categories=(),
        manual_plan_stop=None,
        reason_codes=("NO_EXCHANGE_PROTECTIVE_STOP",),
        message="BTCUSDT position has no exchange-observed protective stop.",
        advisory_only_disclaimer=GUARDIAN_DISCLAIMER,
        delivery_label=DELIVERY_LABEL_NO_LLM,
        bypass_llm=True,
    )
    g_card = render_guardian_alert_card(alert, native=True)
    assert g_card["header"]["template"] == "red"
    assert "未观测到保护性止损" in g_card["header"]["title"]["content"]
    assert DELIVERY_LABEL_NO_LLM in json.dumps(g_card["body"])


# ---------------------------------------------------------------------------
# 3. Stale AI, Mismatched Publication, Forged Metadata, and Deterministic Fallback
# ---------------------------------------------------------------------------


def test_stale_ai_mismatched_publication_forged_metadata_and_fallback():
    policy = _owner_policy()
    card, context = _horizon_card_and_context()
    meta = _bound_metadata(card, policy)
    event, advisory = _verified_advisory(card, context, meta=meta, now_ms=NOW)

    # 1. Stale AI rejected by default, degrades cleanly in FALLBACK mode
    with pytest.raises(BridgeError, match="^UNIFIED_ADVISORY_STALE$"):
        render_opportunity_candidate(
            card, market_context=context, event=event, advisory=advisory,
            advisory_metadata=meta, authoritative_policy=policy,
            now_ms=NOW + 400_000, max_advisory_age_ms=300_000,
        )
    degraded = render_opportunity_candidate(
        card, market_context=context, event=event, advisory=advisory,
        advisory_metadata=meta, authoritative_policy=policy,
        now_ms=NOW + 400_000, max_advisory_age_ms=300_000, stale_advisory_policy="FALLBACK",
    )
    assert degraded["view"].advisory.state == "FALLBACK"
    assert degraded["view"].advisory.delivery_label == DELIVERY_LABEL_FALLBACK
    assert advisory.grounded_thesis not in json.dumps(degraded["card_unified"], ensure_ascii=False)

    # 2. Mismatched publication rejected fail-closed
    card2, ctx2 = _horizon_card_and_context(scan=99)
    meta2 = _bound_metadata(card2, policy)
    with pytest.raises(BridgeError, match="^UNIFIED_ADVISORY_BINDING_MISMATCH$"):
        render_opportunity_candidate(
            card2, market_context=ctx2, advisory=advisory,
            advisory_metadata=meta2, authoritative_policy=policy, now_ms=NOW,
        )

    # 3. Forged metadata (tampered economic_status, revoked policy, missing metadata on new strategy)
    forged = replace(meta, economic_status="ECONOMICALLY_QUALIFIED")
    with pytest.raises(BridgeError, match="^ADVISORY_METADATA_BINDING_MISMATCH$"):
        render_opportunity_candidate(
            card, market_context=context, advisory_metadata=forged, authoritative_policy=policy, now_ms=NOW,
        )
    revoked_policy = _owner_policy(revoked=True)
    with pytest.raises(BridgeError, match="^ADVISORY_METADATA_BINDING_MISMATCH$"):
        render_opportunity_candidate(
            card, market_context=context, advisory_metadata=meta, authoritative_policy=revoked_policy, now_ms=NOW,
        )
    with pytest.raises(BridgeError, match="^ADVISORY_METADATA_REQUIRED_FOR_NEW_STRATEGY$"):
        render_opportunity_candidate(card, market_context=context, now_ms=NOW)

    # 4. Fallback advisory object renders deterministic Core card cleanly
    fb = fallback_advisory_v2(
        event, LockedAccountContextProvider().read(), tier="FAST", model_requested="fixture-v1", now_ms=NOW,
    )
    fb_res = render_opportunity_candidate(
        card, market_context=context, event=event, advisory=fb,
        advisory_metadata=meta, authoritative_policy=policy, now_ms=NOW,
    )
    assert fb_res["view"].advisory.state == "FALLBACK"
    assert DELIVERY_LABEL_FALLBACK in json.dumps(fb_res["card_unified"], ensure_ascii=False)
    # Geometry strictly preserved from Core
    assert fb_res["view"].entry_reference == "119038.30"
    assert fb_res["view"].hard_stop == "117641.30"


# ---------------------------------------------------------------------------
# 4. Bounded Offline Hermes Loopback Runs Client & Causal Context
# ---------------------------------------------------------------------------


def test_hermes_loopback_runs_contract_credentials_causal_context_and_tiers(private_state, synth_credentials):
    assert HERMES_RUNS_CONTRACT_V1["host"] == "127.0.0.1"
    assert HERMES_RUNS_CONTRACT_V1["proposed_port"] == 8642
    assert HERMES_RUNS_CONTRACT_V1["live_socket_verification"] == "NOT_VERIFIED"
    assert CORE_CAUSAL_CONTEXT_INTERFACE_PROPOSAL["status"] == "PROPOSED_NOT_IMPLEMENTED_IN_CORE"

    # Protected credential path resolution (zero secret leakage)
    bad_dir = synth_credentials / ".."
    with pytest.raises(RunsError, match="RUNS_CREDENTIAL_DIRECTORY"):
        scoped_credential(bad_dir, CREDENTIAL_NAME)
    with pytest.raises(RunsError, match="CREDENTIAL_NAME_UNAPPROVED"):
        scoped_credential(synth_credentials, "other-secret")
    with pytest.raises(RunsError, match="RUNS_TIER_ZERO_FORBIDDEN"):
        make_tiered_advisory_request(b"{}", provider="fixture-provider", model="gpt-5-fast", routing_tier="ZERO")
    client = HermesRunsClient(synth_credentials, port=8642)
    assert SYNTH_TOKEN not in repr(client)

    # Causal context: explicit fields preserved, missing ATR stays UNAVAILABLE (never fabricated), zero raw account IDs
    policy = _owner_policy()
    card, context = _horizon_card_and_context(
        entry_low="119038.30", entry_high="119050.00", hard_stop="117641.30", invalidation_price="117500.00",
    )
    meta = _bound_metadata(card, policy)
    event, = classify_candidate_events(card, context, tick_ms=TICK)
    causal = build_causal_advisory_context(
        event, card=card, market_context=context, risk_policy=OwnerRiskPolicy.from_profile("CONSERVATIVE_PILOT"),
    )
    assert causal["atr"]["status"] == "UNAVAILABLE"
    assert causal["atr"]["atr_4h"] is None
    assert causal["atr"]["core_interface_gap"] == "CORE_ATR_EXPORT_PROPOSED"
    assert causal["trigger_geometry"]["invalidation_price"] == "117500.00"
    assert causal["trigger_geometry"]["hard_stop"] == "117641.30"
    assert causal["fees_and_costs"]["fee_bps"] == "5"
    assert causal["funding_provenance"]["provenance"] == "RADAR_V2_SETTLED"
    assert causal["quote_provenance"]["source_publication_sha256"] == event.source_publication_sha256

    # End-to-end EventAdvisoryGate over loopback mock Hermes Runs server (FAST -> UNIFIED_PREMIUM_V4)
    bus = EventBus(private_state / "hermes_bus.sqlite", EventBusPolicy(enabled=True, cooldown_seconds=0))
    bus.publish([event], now_ms=NOW)
    gate_policy = EventAdvisoryPolicy(
        enabled=True,
        advisory_version="v2",
        render_mode="UNIFIED_PREMIUM_V4",
        model_requested="gpt-5-fast",
        fast_model_requested="gpt-5-fast",
        strong_model_requested="gpt-5-strong",
        native_provider="fixture-provider",
        max_input_tokens=16_384,
        max_output_tokens=2048,
        timeout_ms=3000,
    )
    with _mock_hermes_runs_server(behavior="completed") as (port, calls, seen):
        backend = hermes_loopback_advisory_backend(synth_credentials, "fixture-provider", port=port, poll_interval_s=0.01)
        gate = EventAdvisoryGate(bus, gate_policy, backend)
        outcome = gate.run_one_v2(
            clock_ms=lambda: NOW,
            load_card=lambda _: (card, context),
            load_context=lambda *_: _assessment(card, context) | {
                "advisory_metadata": meta,
                "authoritative_policy": policy,
                "risk_policy": OwnerRiskPolicy.from_profile("CONSERVATIVE_PILOT"),
            },
        )
    assert outcome["status"] == "READY_FOR_DELIVERY"
    assert outcome["render_mode"] == "UNIFIED_PREMIUM_V4"
    assert outcome["routing_tier"] == "FAST"
    assert outcome["delivery_label"] == DELIVERY_LABEL_VERIFIED
    assert outcome["card_unified"]["schema"] == "2.0"
    assert outcome["card_a"] is None and outcome["card_b"] is None
    assert outcome["provider_usage"]["input_tokens"] == 412
    assert outcome["provider_usage"]["output_tokens"] == 128
    assert calls[0] == ("POST", "/v1/runs") and calls[1] == ("GET", f"/v1/runs/{RUN_ID}")
    assert SYNTH_TOKEN not in json.dumps(outcome)
    assert "causal_context" in json.loads(seen[0]["input"])


@pytest.mark.parametrize("behavior,provider_echo,expected_reason", [
    ("waiting_for_approval", "fixture-provider", "BACKEND_ERROR"),
    ("completed", "wrong-provider", "BACKEND_ERROR"),
    ("slow", "fixture-provider", "BACKEND_TIMEOUT"),
    ("blocked_get", "fixture-provider", "BACKEND_TIMEOUT"),
    ("admission_ambiguous", "fixture-provider", "BACKEND_ERROR"),
])
def test_hermes_loopback_approval_drift_and_timeout_degrade_to_unified_fallback(
    private_state, synth_credentials, behavior, provider_echo, expected_reason,
):
    policy = _owner_policy()
    card, context = _horizon_card_and_context(scan=7)
    meta = _bound_metadata(card, policy)
    event, = classify_candidate_events(card, context, tick_ms=TICK)
    bus = EventBus(private_state / f"hermes_fb_{behavior}_{provider_echo}.sqlite", EventBusPolicy(enabled=True, cooldown_seconds=0))
    bus.publish([event], now_ms=NOW)
    gate_policy = EventAdvisoryPolicy(
        enabled=True,
        advisory_version="v2",
        render_mode="UNIFIED_PREMIUM_V4",
        model_requested="gpt-5-fast",
        native_provider="fixture-provider",
        max_input_tokens=16_384,
        max_output_tokens=2048,
        timeout_ms=500 if behavior in ("slow", "blocked_get") else 3000,
    )
    with _mock_hermes_runs_server(behavior=behavior, provider_echo=provider_echo) as (port, calls, _):
        backend = hermes_loopback_advisory_backend(synth_credentials, "fixture-provider", port=port, poll_interval_s=0.01)
        gate = EventAdvisoryGate(bus, gate_policy, backend)
        started = monotonic()
        outcome = gate.run_one_v2(
            clock_ms=lambda: NOW,
            load_card=lambda _: (card, context),
            load_context=lambda *_: _assessment(card, context) | {
                "advisory_metadata": meta,
                "authoritative_policy": policy,
            },
        )
        elapsed = monotonic() - started
    assert outcome["status"] == "READY_FOR_DELIVERY"
    assert outcome["reason"] == expected_reason
    assert outcome["delivery_label"] == DELIVERY_LABEL_FALLBACK
    assert outcome["card_a_delivery_ready"] is True
    assert outcome["card_unified"]["schema"] == "2.0"
    assert DELIVERY_LABEL_FALLBACK in json.dumps(outcome["card_unified"], ensure_ascii=False)
    if behavior == "waiting_for_approval":
        assert ("POST", f"/v1/runs/{RUN_ID}/stop") in calls

    if behavior == "admission_ambiguous":
        assert calls == [("POST", "/v1/runs")]
    if behavior == "blocked_get":
        assert elapsed < 1.5
        assert calls == [
            ("POST", "/v1/runs"), ("GET", f"/v1/runs/{RUN_ID}"),
            ("GET", f"/v1/runs/{RUN_ID}"), ("POST", f"/v1/runs/{RUN_ID}/stop"),
        ]


@pytest.mark.parametrize("behavior,timeout_ms", [("transient_get_stall", 8000), ("recover_terminal", 1000)])
def test_hermes_loopback_recovers_terminal_status_without_duplicate_admission_or_stop(
    synth_credentials, behavior, timeout_ms,
):
    prompt = encode({
        "routing_tier": "FAST",
        "event": {"event_id": "fixture", "market_status": "WATCH", "symbol": "BTCUSDT"},
        "account_context": {"status": "UNAVAILABLE"},
        "evidence_refs": [],
    }).encode()
    with _mock_hermes_runs_server(behavior=behavior) as (port, calls, _):
        backend = hermes_loopback_advisory_backend(synth_credentials, "fixture-provider", port=port)
        reply = backend.generate(
            prompt, model_requested="gpt-5-fast",
            max_input_tokens=4096, max_output_tokens=512, timeout_ms=timeout_ms,
        )
    assert reply.model_executed == "gpt-5-fast"
    assert calls == [
        ("POST", "/v1/runs"), ("GET", f"/v1/runs/{RUN_ID}"), ("GET", f"/v1/runs/{RUN_ID}"),
    ]


# ---------------------------------------------------------------------------
# 5. Isolated Card Update Primitives & Duplicate Callback Protection
# ---------------------------------------------------------------------------


def _write_feishu_config(state: Path) -> tuple[Path, str]:
    raw = json.dumps({
        "app_id": "cli_client01",
        "app_secret": "synthetic-client01-secret",
        "receive_id": HOME_CHAT,
        "receive_id_type": "chat_id",
        "base_url": "https://127.0.0.1:4443",
    }).encode("utf-8")
    path = state / "feishu.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
    import hashlib
    return path, hashlib.sha256(raw).hexdigest()


def test_isolated_card_update_primitives_lifecycle_ambiguity_and_terminal_guard(private_state):
    assert NATIVE_CARD_UPDATE_VERIFICATION_STATUS == "NOT_VERIFIED"
    assert NATIVE_CARD_UPDATE_DEFAULT_ENABLED is False
    contract = FeishuCardUpdateContractV1()
    assert contract.verification_status == "NOT_VERIFIED" and contract.default_enabled is False

    cfg_path, cfg_sha = _write_feishu_config(private_state)
    Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    sender = FeishuSender(AgentFacade(private_state), config_path=cfg_path)
    policy = _owner_policy()
    card_v1, ctx_v1 = _horizon_card_and_context(scan=10)
    meta_v1 = _bound_metadata(card_v1, policy)
    msg_id = "om_client01_orig_001"

    # Default OFF fails closed before touching outbox or transport
    with pytest.raises(BridgeError, match="^CARD_UPDATE_DEFAULT_OFF_NOT_VERIFIED$"):
        sender.update_unified_card(
            original_message_id=msg_id, revision=1, card=card_v1, market_context=ctx_v1,
            advisory_metadata=meta_v1, authoritative_policy=policy,
            expected_receive_id=HOME_CHAT, expected_config_sha256=cfg_sha,
            authorized=lambda: True, clock_ms=lambda: NOW,
        )
    # Opt-in without explicit mock transport still fails closed (native API NOT_VERIFIED)
    with pytest.raises(BridgeError, match="^CARD_UPDATE_NATIVE_API_NOT_VERIFIED$"):
        sender.update_unified_card(
            original_message_id=msg_id, revision=1, card=card_v1, market_context=ctx_v1,
            advisory_metadata=meta_v1, authoritative_policy=policy,
            expected_receive_id=HOME_CHAT, expected_config_sha256=cfg_sha,
            authorized=lambda: True, clock_ms=lambda: NOW, enable_card_update=True,
        )

    calls = []
    mode = ["ok"]

    def mock_transport(orig_id, rendered, key, config):
        calls.append((orig_id, key.revision, key.lifecycle_status))
        if mode[0] == "ok":
            return 200, {"code": 0}
        if mode[0] == "fail":
            return 400, {"code": 99991}
        raise ConnectionError("synthetic disconnect")

    common = dict(
        original_message_id=msg_id,
        expected_receive_id=HOME_CHAT,
        expected_config_sha256=cfg_sha,
        authorized=lambda: True,
        clock_ms=lambda: NOW,
        enable_card_update=True,
        update_transport=mock_transport,
    )

    # Rev 1 ACK + idempotent repeat (zero second transport call)
    r1 = sender.update_unified_card(
        revision=1, card=card_v1, market_context=ctx_v1,
        advisory_metadata=meta_v1, authoritative_policy=policy, **common,
    )
    assert r1["status"] == "UPDATED" and r1["confirmation_status"] == "PROVIDER_ACK"
    assert r1["native_update_api_status"] == "NOT_VERIFIED"
    r1_repeat = sender.update_unified_card(
        revision=1, card=card_v1, market_context=ctx_v1,
        advisory_metadata=meta_v1, authoritative_policy=policy, **common,
    )
    assert r1_repeat["status"] == "ALREADY_UPDATED" and len(calls) == 1
    assert stat.S_IMODE(CardUpdateOutbox(private_state).path.stat().st_mode) == 0o600

    # Rev 2 ambiguous disconnect -> preserved AMBIGUOUS, no automatic resend, blocks Rev 3 until reconciled
    mode[0] = "disconnect"
    r2_ambig = sender.update_unified_card(
        revision=2, card=card_v1, market_context=ctx_v1,
        advisory_metadata=meta_v1, authoritative_policy=policy, **common,
    )
    assert r2_ambig["status"] == "UNKNOWN_UPDATE" and r2_ambig["confirmation_status"] == "AMBIGUOUS"
    r2_retry = sender.update_unified_card(
        revision=2, card=card_v1, market_context=ctx_v1,
        advisory_metadata=meta_v1, authoritative_policy=policy, **common,
    )
    assert r2_retry["status"] == "UNKNOWN_UPDATE" and len(calls) == 2

    with pytest.raises(BridgeError, match="^CARD_UPDATE_PRIOR_AMBIGUOUS$"):
        sender.update_unified_card(
            revision=3, card=card_v1, market_context=ctx_v1,
            advisory_metadata=meta_v1, authoritative_policy=policy, **common,
        )

    # Reconcile Rev 2 via outbox
    u_outbox = CardUpdateOutbox(private_state)
    rev2_rendered = render_opportunity_candidate(
        card_v1, market_context=ctx_v1, advisory_metadata=meta_v1, authoritative_policy=policy, revision=2, now_ms=NOW,
    )["card_unified"]
    rev2_key = CardUpdateKey(
        original_message_id=msg_id,
        receive_id=HOME_CHAT,
        episode_id=card_v1["episode_id"],
        candidate_id=card_v1["card_id"],
        source_publication_sha256=card_v1["evaluation_receipt"]["source_publication_sha256"],
        revision=2,
        lifecycle_status="WATCH",
        payload_digest=digest(rev2_rendered),
    )
    assert u_outbox.acknowledge_reconciled(rev2_key)["status"] == "UPDATED"

    # Rev 3 failure preserved FAILED with zero resend
    mode[0] = "fail"
    r3_fail = sender.update_unified_card(
        revision=3, card=card_v1, market_context=ctx_v1,
        advisory_metadata=meta_v1, authoritative_policy=policy, **common,
    )
    assert r3_fail["status"] == "FAILED" and r3_fail["confirmation_status"] == "REJECTED"
    r3_retry = sender.update_unified_card(
        revision=3, card=card_v1, market_context=ctx_v1,
        advisory_metadata=meta_v1, authoritative_policy=policy, **common,
    )
    assert r3_retry["status"] == "FAILED" and len(calls) == 3

    # Stale revision rejected (rev 1 with different payload -> conflict; rev 2 already done)
    card_other_ep, ctx_other_ep = _horizon_card_and_context(scan=11)
    meta_other = _bound_metadata(card_other_ep, policy)
    with pytest.raises(BridgeError, match="^CARD_UPDATE_IDENTITY_MISMATCH$"):
        sender.update_unified_card(
            revision=4, card=card_other_ep, market_context=ctx_other_ep,
            advisory_metadata=meta_other, authoritative_policy=policy, **common,
        )

    # Terminal transition (Rev 4 -> EXPIRED via clock_ms >= expires_at_ms), then resurrection rejected!
    mode[0] = "ok"
    expired_ms = card_v1["episode"]["expires_at_ms"] + 1000
    r4_term = sender.update_unified_card(
        revision=4, card=card_v1, market_context=ctx_v1,
        advisory_metadata=meta_v1, authoritative_policy=policy,
        original_message_id=msg_id, expected_receive_id=HOME_CHAT, expected_config_sha256=cfg_sha,
        authorized=lambda: True, clock_ms=lambda: expired_ms, enable_card_update=True, update_transport=mock_transport,
    )
    assert r4_term["status"] == "UPDATED" and r4_term["lifecycle_status"] == "EXPIRED"

    with pytest.raises(BridgeError, match="^CARD_UPDATE_TERMINAL_RESURRECTION$"):
        sender.update_unified_card(
            revision=5, card=card_v1, market_context=ctx_v1,
            advisory_metadata=meta_v1, authoritative_policy=policy, **common,
        )


def test_unified_callback_guards_duplicate_protection_and_zero_trade_actions(private_state):
    assert CALLBACK_AUTHORITY_VERIFICATION_STATUS == "NOT_VERIFIED"
    assert CALLBACK_AUTHORITY_DEFAULT_ENABLED is False
    cb_contract = FeishuCallbackContractV1()
    assert cb_contract.trade_execution_enabled is False and cb_contract.verification_status == "NOT_VERIFIED"

    policy_file = private_state / "approved.json"
    policy_file.write_text(json.dumps({SENDER: {}, OTHER: {}}))
    policy_file.chmod(0o600)

    journal_db = Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    card, context = _horizon_card_and_context(scan=20)
    with journal_db.connect(write=True) as db:
        journal_db.add_episode(db, card["episode"])
        card = journal_db.publish(db, card, [("PUBLICATION", {"evaluated_venue_ms": card["evaluated_ms"], "status": "WATCH"})])

    owner_pol = _owner_policy()
    meta = _bound_metadata(card, owner_pol)
    composed = render_opportunity_candidate(
        card, market_context=context, advisory_metadata=meta, authoritative_policy=owner_pol, now_ms=NOW,
    )
    with_buttons = with_unified_review_buttons(
        composed["card_unified"], card, chat_id=HOME_CHAT, sender_open_id=SENDER,
        signing_key=ACTION_KEY, view=composed["view"], now_ms=NOW,
    )
    # Extract signed button payloads from the JSON 2.0 column_set
    btn_row = with_buttons["body"]["elements"][-2]
    actions = {col["elements"][0]["value"]["action"]: col["elements"][0]["value"] for col in btn_row["columns"]}
    assert set(actions) == {"track", "skip", "details"}
    assert SENDER not in json.dumps(with_buttons) and ACTION_KEY.decode() not in json.dumps(with_buttons)

    interaction = FeishuInteraction(
        policy=policy_file,
        facade=AgentFacade(private_state),
        watchlist=OpportunityWatchlist(private_state / "watchlist.sqlite"),
        journal=ManualTradeJournal(private_state),
        memory=TradeMemory(private_state / "memory.sqlite"),
        market_context=lambda **_: {},
    )
    origin = FeishuOrigin(SENDER, HOME_CHAT, "om_cb_1", NOW)

    # First callback succeeds with explicit NOT_VERIFIED authority & TRADE=DISABLED
    first = interaction.handle_unified_callback(origin, actions["track"], signing_key=ACTION_KEY)
    assert first["action"] == "track"
    assert first["duplicate_callback"] is False
    assert first["callback_authority_status"] == "NOT_VERIFIED"
    assert first["trade_execution_enabled"] is False
    assert len(interaction.watchlist.history(card["episode_id"])) == 1

    # Duplicate callback: idempotent with zero duplicate state writes, or hard-rejected when strict
    dup = interaction.handle_unified_callback(origin, actions["track"], signing_key=ACTION_KEY)
    assert dup["duplicate_callback"] is True
    assert len(interaction.watchlist.history(card["episode_id"])) == 1
    with pytest.raises(BridgeError, match="^REVIEW_CALLBACK_DUPLICATE$"):
        interaction.handle_unified_callback(
            origin, actions["track"], signing_key=ACTION_KEY, reject_duplicate_delivery=True,
        )

    # Trade action strictly rejected
    with pytest.raises(BridgeError, match="^REVIEW_CALLBACK_INVALID$"):
        interaction.handle_unified_callback(
            origin, actions["track"] | {"action": "place_order"}, signing_key=ACTION_KEY,
        )

    # Wrong actor rejected
    with pytest.raises(BridgeError, match="^REVIEW_CALLBACK_AUDIENCE_INVALID$"):
        interaction.handle_unified_callback(
            FeishuOrigin(OTHER, HOME_CHAT, "om_cb_2", NOW), actions["track"], signing_key=ACTION_KEY,
        )

    # Gateway replay guard blocks duplicate nonce
    ingress = FeishuGatewayIngress(
        interaction,
        nonce_store=private_state / "gateway_nonces.sqlite",
        gateway_key=GATEWAY_KEY,
        action_key=ACTION_KEY,
        clock_ms=lambda: NOW + 1000,
    )
    body = json.dumps({
        "schema": "2.0",
        "header": {"event_type": "card.action.trigger", "create_time": str(NOW + 1000)},
        "event": {
            "operator": {"open_id": SENDER},
            "context": {"open_chat_id": HOME_CHAT, "open_message_id": "om_cb_gw"},
            "action": {"value": actions["skip"]},
        },
    }).encode("utf-8")
    ts, nonce = str(NOW + 1000), "client01_nonce_1234567890"
    sig = hmac.digest(
        GATEWAY_KEY, b"QUANT_FEISHU_GATEWAY_V1\n" + ts.encode() + b"\n" + nonce.encode() + b"\n" + body, "sha256",
    ).hex()
    assert ingress.handle(body, timestamp=ts, nonce=nonce, signature=sig)["action"] == "skip"
    with pytest.raises(BridgeError, match="^FEISHU_GATEWAY_REPLAY$"):
        ingress.handle(body, timestamp=ts, nonce=nonce, signature=sig)


def test_hermes_loopback_strong_tier_and_zero_tier_block(private_state, synth_credentials):
    from quant_core.opportunity_triage import OPPOSING_HORIZON_CONFLICT

    policy = _owner_policy()
    # 1. ZERO tier (INVALID status) never invokes Hermes Runs server
    inv_card = genuine_card(TICK, symbol="BTCUSDT", status="INVALID", scan=30)
    inv_ctx = radar_response(inv_card, TICK, regime="1D_UP|4H_UP")
    prev_card = genuine_card(TICK - 300_000, symbol="BTCUSDT", status="NO_SETUP", scan=29)
    prev_ctx = radar_response(prev_card, TICK - 300_000, regime="1D_DOWN|4H_RANGE")
    inv_event, = classify_candidate_events(inv_card, inv_ctx, tick_ms=TICK, previous=(prev_card, prev_ctx))
    tier_zero, reasons_zero = route_advisory_tier(inv_event, card=inv_card, now_ms=NOW)
    assert tier_zero == "ZERO" and "INELIGIBLE_INVALID_STATUS" in reasons_zero

    # 2. STRONG tier triggered by OPPOSING_HORIZON_CONFLICT routes to strong_model_requested
    card, context = _horizon_card_and_context(scan=31)
    conflict_id = digest(["other-opposing-opportunity"])
    meta = _bound_metadata(
        card, policy, conflict_tags=(OPPOSING_HORIZON_CONFLICT,), conflicting_ids=(conflict_id,),
    )
    event, = classify_candidate_events(card, context, tick_ms=TICK)
    bus = EventBus(private_state / "hermes_strong_bus.sqlite", EventBusPolicy(enabled=True, cooldown_seconds=0))
    bus.publish([event], now_ms=NOW)
    gate_policy = EventAdvisoryPolicy(
        enabled=True,
        advisory_version="v2",
        render_mode="UNIFIED_PREMIUM_V4",
        model_requested="gpt-5-fast",
        fast_model_requested="gpt-5-fast",
        strong_model_requested="gpt-5-strong",
        native_provider="fixture-provider",
        max_input_tokens=16_384,
        max_output_tokens=2048,
        timeout_ms=3000,
    )
    with _mock_hermes_runs_server(behavior="completed") as (port, _, seen):
        backend = hermes_loopback_advisory_backend(synth_credentials, "fixture-provider", port=port, poll_interval_s=0.01)
        gate = EventAdvisoryGate(bus, gate_policy, backend)
        outcome = gate.run_one_v2(
            clock_ms=lambda: NOW,
            load_card=lambda _: (card, context),
            load_context=lambda *_: _assessment(card, context) | {
                "advisory_metadata": meta,
                "authoritative_policy": policy,
            },
        )
    assert outcome["routing_tier"] == "STRONG"
    assert OPPOSING_HORIZON_CONFLICT in outcome["routing_reasons"]
    assert seen[0]["model"] == "gpt-5-strong"
    assert OPPOSING_HORIZON_CONFLICT in json.dumps(outcome["card_unified"], ensure_ascii=False)


def test_send_horizon_advisory_opt_in_unified_v4_vs_default_dual_card(private_state, feishu_test_certs, monkeypatch):
    import hashlib
    from test_feishu_delivery import mock_feishu
    from quant_agent_bridge import feishu_sender

    tls_context = feishu_sender.tls_context

    def trust_loopback():
        ctx = tls_context()
        ctx.load_verify_locations(cafile=feishu_test_certs[0])
        return ctx

    monkeypatch.setattr(feishu_sender, "tls_context", trust_loopback)

    policy = _owner_policy()
    acct = _fresh_account(equity="10000", available="10000", initial="0", gross="0", net="0", lev="0", count=0, now=NOW)
    inst = InstrumentConstraints(Decimal("0.001"), Decimal("0.1"), Decimal("0.001"), Decimal("10"))
    pilot = OwnerRiskPolicy.from_profile("CONSERVATIVE_PILOT")
    sized = size_position_fixed_r(
        account=acct, positions=(), symbol="BTCUSDT", direction="LONG",
        entry_price="119038.30", stop_price="117641.30", instrument=inst,
        policy=pilot, open_orders=_orders(now=NOW), now_ms=NOW,
        instrument_leverage="5", maintenance_margin_rate="0.005",
    )
    card, context = _horizon_card_and_context(scan=40)
    meta = _bound_metadata(card, policy, sizing=sized)
    event, advisory = _verified_advisory(card, context, meta=meta, now_ms=NOW)
    Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)

    with mock_feishu(feishu_test_certs) as (url, calls):
        cfg_bytes = json.dumps({
            "app_id": "cli_fixture", "app_secret": "fixture-secret-only",
            "receive_id": HOME_CHAT, "receive_id_type": "chat_id", "base_url": url,
        }).encode("utf-8")
        cfg_path = private_state / "feishu_unified.json"
        fd = os.open(cfg_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(cfg_bytes)
        cfg_sha = hashlib.sha256(cfg_bytes).hexdigest()

        sender = FeishuSender(AgentFacade(private_state), config_path=cfg_path)
        res = sender.send_horizon_advisory(
            event, card, context, advisory,
            metadata=meta, owner_policy=policy, sizing=sized,
            expected_receive_id=HOME_CHAT, expected_config_sha256=cfg_sha,
            authorized=lambda: True, clock_ms=lambda: NOW, deadline_ms=NOW + 60_000,
            render_mode="UNIFIED_PREMIUM_V4", risk_policy=pilot,
        )
        assert res["render_mode"] == "UNIFIED_PREMIUM_V4"
        assert res["status"] == "SENT" and res["card_unified"] == "SENT"
        assert res["message_id"] == "om_mock_123"
        # Repeat send is idempotent with zero additional HTTP calls
        dup = sender.send_horizon_advisory(
            event, card, context, advisory,
            metadata=meta, owner_policy=policy, sizing=sized,
            expected_receive_id=HOME_CHAT, expected_config_sha256=cfg_sha,
            authorized=lambda: True, clock_ms=lambda: NOW, deadline_ms=NOW + 60_000,
            render_mode="UNIFIED_PREMIUM_V4", risk_policy=pilot,
        )
        assert dup["status"] == "ALREADY_SENT"
    # Exactly 1 token call + 1 message POST (single unified card, not 2 dual cards!)
    assert len(calls) == 2
    sent_payload = json.loads(calls[1][2]["content"])
    assert sent_payload["schema"] == "2.0"
    assert sent_payload["config"]["update_multi"] is True
