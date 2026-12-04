"""Targeted offline verification for PKG-V14-CLIENT02-V4-RUNTIME-AND-VISUAL-POLISH-20261205.

Covers:
- F01/F02: UNIFIED_PREMIUM_V4 opportunity rendering decoupled from AI advisory availability
  (verified AI, disabled AI, unavailable/error AI, REJECTED_FALLBACK AI), zero fallback to
  legacy `_deliver_alerts`, deduplication/suppression/callback preservation, and DUAL_CARD rollback.
- F03/F04: Mobile-first 4H market summary card layout, display-only price formatting without
  rounding authoritative Decimal payloads, Chinese reason mapping in main view with raw codes
  preserved in collapsed audit details.
- F05: Causal completed 4H Bar `(close - open) / open` return wiring via CausalAdapter with
  zero extra network requests, rejecting incomplete/future/stale bars and rendering `-` with
  one shared note when genuinely unavailable.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from quant_agent_bridge import feishu_sender
from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_agent_bridge.event_advisory import (
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_VERIFIED,
    FixtureAdvisoryV2Backend,
    advisory_prompt_v2,
    build_authoritative_numbers,
    fallback_advisory_v2,
    verify_advisory_v2,
)
from quant_agent_bridge.facade import AgentFacade
from quant_agent_bridge.feishu_card import (
    render_market_summary_card,
    render_opportunity_candidate,
    with_unified_review_buttons,
)
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.market_summary_view import (
    SUMMARY_CADENCE_MS,
    build_market_summary_view,
    extract_causal_4h_change_from_bars,
    format_display_price,
    translate_summary_reason,
)
from quant_agent_bridge.unified_opportunity_view import (
    DELIVERY_LABEL_AI_DISABLED,
    DELIVERY_LABEL_AI_UNAVAILABLE,
    RENDER_MODE_DUAL_CARD,
    RENDER_MODE_UNIFIED_PREMIUM_V4,
)
from quant_core import cli as core_cli
from quant_core.admission import CausalAdapter
from quant_core.collector import GENUINE, ORIGIN_GENUINE, collect
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.journal import Journal
from quant_core.model import Bar, CARD, DEFAULT_POLICY, digest
from quant_core.monitoring_contracts import LockedAccountContextProvider
from quant_core.radar_runtime import assemble_contexts, radar_state_path
from quant_transport.budget import BudgetLedger
from quant_transport.routes import DAILY_USE_SYMBOLS
from quant_transport.scope import SYSTEM_CA, default_personal_config
from quant_transport.transport_v3 import PROFILE, Reply

from test_v13_market_summary import CFG_SHA, DAY_4H, PUB_SHA, _card as _summary_card
from test_v13_w1_engine_core import _TrendTransport
from test_w2_g2_native_runtime_5sym import load_infra

OWNER_OPEN_ID = "ou_client02_owner"
ACTION_KEY = b"synthetic-client02-action-key!!!"
TICK_4H = 1_735_689_600_000  # 2025-01-01T00:00:00Z (exact 4H boundary)
TICK_15M = TICK_4H + 900_000  # 2025-01-01T00:15:00Z (non-summary normal tick)


def _genuine_watch_card(
    symbol: str,
    *,
    tick_ms: int,
    scan_id: int,
    pub_sha: str,
    status: str = "WATCH",
    price: str = "51155.00000000",
    reasons: list[str] | None = None,
    episode_id: str | None = None,
) -> dict:
    cutoff = tick_ms + 10_000
    visible = tick_ms + 15_000
    ep = episode_id or digest(["client02-ep", symbol, tick_ms, status])
    cid = digest(["client02-card", symbol, tick_ms, scan_id, status, pub_sha, price])
    return {
        "schema": CARD,
        "card_id": cid,
        "symbol": symbol,
        "strategy": "B2_TREND_SETUP_V1",
        "policy": DEFAULT_POLICY.data(),
        "episode_id": ep if status in ("WATCH", "EXECUTABLE", "INVALID") else None,
        "evaluated_ms": visible,
        "market_status": status,
        "episode_state": status if status in ("WATCH", "EXECUTABLE", "INVALID") else None,
        "strategy_evaluated": True,
        "evidence": GENUINE,
        "reasons": reasons if reasons is not None else (
            ["INDEPENDENT_15M_PENDING"] if status == "WATCH" else ["NO_FAMILY_MATCH"]
        ),
        "current_regime_4h": {"state": "UP", "direction": 1},
        "episode": (
            {
                "episode_id": ep,
                "symbol": symbol,
                "group_id": ep,
                "direction": "LONG",
                "expires_at_ms": visible + 3_600_000,
                "state": status,
            }
            if status in ("WATCH", "EXECUTABLE", "INVALID")
            else None
        ),
        "plan": (
            {
                "direction": "LONG",
                "entry_low": "51100.00",
                "entry_high": "51200.00",
                "hard_stop": "50200.00",
                "targets": [
                    {"label": "TP1", "price": "52400.00", "net_r": "1.25"},
                    {"label": "TP2", "price": "53200.00", "net_r": "2.05"},
                ],
            }
            if status in ("WATCH", "EXECUTABLE")
            else None
        ),
        "card_context": {
            "quote": {"values": {"bidPrice": price, "askPrice": price}, "age_ms": 120},
            "mark": {"values": {"markPrice": price, "lastFundingRate": "0.000100"}, "age_ms": 150},
        },
        "evaluation_receipt": {
            "source_lane": GENUINE,
            "source_origin": ORIGIN_GENUINE,
            "source_published_venue_ms": visible,
            "bar_cutoff_venue_ms": cutoff,
            "source_scan_id": scan_id,
            "source_publication_sha256": pub_sha,
            "source_lineage": "b" * 64,
        },
    }


def _setup_recurrence_env(
    private_state: Path,
    tmp_path: Path,
    monkeypatch,
    *,
    tick_ms: int,
    event_bus_enabled: bool,
    event_advisory: dict,
    cards_status_by_symbol: dict[str, str],
):
    """Build a genuine offline publication + decision journal + radar approvals for _run_v2."""
    dispatch = load_infra(monkeypatch, "run_radar")
    clock = FixtureClock(tick_ms + 16_000)

    cfg = default_personal_config() | {
        "symbols": list(DAILY_USE_SYMBOLS),
        "transport_profile": {"mode": "DIRECT", "proxy_uri": None},
        "budget": {
            "max_requests": 63,
            "max_weight": 240,
            "rolling_60s": {"requests": 63, "weight": 600},
            "headroom_weight": 20,
        },
        "event_bus": {"enabled": event_bus_enabled},
        "event_advisory": event_advisory,
    }
    cfg_bytes = json.dumps(cfg).encode("utf-8")
    cfg_path = private_state / "config.json"
    cfg_path.write_bytes(cfg_bytes)
    cfg_path.chmod(0o600)
    cfg_sha = hashlib.sha256(cfg_bytes).hexdigest()

    feishu_bytes = json.dumps({
        "app_id": "cli_client02",
        "app_secret": "synthetic-client02-secret",
        "receive_id": HOME_CHAT,
        "receive_id_type": "chat_id",
    }).encode("utf-8")
    feishu_path = private_state / "feishu.json"
    feishu_path.write_bytes(feishu_bytes)
    feishu_path.chmod(0o600)
    feishu_sha = hashlib.sha256(feishu_bytes).hexdigest()

    manifest = tmp_path / "release_manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    manifest.chmod(0o600)
    manifest_sha = hashlib.sha256(manifest.read_bytes()).hexdigest()

    cadence = load_infra(monkeypatch, "cadence_policy")
    now_dt = datetime.fromtimestamp((tick_ms + 30_000) / 1000, tz=timezone.utc)
    timer_path = tmp_path / "quant-s6-radar.timer"
    timer_path.write_text(
        "[Unit]\nDescription=Client02 Timer\n\n[Timer]\n"
        f"OnCalendar={dispatch.CADENCE_ONCALENDAR['15m-5m']}\n"
        "Persistent=false\n"
        "AccuracySec=1s\n"
        "RandomizedDelaySec=0\n"
        "Unit=quant-s6-radar.service\n",
        encoding="utf-8",
    )
    timer_path.chmod(0o644)

    approval_dir = tmp_path / "approval"
    approval_dir.mkdir(mode=0o700)
    approval_path = approval_dir / "owner-recurrence-v2.json"
    approval_path.write_text(
        json.dumps({
            "schema": dispatch.RECURRING_SCHEMA,
            "policy": cadence.POLICY,
            "cadence": "15m-5m",
            "normal_minutes": 15,
            "active_minutes": 5,
            "summary_hours": 4,
            "approved_destination": HOME_CHAT,
            "config_sha256": cfg_sha,
            "feishu_config_sha256": feishu_sha,
            "release_manifest_sha256": manifest_sha,
            "valid_from_utc": (now_dt - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "valid_until_utc": (now_dt + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "revoked": False,
            "approved_by": "owner",
            "daily_limits": dict(zip(("cycles", "requests", "weight"), cadence.DAILY_MAX, strict=True)),
        }),
        encoding="utf-8",
    )
    approval_path.chmod(0o600)

    # Prepare scan executor that writes one real offline genuine-shaped publication + cards
    # into market_evidence.sqlite & decision.sqlite when _run_v2 invokes `quant scan`.
    scope = core_cli.offline_scope("S3_PLAN_A", clock, DAILY_USE_SYMBOLS)
    scope = replace(
        scope,
        ca_bundle_sha256=SYSTEM_CA,
        sha256=hashlib.sha256(cfg_bytes + b"\0" + scope.run_id.encode()).hexdigest(),
    )
    wire_gets = []
    scan_state: dict = {"cards": [], "pub": None, "pub_info": None}

    class SimulatedWire(_TrendTransport):
        def send(self, spend, deadline):
            wire_gets.append(spend.request.route)
            spend.ledger.begin_wire(spend, scope)
            response = super().send(spend, deadline)
            return Reply(response.status, response.headers, response.body, {
                "profile": PROFILE, "mode": "DIRECT", "verification": "CERT_REQUIRED_AND_HOSTNAME",
                "sni": "fapi.binance.com", "ca_bundle_sha256": SYSTEM_CA, "tls_version": "TLSv1.3",
                "certificate_sha256": "1" * 64, "peer": "13.226.1.1", "peer_port": 443, "connect_target": None,
            })

    prices = {
        "BTCUSDT": "51155.00000000",
        "ETHUSDT": "1556.99000000",
        "SOLUSDT": "64.28000000",
        "HYPEUSDT": "62.29800000",
        "LINKUSDT": "8.31210000",
    }

    def execute_scan():
        budget = BudgetLedger(private_state / "market_evidence.sqlite", clock=clock, boot="client02-boot")
        pub = collect(budget, scope, SimulatedWire(clock), origin=ORIGIN_GENUINE)
        pub_info = core_cli.s9_market_publication(private_state, pub["scan"])
        pub_sha = pub_info["publication_sha256"]
        bar_cutoff_ms = pub_info["bar_cutoff_ms"]
        as_of_ms = pub_info["as_of_ms"]

        journal = Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
        published_cards = []
        with journal.connect(write=True) as db:
            for sym in DAILY_USE_SYMBOLS:
                status = cards_status_by_symbol.get(sym, "NO_SETUP")
                card = _genuine_watch_card(
                    sym,
                    tick_ms=tick_ms,
                    scan_id=pub["scan"],
                    pub_sha=pub_sha,
                    status=status,
                    price=prices[sym],
                )
                card["evaluated_ms"] = as_of_ms
                card["evaluation_receipt"]["bar_cutoff_venue_ms"] = bar_cutoff_ms
                card["evaluation_receipt"]["source_published_venue_ms"] = as_of_ms
                if card["episode"] is not None:
                    card["episode"]["expires_at_ms"] = as_of_ms + 3_600_000
                    journal.add_episode(db, card["episode"])
                published = journal.publish(
                    db, card, [("PUBLICATION", {"evaluated_venue_ms": as_of_ms, "status": status})],
                )
                published_cards.append(published)

        assembled = assemble_contexts(private_state, pub, published_cards, origin=ORIGIN_GENUINE)
        scan_state["cards"] = published_cards
        scan_state["pub"] = pub
        scan_state["pub_info"] = pub_info
        return {
            "scan": pub["scan"],
            "stage": dispatch.STAGE,
            "lane": GENUINE,
            "retry": 0,
            "attempts": pub["attempts"],
            "total_weight": pub["total_weight"],
            "as_of_ms": as_of_ms,
            "card_ids": [c["card_id"] for c in published_cards],
            "radar_v2": {"scan": "PUBLISHED", "cards": assembled},
        }

    def systemd_runner(argv):
        assert argv[0:2] == ["systemctl", "show"]
        return CompletedProcess(
            argv,
            0,
            stdout=(
                f"FragmentPath={timer_path}\n"
                "DropInPaths=\n"
                "LoadState=loaded\n"
                "ActiveState=active\n"
                "UnitFileState=enabled\n"
                "NeedDaemonReload=no\n"
                "Unit=quant-s6-radar.service\n"
                f"TimersCalendar={{ OnCalendar={dispatch.CADENCE_ONCALENDAR['15m-5m']} ; next_elapse=n/a }}\n"
                "TimersMonotonic=\n"
                "Persistent=no\n"
                "AccuracyUSec=1s\n"
                "RandomizedDelayUSec=0\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(feishu_sender.time, "time_ns", lambda: (tick_ms + 30_000) * 1_000_000)
    monkeypatch.setattr(feishu_sender, "tls_context", lambda: None)

    return {
        "dispatch": dispatch,
        "timer_path": timer_path,
        "approval_path": approval_path,
        "manifest": manifest,
        "now_dt": now_dt,
        "systemd_runner": systemd_runner,
        "execute_scan": execute_scan,
        "scan_state": scan_state,
        "wire_gets": wire_gets,
        "feishu_sha": feishu_sha,
        "cfg_sha": cfg_sha,
    }


# ---------------------------------------------------------------------------
# F01 / F02: V4 Opportunity Rendering Decoupled from AI Advisory Availability
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", ["ai_verified", "ai_disabled", "ai_unavailable_no_provider", "ai_rejected_fallback", "ai_error"])
def test_f01_f02_v4_opportunity_always_routes_to_unified_card_never_legacy(private_state, tmp_path, monkeypatch, scenario):
    """When render_mode==UNIFIED_PREMIUM_V4, EVERY eligible genuine opportunity routes via send_unified_opportunity."""
    if scenario == "ai_disabled":
        advisory_cfg = {"enabled": False, "advisory_version": "v2", "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4}
        bus_enabled = False
    elif scenario == "ai_unavailable_no_provider":
        advisory_cfg = {"enabled": True, "advisory_version": "v2", "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4}
        bus_enabled = True
    else:
        advisory_cfg = {
            "enabled": True,
            "advisory_version": "v2",
            "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
            "native_provider": "local-hermes",
            "model_requested": "gpt-5-fast",
        }
        bus_enabled = True

    env = _setup_recurrence_env(
        private_state,
        tmp_path,
        monkeypatch,
        tick_ms=TICK_15M,
        event_bus_enabled=bus_enabled,
        event_advisory=advisory_cfg,
        cards_status_by_symbol={"BTCUSDT": "WATCH"},
    )
    dispatch = env["dispatch"]

    # Configure mock _run_event_advisory for verified / rejected_fallback / error scenarios
    if scenario in ("ai_verified", "ai_rejected_fallback", "ai_error"):
        def fake_run_advisory(bus, policy, root, reader, allowed_cards, universe, *,
                              authorized, clock_ms, account_provider=None, events=(), tick=None,
                              horizon_cards=None, horizon_contexts=None):
            if scenario == "ai_error":
                raise RuntimeError("HERMES_LOOPBACK_DOWN")
            btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
            ev = next(e for e in events if e.source_card_id == btc_card["card_id"])
            from quant_agent_bridge.context_reader import read_card_context
            ctx = read_card_context(root, btc_card, card_lane="GENUINE", symbols=universe)
            acct = LockedAccountContextProvider().read()
            if scenario == "ai_verified":
                prompt = advisory_prompt_v2(ev, acct, tier="FAST", card=btc_card, market_context=ctx, now_ms=clock_ms())
                reply = FixtureAdvisoryV2Backend(model_executed="gpt-5-fast").generate(
                    prompt, model_requested="gpt-5-fast", max_input_tokens=16_384, max_output_tokens=2048, timeout_ms=5000,
                )
                adv = verify_advisory_v2(
                    reply, ev, acct, tier="FAST",
                    authoritative_numbers=build_authoritative_numbers(ev, card=btc_card, market_context=ctx),
                    model_requested="gpt-5-fast", now_ms=clock_ms(), max_output_tokens=2048,
                )
                return [{
                    "event_id": ev.event_id,
                    "status": "READY_FOR_DELIVERY",
                    "reason": "DRY_RUN_VERIFIED",
                    "card_a_delivery_ready": True,
                    "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
                    "delivery_label": DELIVERY_LABEL_VERIFIED,
                    "advisory": adv.to_json_object(),
                }]
            fb = fallback_advisory_v2(ev, acct, tier="FAST", model_requested="gpt-5-fast", now_ms=clock_ms())
            return [{
                "event_id": ev.event_id,
                "status": "READY_FOR_DELIVERY",
                "reason": "VERIFIER_REJECTED",
                "card_a_delivery_ready": True,
                "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
                "delivery_label": DELIVERY_LABEL_FALLBACK,
                "advisory": fb.to_json_object(),
            }]

        monkeypatch.setattr(dispatch, "_run_event_advisory", fake_run_advisory)

    legacy_send_calls = []
    feishu_posts = []

    def fake_call(command, *args):
        if command == "quant":
            return env["execute_scan"]()
        legacy_send_calls.append((command, args))
        raise AssertionError(f"Legacy _deliver_alerts must NEVER run in UNIFIED_PREMIUM_V4 mode: {command} {args}")

    def fake_post(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_client02_v4"}
        feishu_posts.append(json.loads(body["content"]))
        return 200, {"code": 0, "data": {"message_id": f"om_v4_{scenario}"}}

    monkeypatch.setattr(feishu_sender, "post_json", fake_post)

    result = dispatch._run_v2(
        timer_unit_path=env["timer_path"],
        systemd_runner=env["systemd_runner"],
        now=env["now_dt"],
        approval_path=env["approval_path"],
        state_dir=private_state,
        release_manifest_path=env["manifest"],
        expected_uid=os.geteuid(),
        call=fake_call,
        release_verifier=lambda *_: None,
    )

    btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")

    assert result["scan"] == "PUBLISHED"
    assert legacy_send_calls == []
    assert result["delivery"] == []
    assert len(result["unified_opportunity_delivery"]) == 1
    u_entry = result["unified_opportunity_delivery"][0]
    assert u_entry["card_id"] == btc_card["card_id"]
    assert u_entry["render_mode"] == RENDER_MODE_UNIFIED_PREMIUM_V4
    assert u_entry["status"] == "SENT"

    assert len(feishu_posts) == 1
    card_json = feishu_posts[0]
    assert card_json["schema"] == "2.0"
    assert card_json["config"]["update_multi"] is True
    blob = json.dumps(card_json, ensure_ascii=False)
    # Authoritative Core geometry preserved verbatim across every AI availability mode
    assert "51,100.00" in blob and "51,200.00" in blob and "50,200.00" in blob
    if scenario == "ai_verified":
        assert DELIVERY_LABEL_VERIFIED in blob
    elif scenario == "ai_disabled":
        assert DELIVERY_LABEL_AI_DISABLED in blob
    elif scenario == "ai_rejected_fallback":
        assert DELIVERY_LABEL_FALLBACK in blob
        assert "VERIFIER_REJECTED" in blob
    else:
        assert DELIVERY_LABEL_AI_UNAVAILABLE in blob
        if scenario == "ai_error":
            assert "RuntimeError" in blob


def test_f01_f02_v4_deduplication_and_dual_card_rollback_preserved(private_state, tmp_path, monkeypatch):
    """V4 suppresses duplicate transition alerts via TickLedger; DUAL_CARD preserves legacy _deliver_alerts rollback."""
    # 1. V4 deduplication across a second cycle with the same episode/card
    env_v4 = _setup_recurrence_env(
        private_state,
        tmp_path,
        monkeypatch,
        tick_ms=TICK_15M,
        event_bus_enabled=False,
        event_advisory={"enabled": False, "advisory_version": "v2", "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4},
        cards_status_by_symbol={"BTCUSDT": "WATCH"},
    )
    dispatch = env_v4["dispatch"]
    posts = []

    def ok_post(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_client02_dedup"}
        posts.append(json.loads(body["content"]))
        return 200, {"code": 0, "data": {"message_id": "om_v4_dedup_1"}}

    monkeypatch.setattr(feishu_sender, "post_json", ok_post)
    first = dispatch._run_v2(
        timer_unit_path=env_v4["timer_path"],
        systemd_runner=env_v4["systemd_runner"],
        now=env_v4["now_dt"],
        approval_path=env_v4["approval_path"],
        state_dir=private_state,
        release_manifest_path=env_v4["manifest"],
        expected_uid=os.geteuid(),
        call=lambda cmd, *args: env_v4["execute_scan"]() if cmd == "quant" else pytest.fail("legacy send"),
        release_verifier=lambda *_: None,
    )
    assert first["unified_opportunity_delivery"][0]["status"] == "SENT"
    assert len(posts) == 1

    # Verify authenticated review callback buttons still attach cleanly to AI_DISABLED / AI_UNAVAILABLE V4 cards
    btc_card = next(c for c in env_v4["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
    for label in (DELIVERY_LABEL_AI_DISABLED, DELIVERY_LABEL_AI_UNAVAILABLE):
        composed = render_opportunity_candidate(btc_card, delivery_label=label, now_ms=env_v4["scan_state"]["pub_info"]["as_of_ms"])
        with_btns = with_unified_review_buttons(
            composed["card_unified"], btc_card, chat_id=HOME_CHAT,
            sender_open_id=OWNER_OPEN_ID, signing_key=ACTION_KEY, view=composed["view"],
            now_ms=env_v4["scan_state"]["pub_info"]["as_of_ms"],
        )
        btn_row = with_btns["body"]["elements"][-2]
        assert {c["elements"][0]["value"]["action"] for c in btn_row["columns"]} == {"track", "skip", "details"}

    # Verify Outbox idempotency (second send_unified_opportunity on same card+context -> ALREADY_SENT, 0 new POSTs)
    from quant_agent_bridge.context_reader import read_card_context

    btc_ctx = read_card_context(radar_state_path(private_state), btc_card, card_lane="GENUINE", symbols=DAILY_USE_SYMBOLS)
    sender = FeishuSender(AgentFacade(private_state))
    replay = sender.send_unified_opportunity(
        card=btc_card,
        market_context=btc_ctx,
        delivery_label=DELIVERY_LABEL_AI_DISABLED,
        expected_receive_id=HOME_CHAT,
        expected_config_sha256=env_v4["feishu_sha"],
        authorized=lambda: True,
        clock_ms=lambda: TICK_15M + 30_000,
        deadline_ms=TICK_15M + 240_000,
    )
    assert replay["status"] == "ALREADY_SENT"
    assert len(posts) == 1

    # 2. Legacy DUAL_CARD mode routes through _deliver_alerts (rollback intact)
    state_dual = tmp_path / "state_dual"
    state_dual.mkdir(mode=0o700)
    dual_tmp = tmp_path / "dual_tmp"
    dual_tmp.mkdir(mode=0o700)
    env_dual = _setup_recurrence_env(
        state_dual,
        dual_tmp,
        monkeypatch,
        tick_ms=TICK_15M,
        event_bus_enabled=False,
        event_advisory={"enabled": False, "advisory_version": "v2", "render_mode": RENDER_MODE_DUAL_CARD},
        cards_status_by_symbol={"BTCUSDT": "WATCH"},
    )
    legacy_bridge_calls = []

    def dual_call(command, *args):
        if command == "quant":
            return env_dual["execute_scan"]()
        legacy_bridge_calls.append((command, args))
        cid = args[args.index("--card-id") + 1]
        return {"card_id": cid, "status": "SENT", "radar_v2": {"render": "V2"}}

    res_dual = env_dual["dispatch"]._run_v2(
        timer_unit_path=env_dual["timer_path"],
        systemd_runner=env_dual["systemd_runner"],
        now=env_dual["now_dt"],
        approval_path=env_dual["approval_path"],
        state_dir=state_dual,
        release_manifest_path=env_dual["manifest"],
        expected_uid=os.geteuid(),
        call=dual_call,
        release_verifier=lambda *_: None,
    )
    assert res_dual["scan"] == "PUBLISHED"
    assert len(legacy_bridge_calls) == 1
    assert len(res_dual["delivery"]) == 1 and res_dual["delivery"][0]["state"] == "SENT"
    assert "unified_opportunity_delivery" not in res_dual


# ---------------------------------------------------------------------------
# F03 / F04: Mobile-First 4H Market Summary + Price Formatting + Reason Map
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [
    ("51155.00000000", "51,155.00"),
    ("1556.99000000", "1,556.99"),
    ("64.28000000", "64.28"),
    ("62.29800000", "62.298"),
    ("8.31210000", "8.3121"),
    ("8.30000000", "8.30"),
    (Decimal("123456.789"), "123,456.79"),
    (None, "-"),
])
def test_f03_f04_display_only_price_formatting_and_reason_mapping(raw, expected):
    assert format_display_price(raw) == expected
    assert translate_summary_reason("NO_FAMILY_MATCH") == "暂无有效形态"
    assert translate_summary_reason("INDEPENDENT_15M_PENDING") == "等待15分钟触发确认"
    assert translate_summary_reason("REGIME_NOT_DIRECTIONAL") == "4H 方向不明"


def test_f03_f04_mobile_first_summary_layout_priority_watch_and_collapsed_audit():
    cards = [
        _summary_card("BTCUSDT", DAY_4H, status="WATCH", price="51155.00000000", reasons=["INDEPENDENT_15M_PENDING"], regime_state="UP"),
        _summary_card("ETHUSDT", DAY_4H, status="NO_SETUP", price="1556.99000000", reasons=["NO_FAMILY_MATCH"], regime_state="DOWN"),
        _summary_card("SOLUSDT", DAY_4H, status="NO_SETUP", price="64.28000000", reasons=["NO_FAMILY_MATCH"], regime_state="RANGE"),
        _summary_card("HYPEUSDT", DAY_4H, status="NO_SETUP", price="62.29800000", reasons=["REGIME_NOT_DIRECTIONAL"], regime_state="TRANSITION"),
        _summary_card("LINKUSDT", DAY_4H, status="NO_SETUP", price="8.31210000", reasons=["NO_FAMILY_MATCH"], regime_state="DOWN"),
    ]
    # Supply causal 4H change for BTC only; others genuinely unavailable -> `-` + ONE shared note
    btc_bar = Bar(
        open_ms=DAY_4H - SUMMARY_CADENCE_MS,
        end_ms=DAY_4H,
        open=Decimal("50000.00"),
        high=Decimal("51500.00"),
        low=Decimal("49800.00"),
        close=Decimal("51155.00"),
        volume=Decimal("100"),
        source={"finality": "COMPLETE", "source_available_venue_ms": DAY_4H + 15_000},
    )
    btc_ch = extract_causal_4h_change_from_bars(
        (btc_bar,),
        bar_cutoff_ms=DAY_4H + 10_000,
        as_of_ms=DAY_4H + 15_000,
        source_publication_sha256=PUB_SHA,
    )
    assert btc_ch is not None

    view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS,
        tick_ms=DAY_4H,
        now_ms=DAY_4H + 20_000,
        cards=cards,
        causal_4h_change_by_symbol={"BTCUSDT": btc_ch},
        config_sha256=CFG_SHA,
    )
    # Authoritative Decimal payload in view.rows is NEVER rounded
    by_sym = {r.symbol: r for r in view.rows}
    assert by_sym["BTCUSDT"].latest_price == "51155.00000000"
    assert by_sym["BTCUSDT"].dominant_blocker == "INDEPENDENT_15M_PENDING"
    assert by_sym["BTCUSDT"].dominant_blocker_zh == "等待15分钟触发确认"
    assert by_sym["BTCUSDT"].change_4h_pct == "+2.31%"
    assert by_sym["ETHUSDT"].latest_price == "1556.99000000"
    assert by_sym["ETHUSDT"].dominant_blocker == "NO_FAMILY_MATCH"
    assert by_sym["ETHUSDT"].dominant_blocker_zh == "暂无有效形态"
    assert by_sym["ETHUSDT"].change_4h_available is False

    rendered = render_market_summary_card(view)
    assert rendered["schema"] == "2.0"
    assert rendered["header"]["title"]["content"] == "QUANT · 市场全景"
    assert "5/5" in rendered["header"]["subtitle"]["content"]

    elements = rendered["body"]["elements"]
    panels = [el for el in elements if el.get("tag") == "collapsible_panel"]
    main_elements = [el for el in elements if el.get("tag") != "collapsible_panel"]
    assert len(panels) == 2 and all(p["expanded"] is False for p in panels)

    # 3-column KPI strip; abnormal banner omitted when abnormal == 0
    kpi_strip = main_elements[1]
    assert kpi_strip["tag"] == "column_set" and len(kpi_strip["columns"]) == 3
    main_blob = json.dumps(main_elements, ensure_ascii=False)
    panels_blob = json.dumps(panels, ensure_ascii=False)

    # Priority Watch section appears BEFORE the full symbol table
    priority_idx = next(i for i, el in enumerate(main_elements) if "重点关注" in json.dumps(el, ensure_ascii=False))
    table_hdr_idx = next(i for i, el in enumerate(main_elements) if "价格(USDT)" in json.dumps(el, ensure_ascii=False))
    assert priority_idx < table_hdr_idx

    # Display-only prices formatted cleanly in main view
    for formatted in ("51,155.00", "1,556.99", "64.28", "62.298", "8.3121"):
        assert formatted in main_blob
    # Chinese mapped reason in main view; raw reason codes & technical flags moved to collapsed details
    assert "等待15分钟触发确认" in main_blob
    assert "INDEPENDENT_15M_PENDING" not in main_blob
    assert "NO_FAMILY_MATCH" not in main_blob
    assert "TRADE=DISABLED" not in main_blob
    assert "INDEPENDENT_15M_PENDING" in panels_blob
    assert "NO_FAMILY_MATCH" in panels_blob
    assert "TRADE=DISABLED" in panels_blob
    # Shared unavailable 4H change note appears exactly once when some symbols lack 4H change
    assert main_blob.count("暂无可验证的已收盘4H涨跌幅") == 1
    assert "+2.31%" in main_blob
    assert "异常/缺失" not in main_blob  # Hidden when abnormal == 0


# ---------------------------------------------------------------------------
# F05: Causal 4H Price Change Wiring via CausalAdapter (Zero Extra Requests)
# ---------------------------------------------------------------------------


def test_f05_extract_causal_4h_change_supports_core_bar_and_rejects_invalid():
    """extract_causal_4h_change_from_bars accepts valid Core Bar.end_ms and rejects incomplete/future/stale bars."""
    valid_bar = Bar(
        open_ms=DAY_4H - SUMMARY_CADENCE_MS,
        end_ms=DAY_4H,
        open=Decimal("200"),
        high=Decimal("210"),
        low=Decimal("195"),
        close=Decimal("205"),
        volume=Decimal("50"),
        source={"finality": "COMPLETE", "source_available_venue_ms": DAY_4H + 10_000},
    )
    res = extract_causal_4h_change_from_bars(
        (valid_bar,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    )
    assert res is not None
    assert Decimal(res["ratio"]) == Decimal("0.025")
    assert res["bar_close_ms"] == DAY_4H

    # Incomplete bar rejected
    incomplete = replace(valid_bar, source={"finality": "OPEN", "source_available_venue_ms": DAY_4H + 10_000})
    assert extract_causal_4h_change_from_bars(
        (incomplete,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    ) is None

    # Future/not-yet-visible bar rejected
    late = replace(valid_bar, source={"finality": "COMPLETE", "source_available_venue_ms": DAY_4H + 20_000})
    assert extract_causal_4h_change_from_bars(
        (late,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    ) is None

    # Wrong bar width (1H bar ending at 4H boundary) rejected
    one_hour = replace(valid_bar, open_ms=DAY_4H - 3_600_000)
    assert extract_causal_4h_change_from_bars(
        (one_hour,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    ) is None

    # C02-BLOCK-02 counterexample 1: Bar with empty/missing provenance source={} MUST return None (never 0.05)
    bar_empty_source = Bar(
        open_ms=DAY_4H - SUMMARY_CADENCE_MS,
        end_ms=DAY_4H,
        open=Decimal("100"),
        high=Decimal("106"),
        low=Decimal("99"),
        close=Decimal("105"),
        volume=Decimal("10"),
        source={},
    )
    assert extract_causal_4h_change_from_bars(
        (bar_empty_source,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    ) is None

    # Bar missing source_available_venue_ms or missing finality or availability < end_ms rejected
    bar_no_avail = replace(bar_empty_source, source={"finality": "COMPLETE"})
    bar_no_finality = replace(bar_empty_source, source={"source_available_venue_ms": DAY_4H + 10_000})
    bar_early_avail = replace(bar_empty_source, source={"finality": "COMPLETE", "source_available_venue_ms": DAY_4H - 1})
    for bad_bar in (bar_no_avail, bar_no_finality, bar_early_avail):
        assert extract_causal_4h_change_from_bars(
            (bad_bar,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
        ) is None

    # C02-BLOCK-02 counterexample 2: Mapping explicitly unfinalized (finalized=False / finality="OPEN") -> None
    unfinalized_mapping = {
        "open_ms": DAY_4H - SUMMARY_CADENCE_MS,
        "close_ms": DAY_4H,
        "available_ms": DAY_4H,
        "open": "100",
        "close": "105",
        "finalized": False,
        "finality": "OPEN",
    }
    assert extract_causal_4h_change_from_bars(
        (unfinalized_mapping,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    ) is None

    # C02-BLOCK-02 counterexample 3: Mapping missing width, availability, and finality -> None
    bare_mapping = {"close_ms": DAY_4H, "open": "100", "close": "105"}
    assert extract_causal_4h_change_from_bars(
        (bare_mapping,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    ) is None

    # Ambiguous duplicate valid bars at expected_close_ms -> None
    assert extract_causal_4h_change_from_bars(
        (valid_bar, valid_bar), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    ) is None

    # Invalid WriteBar (wrong frame / premature availability / invalid digest) -> None
    from quant_core.rolling_cache import WriteBar

    valid_wb = WriteBar(
        symbol="BTCUSDT",
        frame="4h",
        open_ms=DAY_4H - SUMMARY_CADENCE_MS,
        close_ms=DAY_4H,
        available_ms=DAY_4H + 1_000,
        open=Decimal("100"),
        high=Decimal("106"),
        low=Decimal("99"),
        close=Decimal("105"),
        volume=Decimal("10"),
        quote_volume=Decimal("1000"),
        trade_count=10,
        taker_buy_volume=Decimal("5"),
        taker_buy_quote_volume=Decimal("500"),
        basis="DURABLE_PUBLICATION",
        receipt_ms=DAY_4H,
        source_sha="1" * 64,
        row_sha="2" * 64,
    )
    assert Decimal(extract_causal_4h_change_from_bars(
        (valid_wb,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    )["ratio"]) == Decimal("0.05")
    for bad_wb in (
        replace(valid_wb, frame="1h"),
        replace(valid_wb, available_ms=DAY_4H - 1),
        replace(valid_wb, available_ms=DAY_4H + 20_000),
        replace(valid_wb, source_sha="not-a-sha"),
    ):
        assert extract_causal_4h_change_from_bars(
            (bad_wb,), bar_cutoff_ms=DAY_4H + 5_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
        ) is None


def test_f05_run_radar_4h_summary_wires_causal_4h_change_from_existing_publication(private_state, tmp_path, monkeypatch):
    """End-to-end _run_v2 on a 4H tick populates all 5 symbols' 4H returns from CausalAdapter with 0 extra network calls."""
    env = _setup_recurrence_env(
        private_state,
        tmp_path,
        monkeypatch,
        tick_ms=TICK_4H,
        event_bus_enabled=False,
        event_advisory={"enabled": False, "advisory_version": "v2", "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4},
        cards_status_by_symbol={},
    )
    gets_before = len(env["wire_gets"])
    posted_summaries = []

    def ok_post(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_client02_4h"}
        posted_summaries.append(json.loads(body["content"]))
        return 200, {"code": 0, "data": {"message_id": "om_4h_summary_001"}}

    monkeypatch.setattr(feishu_sender, "post_json", ok_post)

    result = env["dispatch"]._run_v2(
        timer_unit_path=env["timer_path"],
        systemd_runner=env["systemd_runner"],
        now=env["now_dt"],
        approval_path=env["approval_path"],
        state_dir=private_state,
        release_manifest_path=env["manifest"],
        expected_uid=os.geteuid(),
        call=lambda cmd, *args: env["execute_scan"]() if cmd == "quant" else pytest.fail("unexpected cli"),
        release_verifier=lambda *_: None,
    )
    assert result["scan"] == "PUBLISHED"
    assert result["market_summary_delivery"]["status"] == "SENT"
    # Exactly one 5-symbol scan collection (63 GETs); zero extra network requests for 4H summary calculation
    assert len(env["wire_gets"]) == 63
    assert len(posted_summaries) == 1

    # Verify every symbol's causal 4H change was populated (so shared missing note is NOT rendered)
    summary_card = posted_summaries[0]
    blob = json.dumps(summary_card, ensure_ascii=False)
    assert summary_card["header"]["title"]["content"] == "QUANT · 市场全景"
    assert "暂无可验证的已收盘4H涨跌幅" not in blob
    # Confirm against CausalAdapter directly that every configured symbol has a valid 4H Bar
    adapter = CausalAdapter(private_state / "market_evidence.sqlite")
    for sym in DAILY_USE_SYMBOLS:
        market = adapter.read(sym, scan=env["scan_state"]["pub"]["scan"])
        ch = extract_causal_4h_change_from_bars(
            market.bars["4h"],
            bar_cutoff_ms=env["scan_state"]["pub_info"]["bar_cutoff_ms"],
            as_of_ms=env["scan_state"]["pub_info"]["as_of_ms"],
            source_publication_sha256=env["scan_state"]["pub_info"]["publication_sha256"],
        )
        assert ch is not None


# ---------------------------------------------------------------------------
# R2 Remediation Tests: C02-BLOCK-01 Crash/Restart Reconciliation, Prep Errors,
# and Repeated Receipt / AI Availability Change Deduplication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider_outcome", "expected_reconciled_state"),
    [
        ("PROVIDER_ACK", "SENT"),
        ("FAILED", "FAILED"),
        ("UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"),
    ],
)
def test_c02_block01_v4_crash_restart_reconciliation_ack_failed_unknown(
    private_state, tmp_path, monkeypatch, provider_outcome, expected_reconciled_state,
):
    """Exact rendered DeliveryKey digest in TickLedger reconciles ACK/FAILED/UNKNOWN after crash without blind retry."""
    import sqlite3

    env = _setup_recurrence_env(
        private_state,
        tmp_path,
        monkeypatch,
        tick_ms=TICK_15M,
        event_bus_enabled=False,
        event_advisory={"enabled": False, "advisory_version": "v2", "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4},
        cards_status_by_symbol={"BTCUSDT": "WATCH"},
    )
    dispatch = env["dispatch"]
    cadence = load_infra(monkeypatch, "cadence_policy")
    posted_cards = []

    def mock_post(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_r2_crash"}
        posted_cards.append(json.loads(body["content"]))
        if provider_outcome == "PROVIDER_ACK":
            return 200, {"code": 0, "data": {"message_id": "om_r2_crash_ack_1"}}
        if provider_outcome == "FAILED":
            return 400, {"code": 99991}
        return None, {}

    monkeypatch.setattr(feishu_sender, "post_json", mock_post)

    # Simulate a process crash right AFTER Outbox committed the provider outcome and BEFORE finish_alert ran.
    orig_finish_alert = cadence.TickLedger.finish_alert

    class SimulatedCrashBeforeFinish(BaseException):
        pass

    def crash_on_finish(self, *args, **kwargs):
        raise SimulatedCrashBeforeFinish("simulated crash before finish_alert")

    monkeypatch.setattr(cadence.TickLedger, "finish_alert", crash_on_finish)
    monkeypatch.setattr(dispatch, "load_sibling", lambda name: cadence if name == "cadence_policy" else load_infra(monkeypatch, name))

    with pytest.raises(SimulatedCrashBeforeFinish):
        dispatch._run_v2(
            timer_unit_path=env["timer_path"],
            systemd_runner=env["systemd_runner"],
            now=env["now_dt"],
            approval_path=env["approval_path"],
            state_dir=private_state,
            release_manifest_path=env["manifest"],
            expected_uid=os.geteuid(),
            call=lambda cmd, *args: env["execute_scan"]() if cmd == "quant" else pytest.fail("legacy send"),
            release_verifier=lambda *_: None,
        )

    assert len(posted_cards) == 1
    rendered_digest = digest(posted_cards[0])
    btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
    assert rendered_digest != digest(btc_card)

    # Verify TickLedger holds exact rendered digest in RESERVED state (matching bridge_outbox.sqlite 1-for-1)
    root = radar_state_path(private_state)
    with sqlite3.connect(root / "recurrence.sqlite") as db:
        row = db.execute("SELECT card_id, card_digest, state FROM alert_attempts").fetchone()
    assert row == (btc_card["card_id"], rendered_digest, "RESERVED")

    # Verify exact reconciliation does NOT use a loose card_id-only lookup
    assert dispatch._outbox_status(private_state, HOME_CHAT, btc_card["card_id"], digest(btc_card)) is None
    assert dispatch._outbox_status(private_state, HOME_CHAT, btc_card["card_id"], rendered_digest) == expected_reconciled_state

    # Restore finish_alert and run restart reconciliation
    monkeypatch.setattr(cadence.TickLedger, "finish_alert", orig_finish_alert)
    ledger = cadence.TickLedger(root / "recurrence.sqlite")
    reconciled = dispatch._reconcile_alerts(ledger, private_state, HOME_CHAT)
    assert reconciled == [{"card_id": btc_card["card_id"], "state": expected_reconciled_state}]

    with sqlite3.connect(root / "recurrence.sqlite") as db:
        after_row = db.execute("SELECT card_id, card_digest, state FROM alert_attempts").fetchone()
    assert after_row == (btc_card["card_id"], rendered_digest, expected_reconciled_state)

    # Attempting to re-reserve the same semantic event is suppressed with zero blind retry
    with sqlite3.connect(root / "recurrence.sqlite") as db:
        ev_id = db.execute("SELECT event_id FROM alert_events WHERE destination=?", (HOME_CHAT,)).fetchone()[0]
    retry_attempt, retry_fresh = ledger.reserve_alert(
        HOME_CHAT, btc_card["card_id"], rendered_digest, [{"id": ev_id, "code": "NEW_WATCH"}],
    )
    assert retry_attempt is None and retry_fresh == []
    assert len(posted_cards) == 1


@pytest.mark.parametrize("failure_mode", ["malformed_advisory", "malformed_context"])
def test_c02_block01_v4_preparation_failures_leave_zero_stuck_reservations(
    private_state, tmp_path, monkeypatch, failure_mode,
):
    """Preparation errors (malformed advisory or context) fail closed before TickLedger reservation and provider I/O."""
    import sqlite3

    is_adv_mode = failure_mode == "malformed_advisory"
    env = _setup_recurrence_env(
        private_state,
        tmp_path,
        monkeypatch,
        tick_ms=TICK_15M,
        event_bus_enabled=is_adv_mode,
        event_advisory=(
            {
                "enabled": True,
                "advisory_version": "v2",
                "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
                "native_provider": "local-hermes",
                "model_requested": "gpt-5-fast",
            }
            if is_adv_mode
            else {"enabled": False, "advisory_version": "v2", "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4}
        ),
        cards_status_by_symbol={"BTCUSDT": "WATCH"},
    )
    dispatch = env["dispatch"]

    if failure_mode == "malformed_advisory":
        def bad_advisory(*args, **kwargs):
            btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
            return [{
                "event_id": "e" * 64,
                "status": "READY_FOR_DELIVERY",
                "reason": "DRY_RUN_VERIFIED",
                "card_a_delivery_ready": True,
                "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
                "delivery_label": DELIVERY_LABEL_VERIFIED,
                # Malformed EventAdvisoryV2 payload -> validate_event_advisory_v2 raises ValueError
                "advisory": {"source_card_id": btc_card["card_id"], "event_id": "e" * 64, "broken": True},
            }]

        monkeypatch.setattr(dispatch, "_run_event_advisory", bad_advisory)
    else:
        import quant_agent_bridge.context_reader as ctx_reader

        monkeypatch.setattr(
            ctx_reader,
            "read_card_context",
            lambda *args, **kwargs: {"schema": "CORRUPT_CONTEXT", "context": {"bad": True}},
        )

    posts = []

    def fail_if_called(*args, **kwargs):
        posts.append(args)
        raise AssertionError("Provider HTTP I/O must not execute on preparation failure")

    monkeypatch.setattr(feishu_sender, "post_json", fail_if_called)

    result = dispatch._run_v2(
        timer_unit_path=env["timer_path"],
        systemd_runner=env["systemd_runner"],
        now=env["now_dt"],
        approval_path=env["approval_path"],
        state_dir=private_state,
        release_manifest_path=env["manifest"],
        expected_uid=os.geteuid(),
        call=lambda cmd, *args: env["execute_scan"]() if cmd == "quant" else pytest.fail("legacy send"),
        release_verifier=lambda *_: None,
    )

    assert result["scan"] == "PUBLISHED"
    assert posts == []
    assert len(result["unified_opportunity_delivery"]) == 1
    assert result["unified_opportunity_delivery"][0]["status"] == "NOT_SENT"
    assert dispatch._delivery_failed(result) is True

    # Zero stuck RESERVED rows or consumed events in TickLedger!
    root = radar_state_path(private_state)
    with sqlite3.connect(root / "recurrence.sqlite") as db:
        attempts = db.execute("SELECT * FROM alert_attempts").fetchall()
        alert_events = db.execute("SELECT * FROM alert_events").fetchall()
    assert attempts == []
    assert alert_events == []


def test_c02_block01_v4_repeated_receipt_and_ai_availability_change_dedup(private_state, tmp_path, monkeypatch):
    """AI availability flip on a repeated semantic event/receipt suppresses duplicate send without blocking other symbols."""
    import sqlite3

    env = _setup_recurrence_env(
        private_state,
        tmp_path,
        monkeypatch,
        tick_ms=TICK_15M,
        event_bus_enabled=True,
        event_advisory={
            "enabled": True,
            "advisory_version": "v2",
            "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
            "native_provider": "local-hermes",
            "model_requested": "gpt-5-fast",
        },
        cards_status_by_symbol={"BTCUSDT": "WATCH", "ETHUSDT": "WATCH"},
    )
    dispatch = env["dispatch"]
    cadence = load_infra(monkeypatch, "cadence_policy")
    posted = []

    def ok_post(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_r2_repeat"}
        posted.append(json.loads(body["content"]))
        return 200, {"code": 0, "data": {"message_id": f"om_r2_rep_{len(posted)}"}}

    monkeypatch.setattr(feishu_sender, "post_json", ok_post)

    # Run scan inside call("quant", ...) and pre-seed BTCUSDT's NEW_WATCH semantic event in TickLedger
    # as already SENT under AI_UNAVAILABLE (different rendered digest), while ETHUSDT is brand-new
    # and AI returns VERIFIED for BOTH. This simulates a repeated receipt / AI availability flip.
    from quant_agent_bridge.proactive_analysis import TRANSITION_POLICY

    def scan_with_preseeded_btc():
        payload = env["execute_scan"]()
        btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
        btc_new_watch_id = digest([
            TRANSITION_POLICY, "BTCUSDT", btc_card["strategy"], btc_card["episode_id"], "NEW_WATCH", (), 1,
        ])
        root = radar_state_path(private_state)
        ledger = cadence.TickLedger(root / "recurrence.sqlite")
        prior_attempt, _ = ledger.reserve_alert(
            HOME_CHAT, btc_card["card_id"], "f" * 64, [{"id": btc_new_watch_id, "code": "NEW_WATCH"}],
        )
        assert prior_attempt is not None
        ledger.finish_alert(prior_attempt, "SENT", "V4_UNIFIED")
        return payload

    def verified_for_both(bus, policy, root_dir, reader, allowed_cards, universe, *,
                          authorized, clock_ms, account_provider=None, events=(), tick=None,
                          horizon_cards=None, horizon_contexts=None):
        from quant_agent_bridge.context_reader import read_card_context

        btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
        eth_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "ETHUSDT")
        acct = LockedAccountContextProvider().read()
        out = []
        for target_card in (btc_card, eth_card):
            ev = next(e for e in events if e.source_card_id == target_card["card_id"])
            ctx = read_card_context(root_dir, target_card, card_lane="GENUINE", symbols=universe)
            prompt = advisory_prompt_v2(ev, acct, tier="FAST", card=target_card, market_context=ctx, now_ms=clock_ms())
            reply = FixtureAdvisoryV2Backend(model_executed="gpt-5-fast").generate(
                prompt, model_requested="gpt-5-fast", max_input_tokens=16_384, max_output_tokens=2048, timeout_ms=5000,
            )
            adv = verify_advisory_v2(
                reply, ev, acct, tier="FAST",
                authoritative_numbers=build_authoritative_numbers(ev, card=target_card, market_context=ctx),
                model_requested="gpt-5-fast", now_ms=clock_ms(), max_output_tokens=2048,
            )
            out.append({
                "event_id": ev.event_id,
                "status": "READY_FOR_DELIVERY",
                "reason": "DRY_RUN_VERIFIED",
                "card_a_delivery_ready": True,
                "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
                "delivery_label": DELIVERY_LABEL_VERIFIED,
                "advisory": adv.to_json_object(),
            })
        return out

    monkeypatch.setattr(dispatch, "_run_event_advisory", verified_for_both)

    result = dispatch._run_v2(
        timer_unit_path=env["timer_path"],
        systemd_runner=env["systemd_runner"],
        now=env["now_dt"],
        approval_path=env["approval_path"],
        state_dir=private_state,
        release_manifest_path=env["manifest"],
        expected_uid=os.geteuid(),
        call=lambda cmd, *args: scan_with_preseeded_btc() if cmd == "quant" else pytest.fail("legacy send"),
        release_verifier=lambda *_: None,
    )

    btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
    eth_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "ETHUSDT")
    assert result["scan"] == "PUBLISHED"
    by_cid = {entry["card_id"]: entry for entry in result["unified_opportunity_delivery"]}
    # BTCUSDT was already sent under AI_UNAVAILABLE -> MUST be suppressed even though AI is now VERIFIED!
    assert by_cid[btc_card["card_id"]]["status"] == "SKIPPED"
    assert by_cid[btc_card["card_id"]]["delivery_status"] == "SUPPRESSED_DUPLICATE_EFFECT"
    # ETHUSDT is fresh -> MUST still be sent (SKIPPED on BTCUSDT does NOT halt ETHUSDT)!
    assert by_cid[eth_card["card_id"]]["status"] == "SENT"
    assert len(posted) == 1
    assert "ETHUSDT" in json.dumps(posted[0], ensure_ascii=False)
    assert DELIVERY_LABEL_VERIFIED in json.dumps(posted[0], ensure_ascii=False)
    assert dispatch._delivery_failed(result) is False
