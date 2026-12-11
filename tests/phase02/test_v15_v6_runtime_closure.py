"""Targeted runtime-closure regressions for PKG-V15-V6-RUNTIME-CLOSURE-20261207.

Covers all confirmed Sol QA findings:
- P1 #1: Guardian CLI recovery delivery wiring, all 6 transitions, ACK, UNKNOWN_DELIVERY,
         duplicate suppression, explicit reconciliation, default-off lifecycle, exit codes.
- P1 #2: Real Feishu ingress Risk Center provider wiring (no-cache, fresh flat, fresh active,
         stale, partial/missing orders, revoked, count/detail mismatch, zero refresh/network).
- P1 #3: MTF independent per-timeframe freshness (fresh, boundary, stale, missing, future,
         card-fresh/layer-stale) and 5m vs Quote timestamp separation.
- P1 #4: 1D EMA10 background bias semantics (never mislabeled UP/DOWN directional regime).
- P2 #5: Feishu PATCH 14-day anchor-age guard wired to production ingress + fail-closed fallback.
- P2 #6: Browser QA runner preflight BLOCKED reporting and runtime-wheel dependency isolation.
"""

from __future__ import annotations

import copy
import http.client
import importlib.util
import json
import socket
import sqlite3
from dataclasses import asdict, replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from _phase02_helpers import NOW, TICK, _capture_with_card, _open_orders_venue, _v3_fixture_reply
from test_i3_layer2_readonly_account import Clock, approval_policy, private_json
from test_runtime import pki  # noqa: F401
from test_v15_client05_sol import (
    _bind,
    _buttons,
    _overview,
    _overview_cards,
    _qualified_candidate,
    _text,
)
from test_v15_client06c_release import _assert_budget, config_file, offline_feishu  # noqa: F401
from test_v15_v6_integrated_terminal import _fresh_account, _make_feishu_config, _pos, _stop_order
from test_w2_g2_native_runtime_5sym import load_infra
from test_w2_p0_daily_use_hardening import SENDER, SIGNING_KEY, interaction  # noqa: F401

from quant_agent_bridge import feishu_sender
from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.account_context_provider import (
    ReadOnlyAccountContextProvider,
    readonly_risk_center_provider,
)
from quant_agent_bridge.advisory_types import EventAdvisoryPolicy
from quant_agent_bridge.client05_interaction import Client05Interaction
from quant_agent_bridge.feishu_environment import bind_actions
from quant_agent_bridge.feishu_sender import (
    FEISHU_PATCH_MAX_AGE_MS,
    NATIVE_CARD_UPDATE_DEFAULT_ENABLED,
    NATIVE_CARD_UPDATE_VERIFICATION_STATUS,
    build_feishu_patch_transport,
)
from quant_agent_bridge.guardian_incidents import (
    GUARDIAN_INCIDENTS_DB,
    GuardianIncidentLedger,
    GuardianIncidentPolicy,
    IncidentTransition,
    render_guardian_incident_card,
    sanitized_account_scope_digest,
)
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.hermes_runs_client import FEISHU_ACTION_KEY, FEISHU_GATEWAY_KEY
from quant_agent_bridge.market_capture import CapturedMarket
from quant_agent_bridge.mtf_regime_view import (
    DEFAULT_MAX_QUOTE_AGE_MS,
    TIMEFRAME_LAG_TOLERANCE_MS,
    TIMEFRAME_WIDTH_MS,
    build_mtf_regime_view,
    render_mtf_regime_card,
    timeframe_max_age_ms,
)
from quant_agent_bridge.outbox import (
    CARD_UPDATES_NAME,
    CardUpdateKey,
    CardUpdateOutbox,
    SummaryDeliveryKey,
    SummaryDeliveryOutbox,
    card_update_anchor_created_ms_lookup,
)
from quant_agent_bridge.risk_center import build_risk_center_view, render_risk_center
from quant_core.account_context import (
    OpenOrdersSnapshotV1,
    capture_guardian_context,
)
from quant_core.model import digest
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.opportunity_triage import TriageCandidate, triage_opportunities
from quant_core.portfolio_risk import OwnerRiskPolicy
from quant_core.position_guardian import (
    DELIVERY_LABEL_NO_LLM,
    GuardianAlertV1,
    GuardianReportV1,
    PositionGuardian,
)
from quant_transport import layer2
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import DAILY_USE_SYMBOLS

# =============================================================================
# P1 #1: Guardian CLI Recovery Delivery & Full Lifecycle Integration
# =============================================================================

@pytest.mark.parametrize("native_guardian", [False, True])
def test_guardian_cli_recovery_delivery_end_to_end_with_provider_ack(
    private_state, pki, monkeypatch, capsys, native_guardian,  # noqa: F811
):
    runner = load_infra(monkeypatch, "run_guardian")
    clock = Clock()
    clock.wall = clock.wall // 60_000 * 60_000 + 5_000
    ca, _ = pki
    policy = approval_policy(private_state, ca, 23001, clock)
    feishu_path = config_file(private_state, receive_id=HOME_CHAT, native_guardian_alerts=native_guardian)
    guardian_cfg = private_state / "guardian.json"
    private_json(guardian_cfg, {
        "enabled": True,
        "state": str(private_state),
        "layer2": asdict(policy),
        "feishu_config_path": str(feishu_path),
        "feishu_config_sha256": sha256(feishu_path.read_bytes()).hexdigest(),
        "receive_id": HOME_CHAT,
        "enable_incident_lifecycle": True,
    })

    sent_payloads: list[dict] = []
    msg_counter = [0]

    def fake_post(_host, _port, _ctx, path, body, *, token=None):
        if path == feishu_sender.TOKEN_PATH:
            return 200, {"code": 0, "tenant_access_token": "t-fixture-guardian-token-001"}
        msg_counter[0] += 1
        sent_payloads.append(body)
        return 200, {"code": 0, "data": {"message_id": f"om_guardian_cli_{msg_counter[0]}"}}

    monkeypatch.setattr(feishu_sender, "post_json", fake_post)
    monkeypatch.setattr(feishu_sender, "tls_context", lambda: object())
    monkeypatch.setattr(runner, "SystemClock", lambda: clock)

    scenario = {"mode": "unprotected"}

    def fake_capture(_policy, _store, _approval, *, clock=None, boot=None):
        ts = clock.sample().wall_ms
        if scenario["mode"] == "unprotected":
            pos = (_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="45000"),)
            orders = OpenOrdersSnapshotV1(utc_timestamp(ts), "OK", "OK", ())
            acc = _fresh_account(ts, open_positions=1, gross="5000", net="5000", equity="10000", leverage="0.5")
        elif scenario["mode"] == "worsened":
            pos = (_pos("BTCUSDT", side="BOTH", qty="0.1", mark="48500", notional="4850", liq="45000"),)
            orders = OpenOrdersSnapshotV1(utc_timestamp(ts), "OK", "OK", ())
            acc = _fresh_account(ts, open_positions=1, gross="4850", net="4850", equity="10000", leverage="0.485")
        else:  # protected -> triggers RECOVERED!
            pos = (_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="45000"),)
            orders = OpenOrdersSnapshotV1(
                utc_timestamp(ts), "OK", "OK",
                (_stop_order("s1", symbol="BTCUSDT", side="SELL", pos_side="BOTH", stop_price="48000", qty="0.1", now_ms=ts),),
            )
            acc = _fresh_account(ts, open_positions=1, gross="5000", net="5000", equity="10000", leverage="0.5")
        snap = SimpleNamespace(risk=acc, position_snapshots=pos)
        return snap, orders

    monkeypatch.setattr(runner, "capture_guardian_context", fake_capture)

    # Tick 1: INITIAL_CRITICAL delivered and provider-ACKed, CLI exits 0.
    assert runner.main(["--config", str(guardian_cfg)]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["status"] == "GUARDIAN_CHECKED" and "guardian" not in out1
    assert len(out1["delivery"]) == 1
    assert out1["delivery"][0]["status"] == "SENT"
    assert out1["delivery"][0]["delivery_status"] == "SENT"
    assert out1["delivery"][0]["trigger_reason"] == "INITIAL_CRITICAL"
    assert out1["delivery"][0]["message_id"] == "om_guardian_cli_1"
    assert len(sent_payloads) == 1

    # Tick 2 (+60s): Same unprotected condition -> deduped, ZERO Feishu sends, CLI exits 0.
    clock.advance(60_000)
    assert runner.main(["--config", str(guardian_cfg)]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["delivery"][0]["status"] == "SUPPRESSED_ACTIVE_DEDUP"
    assert out2["delivery"][0]["delivery_status"] == "NOT_NEEDED"
    assert len(sent_payloads) == 1

    # Tick 3 (+120s): Material worsening -> MATERIAL_WORSENING sent and ACKed, CLI exits 0.
    scenario["mode"] = "worsened"
    clock.advance(60_000)
    assert runner.main(["--config", str(guardian_cfg)]) == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["delivery"][0]["trigger_reason"] == "MATERIAL_WORSENING"
    assert out3["delivery"][0]["delivery_status"] == "SENT"
    assert out3["delivery"][0]["message_id"] == "om_guardian_cli_2"
    assert len(sent_payloads) == 2

    # Tick 4 (+180s): Protective stop restored -> RECOVERED (alert=None!) reaches incident_sink, gets ACK, CLI exits 0!
    scenario["mode"] = "protected"
    clock.advance(60_000)
    assert runner.main(["--config", str(guardian_cfg)]) == 0
    out4 = json.loads(capsys.readouterr().out)
    assert out4["status"] == "GUARDIAN_CHECKED"
    assert len(out4["delivery"]) == 1
    rec_delivery = out4["delivery"][0]
    assert rec_delivery["action"] == "RECOVERED"
    assert rec_delivery["trigger_reason"] == "RECOVERY"
    assert rec_delivery["status"] == "SENT"
    assert rec_delivery["delivery_status"] == "SENT"
    assert rec_delivery["message_id"] == "om_guardian_cli_3"
    assert rec_delivery["bypass_llm"] is True
    assert rec_delivery["delivery_label"] == DELIVERY_LABEL_NO_LLM
    assert len(sent_payloads) == 3

    rec_card = json.loads(sent_payloads[2]["content"])
    if native_guardian:
        _assert_budget(rec_card)
        assert rec_card["header"]["template"] == "green"
        assert not _buttons(rec_card)
        rec_text = _text(rec_card).replace(r"\_", "_")
        assert "已确认恢复" in rec_text and DELIVERY_LABEL_NO_LLM in rec_text
    else:
        assert rec_card["header"]["template"] == "green"
        assert "RECOVERY" in rec_card["header"]["title"]["content"]
        assert DELIVERY_LABEL_NO_LLM in sent_payloads[2]["content"]
        assert "Mark price" not in sent_payloads[2]["content"]

    # Confirm ledger persisted PROVIDER_ACK for the recovery notification!
    ledger = GuardianIncidentLedger(private_state)
    inc = ledger.get_incident(rec_delivery["incident_id"])
    assert inc is not None and inc.state == "RECOVERED"
    notes = ledger.incident_notifications(inc.incident_id, limit=10)
    rec_note = next(n for n in notes if n["trigger_reason"] == "RECOVERY")
    assert rec_note["state"] == "PROVIDER_ACK"
    assert rec_note["message_id"] == "om_guardian_cli_3"
    assert rec_note["bypass_llm"] == 1

    # Tick 5 (+240s): Condition reappears -> REOPENED transition delivered & ACKed!
    scenario["mode"] = "unprotected"
    clock.advance(60_000)
    assert runner.main(["--config", str(guardian_cfg)]) == 0
    out5 = json.loads(capsys.readouterr().out)
    assert out5["delivery"][0]["action"] == "REOPENED"
    assert out5["delivery"][0]["trigger_reason"] == "REOPENED"
    assert out5["delivery"][0]["delivery_status"] == "SENT"
    assert out5["delivery"][0]["message_id"] == "om_guardian_cli_4"
    assert len(sent_payloads) == 4


def test_guardian_incident_renderer_covers_all_six_transitions_no_llm(private_state):
    ledger = GuardianIncidentLedger(
        private_state,
        policy=GuardianIncidentPolicy(reminder_interval_ms=60_000, max_reminders=2, worsening_delta_pct=Decimal("0.005")),
    )
    scope = sanitized_account_scope_digest("all_six_scope")

    def _alert(sev: str, prot: str, ts: int, mark: str = "100"):
        return GuardianAlertV1(
            alert_id=digest(["all6", sev, prot, ts, mark]),
            symbol="SOLUSDT",
            is_off_universe=False,
            alert_type="STOP_LOSS_PROXIMITY",
            severity=sev,
            protection_status=prot,
            delivery_label=DELIVERY_LABEL_NO_LLM,
            bypass_llm=True,
            mark_price=mark,
            liquidation_price="80",
            exchange_observed_stops=("95",),
            exchange_observed_order_categories=("NORMAL",),
            manual_plan_stop=None,
            reason_codes=("STOP_PROXIMITY",),
            message="SOLUSDT LONG stop proximity",
            advisory_only_disclaimer="ADVISORY_ONLY",
            generated_utc=utc_timestamp(ts),
        )

    def _report(ts: int, alerts: tuple[GuardianAlertV1, ...]):
        from quant_core.position_guardian import PositionStatusV1

        sol_pos = PositionStatusV1(
            symbol="SOLUSDT", direction="LONG", position_side="BOTH", is_off_universe=False,
            position_qty="10", mark_price="100", liquidation_price="80",
            protection_status="EXCHANGE_PROTECTED", exchange_observed_stops=("95",),
            exchange_observed_order_ids=("o1",), exchange_observed_categories=("NORMAL",),
            exchange_observed_orders=(), manual_plan_stop=None, distance_to_stop_pct="0.05",
            distance_to_liquidation_pct="0.20", structural_context_reused=False, observation_notes=(),
        )
        return GuardianReportV1(
            checked_utc=utc_timestamp(ts),
            delivery_label=DELIVERY_LABEL_NO_LLM,
            bypass_llm=True,
            full_scan_required=False,
            account_freshness="FRESH",
            normal_orders_status="OK",
            algo_orders_status="OK",
            evaluated_positions=(sol_pos,),
            alerts=alerts,
        )

    # 1. OPENED/INITIAL_CRITICAL (separate symbol)
    tr_init = ledger.ingest_report(
        _report(NOW, (replace(_alert("CRITICAL", "UNPROTECTED", NOW), symbol="ETHUSDT", alert_type="MISSING_PROTECTIVE_STOP"),)),
        account_scope_digest=scope, now_ms=NOW,
    )[0]
    assert tr_init.action == "OPENED" and tr_init.notify_reason == "INITIAL_CRITICAL"

    # 2. ESCALATED/ESCALATION (WARNING -> CRITICAL)
    ledger.ingest_report(_report(NOW + 10_000, (_alert("WARNING", "EXCHANGE_PROTECTED", NOW + 10_000),)),
                         account_scope_digest=scope, now_ms=NOW + 10_000)
    tr_esc = next(
        tr for tr in ledger.ingest_report(
            _report(NOW + 20_000, (_alert("CRITICAL", "EXCHANGE_PROTECTED", NOW + 20_000),)),
            account_scope_digest=scope, now_ms=NOW + 20_000,
        ) if tr.incident.symbol == "SOLUSDT"
    )
    assert tr_esc.action == "ESCALATED" and tr_esc.notify_reason == "ESCALATION"

    # 3. WORSENED/MATERIAL_WORSENING (protection downgraded)
    tr_worse = next(
        tr for tr in ledger.ingest_report(
            _report(NOW + 30_000, (_alert("CRITICAL", "UNPROTECTED", NOW + 30_000),)),
            account_scope_digest=scope, now_ms=NOW + 30_000,
        ) if tr.incident.symbol == "SOLUSDT"
    )
    assert tr_worse.action == "WORSENED" and tr_worse.notify_reason == "MATERIAL_WORSENING"

    # 4. REMINDER_DUE/REMINDER
    tr_rem = next(
        tr for tr in ledger.ingest_report(
            _report(NOW + 100_000, (_alert("CRITICAL", "UNPROTECTED", NOW + 100_000),)),
            account_scope_digest=scope, now_ms=NOW + 100_000,
        ) if tr.incident.symbol == "SOLUSDT"
    )
    assert tr_rem.action == "REMINDER_DUE" and tr_rem.notify_reason == "REMINDER"

    # 5. RECOVERED/RECOVERY (alert=None!)
    tr_rec = next(
        tr for tr in ledger.ingest_report(_report(NOW + 120_000, ()), account_scope_digest=scope, now_ms=NOW + 120_000)
        if tr.incident.symbol == "SOLUSDT"
    )
    assert tr_rec.action == "RECOVERED" and tr_rec.notify_reason == "RECOVERY" and tr_rec.alert is None

    # 6. REOPENED/REOPENED
    tr_reopen = ledger.ingest_report(
        _report(NOW + 140_000, (_alert("CRITICAL", "UNPROTECTED", NOW + 140_000),)),
        account_scope_digest=scope, now_ms=NOW + 140_000,
    )[0]
    assert tr_reopen.action == "REOPENED" and tr_reopen.notify_reason == "REOPENED"

    for tr in (tr_init, tr_esc, tr_worse, tr_rem, tr_rec, tr_reopen):
        for native in (False, True):
            card = render_guardian_incident_card(tr, include_private_levels=False, native=native)
            if native:
                _assert_budget(card)
                assert not _buttons(card)
                text = _text(card).replace(r"\_", "_")
            else:
                text = json.dumps(card, ensure_ascii=False)
                assert "Mark price" not in text
            assert DELIVERY_LABEL_NO_LLM in text
            assert "TRADE DISABLED" in text


def test_guardian_cli_ambiguous_recovery_blocks_resend_and_reconciles(
    private_state, pki, monkeypatch, capsys,  # noqa: F811
):
    runner = load_infra(monkeypatch, "run_guardian")
    clock = Clock()
    clock.wall = clock.wall // 60_000 * 60_000 + 5_000
    ca, _ = pki
    policy = approval_policy(private_state, ca, 23001, clock)
    feishu_path = config_file(private_state, receive_id=HOME_CHAT, native_guardian_alerts=False)
    guardian_cfg = private_state / "guardian.json"
    private_json(guardian_cfg, {
        "enabled": True,
        "state": str(private_state),
        "layer2": asdict(policy),
        "feishu_config_path": str(feishu_path),
        "feishu_config_sha256": sha256(feishu_path.read_bytes()).hexdigest(),
        "receive_id": HOME_CHAT,
        "enable_incident_lifecycle": True,
    })

    send_attempts = []
    fail_on_recovery = [False]

    def fake_post(_host, _port, _ctx, path, body, *, token=None):
        if path == feishu_sender.TOKEN_PATH:
            return 200, {"code": 0, "tenant_access_token": "t-fixture-guardian-token-002"}
        send_attempts.append(body)
        if fail_on_recovery[0]:
            return 500, {}  # Ambiguous wire response -> UNKNOWN_DELIVERY!
        return 200, {"code": 0, "data": {"message_id": f"om_g_amb_{len(send_attempts)}"}}

    monkeypatch.setattr(feishu_sender, "post_json", fake_post)
    monkeypatch.setattr(feishu_sender, "tls_context", lambda: object())
    monkeypatch.setattr(runner, "SystemClock", lambda: clock)

    state_flag = {"protected": False}

    def fake_capture(_policy, _store, _approval, *, clock=None, boot=None):
        ts = clock.sample().wall_ms
        pos = (_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="45000"),)
        orders = OpenOrdersSnapshotV1(
            utc_timestamp(ts), "OK", "OK",
            (_stop_order("s1", symbol="BTCUSDT", side="SELL", pos_side="BOTH", stop_price="48000", qty="0.1", now_ms=ts),)
            if state_flag["protected"] else (),
        )
        acc = _fresh_account(ts, open_positions=1, gross="5000", net="5000", equity="10000", leverage="0.5")
        return SimpleNamespace(risk=acc, position_snapshots=pos), orders

    monkeypatch.setattr(runner, "capture_guardian_context", fake_capture)

    # Tick 1: open critical incident -> SENT, exit 0.
    assert runner.main(["--config", str(guardian_cfg)]) == 0
    _ = json.loads(capsys.readouterr().out)

    # Tick 2: recover while Feishu returns 500 -> UNKNOWN_DELIVERY, CLI exit code 1!
    state_flag["protected"] = True
    fail_on_recovery[0] = True
    clock.advance(60_000)
    assert runner.main(["--config", str(guardian_cfg)]) == 1
    out2 = json.loads(capsys.readouterr().out)
    rec_item = out2["delivery"][0]
    assert rec_item["action"] == "RECOVERED"
    assert rec_item["delivery_status"] == "UNKNOWN_DELIVERY"
    nkey = rec_item["notification_key"]
    assert len(send_attempts) == 2

    # Attempting to dispatch the exact same recovery transition NEVER blind-resends!
    ledger = GuardianIncidentLedger(private_state)
    inc = ledger.get_incident(rec_item["incident_id"])
    assert inc is not None
    rec_tr = IncidentTransition(incident=inc, action="RECOVERED", should_notify=True, notify_reason="RECOVERY", alert=None)
    re_dispatch = ledger.dispatch_notification(
        rec_tr, sender=lambda *_: pytest.fail("blind resend must never occur"), now_ms=clock.wall + 1000,
    )
    assert re_dispatch["status"] == "UNKNOWN_DELIVERY"
    assert len(send_attempts) == 2

    # Explicit provider-ACK reconciliation marks SENT and permanently suppresses resends.
    reconciled = ledger.reconcile_notification(nkey, message_id="om_reconciled_rec_01", now_ms=clock.wall + 2000)
    assert reconciled == {"notification_key": nkey, "status": "SENT", "message_id": "om_reconciled_rec_01"}
    after = ledger.dispatch_notification(
        rec_tr, sender=lambda *_: pytest.fail("already reconciled"), now_ms=clock.wall + 3000,
    )
    assert after["status"] == "ALREADY_SENT" and after["message_id"] == "om_reconciled_rec_01"


def test_guardian_cli_default_off_lifecycle_stays_off_and_exit_code(
    private_state, pki, monkeypatch, capsys, offline_feishu,  # noqa: F811
):
    runner = load_infra(monkeypatch, "run_guardian")
    clock = Clock()
    clock.wall = clock.wall // 60_000 * 60_000 + 5_000
    ca, _ = pki
    policy = approval_policy(private_state, ca, 23001, clock)
    feishu_path = config_file(private_state, receive_id=HOME_CHAT)
    guardian_cfg = private_state / "guardian.json"
    private_json(guardian_cfg, {
        "enabled": True,
        "state": str(private_state),
        "layer2": asdict(policy),
        "feishu_config_path": str(feishu_path),
        "feishu_config_sha256": sha256(feishu_path.read_bytes()).hexdigest(),
        "receive_id": HOME_CHAT,
    })

    def fake_capture(_policy, _store, _approval, *, clock=None, boot=None):
        ts = clock.sample().wall_ms
        pos = (_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="45000"),)
        orders = OpenOrdersSnapshotV1(utc_timestamp(ts), "OK", "OK", ())
        acc = _fresh_account(ts, open_positions=1, gross="5000", net="5000", equity="10000", leverage="0.5")
        return SimpleNamespace(risk=acc, position_snapshots=pos), orders

    monkeypatch.setattr(runner, "capture_guardian_context", fake_capture)
    monkeypatch.setattr(runner, "SystemClock", lambda: clock)
    assert runner.main(["--config", str(guardian_cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "incident_transitions" not in out
    assert not (private_state / GUARDIAN_INCIDENTS_DB).exists()
    assert out["delivery"][0]["delivery_status"] == "SENT"


# =============================================================================
# P1 #2: Risk Center Provider Wired in Real Feishu Ingress + Consistency Guard
# =============================================================================

def _seed_layer2_cache(
    private_state: Path,
    ca: Path,
    leaves: dict,
    clock: Clock,
    *,
    account_responses: dict,
    normal_orders: list | None = None,
    algo_orders: list | None = None,
    include_orders_routes: bool = True,
    algo_status_404: bool = False,
    boot: str = "rc-ingress-test",
):
    order_routes = list(layer2.OPEN_ORDER_FETCH_ORDER) if include_orders_routes else []
    allowed = [*layer2.FETCH_ORDER, *order_routes]
    with _open_orders_venue(
        leaves["good"],
        clock,
        normal_orders=[] if normal_orders is None else normal_orders,
        algo_orders=[] if algo_orders is None else algo_orders,
        algo_status=404 if algo_status_404 else 200,
        account_responses=account_responses,
    ) as (port, _calls, _sigs):
        policy = approval_policy(
            private_state,
            ca,
            port,
            clock,
            symbols=list(DAILY_USE_SYMBOLS),
            allowed_get_routes=allowed,
        )
        store = Layer2Store(private_state / "account_context.sqlite")
        approval = policy.require_approval(clock.wall)
        snapshot, _orders = capture_guardian_context(policy, store, approval, clock=clock, boot=boot)
    return policy, snapshot


def test_feishu_ingress_real_wiring_risk_provider_and_no_network(private_state, pki, monkeypatch):  # noqa: F811
    relay = Path(__file__).resolve().parents[2] / "infrastructure/feishu-relay"
    monkeypatch.syspath_prepend(str(relay))
    import run_feishu_gateway as receiver

    monkeypatch.delenv("QUANT_RUNTIME_CONFIG", raising=False)
    ca, leaves = pki
    clock = Clock()
    boot = "ingress-risk-boot"

    state_dir = private_state / "state"
    radar_dir = private_state / "state-radar-v2"
    workspace_dir = private_state / "workspace"
    creds_dir = private_state / "creds"
    state_dir.mkdir(mode=0o700)
    (state_dir / "decision.sqlite").touch(mode=0o600)
    radar_dir.mkdir(mode=0o700)
    workspace_dir.mkdir(mode=0o700)
    creds_dir.mkdir(mode=0o700)
    (creds_dir / FEISHU_GATEWAY_KEY).write_bytes(b"g" * 32)
    (creds_dir / FEISHU_GATEWAY_KEY).chmod(0o400)
    (creds_dir / FEISHU_ACTION_KEY).write_bytes(SIGNING_KEY)
    (creds_dir / FEISHU_ACTION_KEY).chmod(0o400)
    pairing_path = private_state / "pairing.json"
    private_json(pairing_path, {SENDER: {"paired": True}})

    # Seed an authorized fresh ACTIVE Layer2 cache with a protected BTCUSDT position.
    active_account = {
        layer2.ACCOUNT: {"multiAssetsMargin": False, "totalMarginBalance": "10000",
                         "totalInitialMargin": "500", "availableBalance": "9500"},
        layer2.BALANCE: [{"asset": "USDT", "availableBalance": "9500"}],
        layer2.POSITION_RISK: [
            {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "0.1", "notional": "5000",
             "entryPrice": "50000", "markPrice": "50000", "liquidationPrice": "42000", "unRealizedProfit": "0"},
        ],
    }
    stop_row = {
        "orderId": "ord_stop_1", "symbol": "BTCUSDT", "side": "SELL", "type": "STOP_MARKET",
        "reduceOnly": True, "closePosition": False, "stopPrice": "48500", "origQty": "0.1",
        "executedQty": "0", "status": "NEW", "positionSide": "BOTH", "updateTime": clock.wall,
    }
    policy, _ = _seed_layer2_cache(
        workspace_dir, ca, leaves, clock,
        account_responses=active_account,
        normal_orders=[stop_row],
        algo_orders=[],
        boot=boot,
    )

    ingress_cfg = private_state / "ingress.json"
    private_json(ingress_cfg, {
        "schema": receiver.SCHEMA,
        "enabled": True,
        "app_id": "cli_risk_fixture",
        "environments": {
            "sandbox": {"enabled": False},
            "production": {
                "enabled": True,
                "state": str(state_dir),
                "workspace_state": str(workspace_dir),
                "pairing_policy": str(pairing_path),
                "home_chat_id": HOME_CHAT,
                "recipient_open_id": SENDER,
                "layer2": {"enabled": False},
                "card_update": {"enabled": False},
            },
        },
    })

    captured_gateways = {}

    def capture_gateway(socket_path, router, *, workspace_tick):
        captured_gateways.update(router._gateways)
        assert callable(workspace_tick)

    monkeypatch.setattr(receiver, "serve", capture_gateway)
    monkeypatch.setattr(receiver, "SystemClock", lambda: clock)

    # Forbid ANY refresh(), Layer2Transport, or outbound network during ingress startup AND Risk Center callbacks!
    monkeypatch.setattr(
        ReadOnlyAccountContextProvider,
        "refresh",
        lambda *a, **kw: pytest.fail("Risk Center callback must NEVER call refresh()"),
    )
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **kw: pytest.fail("Risk Center callback must NEVER open network sockets"),
    )
    monkeypatch.setattr(
        http.client,
        "HTTPSConnection",
        lambda *a, **kw: pytest.fail("Risk Center callback must NEVER invoke HTTPSConnection"),
    )

    assert receiver.main([
        "--profile", "production", "--transport", "ipc", "--config", str(ingress_cfg), "--socket", str(private_state / "ingress.sock"),
        "--credentials-dir", str(creds_dir),
    ]) == 0
    client05 = captured_gateways["production"].client05
    assert client05 is not None
    assert callable(client05.risk_provider)
    assert client05.update_transport is None

    # Wire minimal local summary anchor + overview capture so signed Risk Center callback renders through real client05!
    tick = clock.wall - clock.wall % 14_400_000
    rows = _overview_cards(synthetic=False, time=tick)
    view = _overview(rows, time=tick, synthetic=False)
    client05.capture = lambda: CapturedMarket(view, rows, {})
    s_key = SummaryDeliveryKey(
        HOME_CHAT, tick, "1" * 64, view.source_publication_sha256, view.summary_id, view.universe_digest, "2" * 64,
    )
    s_outbox = SummaryDeliveryOutbox(state_dir)
    s_outbox.claim(s_key)
    s_outbox.finish(s_key, "PROVIDER_ACK", "om_real_ingress_anchor")
    origin = FeishuOrigin(SENDER, HOME_CHAT, "om_real_ingress_anchor", clock.wall)
    risk_btn = bind_actions("risk", "a" * 64, chat_id=HOME_CHAT, sender_open_id=SENDER, signing_key=SIGNING_KEY)("refresh")

    # Production keeps the seeded private cache locked. Exercise the authorized
    # provider separately with the same data and no network.
    locked = client05.handle(origin, risk_btn, signing_key=SIGNING_KEY)["card"]["data"]
    _assert_budget(locked)
    assert "账户数据不可用" in _text(locked) and "10,000" not in _text(locked)
    provider = readonly_risk_center_provider(workspace_dir / "account_context.sqlite", policy, clock=clock, boot=boot)
    active = build_risk_center_view(now_ms=clock.wall, **provider())
    assert active.account_state == "FRESH_ACTIVE"
    card_active = render_risk_center(active)
    _assert_budget(card_active)
    txt_active = _text(card_active)
    assert "实时 · 持仓监控中" in txt_active
    assert "已保护" in txt_active and "BTCUSDT" in txt_active
    assert "账户数据不可用" not in txt_active
    assert "单笔风险预算" in txt_active and "硬上限 4%" in txt_active and "硬上限 10%" in txt_active

    # 2. Advance past cache TTL -> STALE!
    approval = policy.require_approval(clock.wall)
    clock.advance(approval.cache_ttl_seconds * 1000 + 1_000)
    card_stale = render_risk_center(build_risk_center_view(now_ms=clock.wall, **provider()))
    assert "快照过期" in _text(card_stale)

    # 3. Revoke approval file -> REVOKED (zero portfolio metrics exposed)!
    approval_file = Path(policy.approval_path)
    orig_approval = approval_file.read_bytes()
    private_json(approval_file, json.loads(orig_approval) | {"revoked": True})
    card_revoked = render_risk_center(build_risk_center_view(now_ms=clock.wall, **provider()))
    assert "授权已撤销" in _text(card_revoked)
    assert "10,000" not in _text(card_revoked) and "10000" not in _text(card_revoked)


def test_readonly_risk_center_provider_all_states_and_zero_network(private_state, pki, monkeypatch):  # noqa: F811
    ca, leaves = pki
    boot = "rc-states-boot"

    # 1. No cache (Layer2 disabled or cache file missing) -> UNAVAILABLE_LOCKED.
    clock = Clock()
    prov_disabled = readonly_risk_center_provider(
        private_state / "missing.sqlite", layer2.Layer2Policy(), clock=clock, boot=boot,
    )
    d_disabled = prov_disabled()
    v_disabled = build_risk_center_view(now_ms=clock.wall, **d_disabled)
    assert v_disabled.account_state == "UNAVAILABLE_LOCKED" and v_disabled.open_position_count is None

    # 2. Fresh flat (0 positions, NORMAL=OK, ALGO=OK) -> FRESH_FLAT + Fixed-R 2%/6% defaults.
    flat_dir = private_state / "flat"
    flat_dir.mkdir(mode=0o700)
    flat_account = {
        layer2.ACCOUNT: {"multiAssetsMargin": False, "totalMarginBalance": "5000",
                         "totalInitialMargin": "0", "availableBalance": "5000"},
        layer2.BALANCE: [{"asset": "USDT", "availableBalance": "5000"}],
        layer2.POSITION_RISK: [],
    }
    flat_policy, _ = _seed_layer2_cache(flat_dir, ca, leaves, clock, account_responses=flat_account, boot=boot)
    # After seeding cache, block all network/refresh completely!
    monkeypatch.setattr(ReadOnlyAccountContextProvider, "refresh", lambda *a, **kw: pytest.fail("refresh forbidden"))
    prov_flat = readonly_risk_center_provider(flat_dir / "account_context.sqlite", flat_policy, clock=clock, boot=boot)
    v_flat = build_risk_center_view(now_ms=clock.wall, **prov_flat())
    assert v_flat.account_state == "FRESH_FLAT" and v_flat.open_position_count == 0
    assert v_flat.risk_budget.status == "OK"
    assert v_flat.risk_budget.per_trade_risk_pct == "2%"
    assert v_flat.risk_budget.max_portfolio_risk_pct == "6%"
    assert v_flat.risk_budget.per_trade_hard_ceiling_pct == "4%"
    assert v_flat.risk_budget.portfolio_hard_ceiling_pct == "10%"

    # 3. Partial / missing ALGO order visibility -> PARTIAL + PROTECTION_UNKNOWN (never infer no orders!).
    partial_dir = private_state / "partial"
    partial_dir.mkdir(mode=0o700)
    active_account = {
        layer2.ACCOUNT: {"multiAssetsMargin": False, "totalMarginBalance": "10000",
                         "totalInitialMargin": "500", "availableBalance": "9500"},
        layer2.BALANCE: [{"asset": "USDT", "availableBalance": "9500"}],
        layer2.POSITION_RISK: [
            {"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "1", "notional": "3000",
             "entryPrice": "3000", "markPrice": "3000", "liquidationPrice": "2200", "unRealizedProfit": "0"},
        ],
    }
    partial_policy, _ = _seed_layer2_cache(
        partial_dir, ca, leaves, clock, account_responses=active_account,
        normal_orders=[], algo_status_404=True, boot=boot,
    )
    prov_partial = readonly_risk_center_provider(
        partial_dir / "account_context.sqlite", partial_policy, clock=clock, boot=boot,
    )
    v_partial = build_risk_center_view(now_ms=clock.wall, **prov_partial())
    assert v_partial.account_state == "PARTIAL"
    assert v_partial.normal_orders_status == "OK" and v_partial.algo_orders_status != "OK"
    assert v_partial.protection_counts["PROTECTION_UNKNOWN"] == 1
    assert v_partial.protection_counts["UNPROTECTED"] == 0  # Never infer UNPROTECTED when ALGO is missing!

    # 4. Authorized policy with missing cache file -> UNAVAILABLE_LOCKED.
    prov_no_cache = readonly_risk_center_provider(
        partial_dir / "does_not_exist.sqlite", partial_policy, clock=clock, boot=boot,
    )
    v_no_cache = build_risk_center_view(now_ms=clock.wall, **prov_no_cache())
    assert v_no_cache.account_state == "UNAVAILABLE_LOCKED"

    # 5. Revoked via authorized=lambda: False -> REVOKED.
    prov_rev = readonly_risk_center_provider(
        flat_dir / "account_context.sqlite", flat_policy, clock=clock, boot=boot, authorized=lambda: False,
    )
    v_rev = build_risk_center_view(now_ms=clock.wall, **prov_rev())
    assert v_rev.account_state == "REVOKED" and v_rev.total_equity_usdt is None


def test_risk_center_position_count_detail_mismatch_guard():
    orders_ok = OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "OK", ())

    # Active account count == 2 with ZERO detailed position rows -> MUST be PARTIAL, never FRESH_ACTIVE!
    v_zero_rows = build_risk_center_view(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=2, gross="10000", net="10000", leverage="1"),
        positions=(),
        open_orders=orders_ok,
        owner_policy=OwnerRiskPolicy(),
    )
    assert v_zero_rows.account_state == "PARTIAL"
    assert v_zero_rows.protection_counts["PROTECTION_UNKNOWN"] == 2
    card = render_risk_center(v_zero_rows)
    _assert_budget(card)
    assert "不一致" in _text(card) and "PROTECTION_UNKNOWN" in _text(card)

    # Active account count == 2 with only 1 detailed position row (even if evaluated protected!) -> PARTIAL + 1 UNKNOWN!
    guardian = PositionGuardian(universe_symbols=DAILY_USE_SYMBOLS)
    one_pos = (_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="42000"),)
    prot_orders = OpenOrdersSnapshotV1(
        utc_timestamp(NOW), "OK", "OK",
        (_stop_order("s1", symbol="BTCUSDT", side="SELL", pos_side="BOTH", stop_price="48000", qty="0.1", now_ms=NOW),),
    )
    rep = guardian.evaluate(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=2, gross="10000", net="10000", leverage="1"),
        positions=one_pos,
        open_orders=prot_orders,
    )
    v_one_row = build_risk_center_view(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=2, gross="10000", net="10000", leverage="1"),
        positions=one_pos,
        open_orders=prot_orders,
        guardian_report=rep,
        owner_policy=OwnerRiskPolicy(),
    )
    assert v_one_row.account_state == "PARTIAL"
    assert v_one_row.protection_counts["EXCHANGE_PROTECTED"] == 1
    assert v_one_row.protection_counts["PROTECTION_UNKNOWN"] == 1

    # Flat account count == 0 but 1 nonzero position row present -> PARTIAL, never FRESH_FLAT!
    v_flat_mismatch = build_risk_center_view(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=0, gross="0", net="0", leverage="0"),
        positions=one_pos,
        open_orders=orders_ok,
        owner_policy=OwnerRiskPolicy(),
    )
    assert v_flat_mismatch.account_state == "PARTIAL"


# =============================================================================
# P1 #3 & P1 #4: MTF Per-Timeframe Freshness, 5m/Quote Separation & 1D EMA Bias
# =============================================================================

def _full_mtf_card_and_context(now_ms: int):
    card, context = _qualified_candidate()
    card = copy.deepcopy(card)
    context = copy.deepcopy(context)
    card["evaluation_receipt"]["source_published_venue_ms"] = now_ms - 10_000
    card["evaluation_receipt"]["bar_cutoff_venue_ms"] = now_ms - 10_000
    context["context"]["as_of_ms"] = now_ms - 10_000
    for tf in ("1d", "4h", "1h", "15m", "5m"):
        context["context"]["candle_completeness"][tf]["watermark_ms"] = now_ms - 10_000
    card["features_view"] = {
        "background_1d": {"tone": "ABOVE_EMA", "close": "52000", "ema10": "50000", "latest_end_ms": now_ms - 60_000},
        "regime_4h": {"state": "UP", "structure": "HIGHER_SWINGS", "latest_end_ms": now_ms - 60_000},
        "screen": "TREND_PULLBACK",
        "signal_1h": {"bar_end_ms": now_ms - 60_000, "matching_families": ["TREND_PULLBACK"]},
    }
    card["current_regime_4h"] = card["features_view"]["regime_4h"]
    card["episode"]["trigger_bar"] = {"end_ms": now_ms - 60_000}
    card["card_context"]["quote"] = {
        "event_ms": now_ms - 5_000,
        "values": {"bidPrice": "99.95", "askPrice": "100.05"},
    }
    return card, context


@pytest.mark.parametrize(("frame", "idx", "nominal"), [
    ("1D", 0, "CLOSED"),
    ("4H", 1, "CLOSED"),
    ("1H", 2, "CLOSED"),
    ("15m", 3, "CLOSED_CONFIRMED"),
    ("5m", 4, "CLOSED"),
])
def test_mtf_per_timeframe_freshness_all_layers(frame, idx, nominal):
    max_age = timeframe_max_age_ms(frame)
    assert max_age == TIMEFRAME_WIDTH_MS[frame] + TIMEFRAME_LAG_TOLERANCE_MS[frame]

    def _set_layer_ts(card: dict, ctx: dict, ts: int | None):
        if frame == "1D":
            card["features_view"]["background_1d"]["latest_end_ms"] = ts
            ctx["context"]["candle_completeness"]["1d"]["watermark_ms"] = ts
        elif frame == "4H":
            card["features_view"]["regime_4h"]["latest_end_ms"] = ts
            card["current_regime_4h"]["latest_end_ms"] = ts
            ctx["context"]["candle_completeness"]["4h"]["watermark_ms"] = ts
        elif frame == "1H":
            card["features_view"]["signal_1h"]["bar_end_ms"] = ts
            ctx["context"]["candle_completeness"]["1h"]["watermark_ms"] = ts
        elif frame == "15m":
            card["episode"]["trigger_bar"]["end_ms"] = ts
            ctx["context"]["candle_completeness"]["15m"]["watermark_ms"] = ts
        elif frame == "5m":
            ctx["context"]["candle_completeness"]["5m"]["watermark_ms"] = ts

    # 1. Fresh
    card, ctx = _full_mtf_card_and_context(NOW)
    _set_layer_ts(card, ctx, NOW - 10_000)
    v_fresh = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    assert v_fresh.is_stale is False
    assert v_fresh.layers[idx].freshness == "FRESH"
    assert v_fresh.layers[idx].bar_state == nominal

    # 2. Exact tolerance boundary (age == width + lag_tolerance) -> still FRESH!
    card, ctx = _full_mtf_card_and_context(NOW)
    _set_layer_ts(card, ctx, NOW - max_age)
    v_bound = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    assert v_bound.layers[idx].freshness == "FRESH"
    assert v_bound.layers[idx].bar_state == nominal

    # 3. Card-fresh / Layer-stale (1 ms past tolerance!) -> STALE even while card is fresh!
    card, ctx = _full_mtf_card_and_context(NOW)
    _set_layer_ts(card, ctx, NOW - max_age - 1)
    v_stale = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    assert v_stale.is_stale is False
    assert v_stale.layers[idx].freshness == "STALE"
    assert v_stale.layers[idx].bar_state == "STALE"
    # Other layers remain fresh and unaffected!
    for other_idx in range(5):
        if other_idx != idx:
            assert v_stale.layers[other_idx].freshness == "FRESH"

    # 4. Missing timestamp -> NEVER CLOSED!
    card, ctx = _full_mtf_card_and_context(NOW)
    _set_layer_ts(card, ctx, None)
    v_missing = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    assert v_missing.layers[idx].freshness == "MISSING"
    assert v_missing.layers[idx].bar_state == "UNKNOWN"
    assert v_missing.layers[idx].bar_state != "CLOSED"

    # 5. Future timestamp -> NEVER CLOSED!
    card, ctx = _full_mtf_card_and_context(NOW)
    _set_layer_ts(card, ctx, NOW + 5_000)
    v_future = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    assert v_future.layers[idx].freshness == "FUTURE"
    assert v_future.layers[idx].bar_state == "STALE"


def test_mtf_sol_repro_card_fresh_1d_10d_old_4h_48h_old():
    card, ctx = _full_mtf_card_and_context(NOW)
    card["features_view"]["background_1d"]["latest_end_ms"] = NOW - 10 * 86_400_000
    card["features_view"]["regime_4h"]["latest_end_ms"] = NOW - 48 * 3_600_000
    card["current_regime_4h"]["latest_end_ms"] = NOW - 48 * 3_600_000

    view = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    assert view.is_stale is False  # Card itself is fresh (10s old)
    assert view.layers[0].bar_state == "STALE" and view.layers[0].freshness == "STALE"
    assert view.layers[1].bar_state == "STALE" and view.layers[1].freshness == "STALE"
    assert view.layers[2].bar_state == "CLOSED" and view.layers[2].freshness == "FRESH"
    assert view.layers[3].bar_state == "CLOSED_CONFIRMED" and view.layers[3].freshness == "FRESH"
    assert view.layers[4].bar_state == "CLOSED" and view.layers[4].freshness == "FRESH"
    assert view.alignment_state == "UNKNOWN"
    rendered = render_mtf_regime_card(view)
    _assert_budget(rendered)
    assert "数据过期" in _text(rendered)


def test_mtf_5m_and_quote_freshness_strictly_separated():
    # 1. Sol's repro: quote has bid/ask values and NO event_ms/available_ms, NO 5m watermark.
    card, _ctx = _full_mtf_card_and_context(NOW)
    card["card_context"]["quote"] = {"values": {"bidPrice": "99.95", "askPrice": "100.05"}}
    v_no_5m_no_qts = build_mtf_regime_view(card, market_context=None, now_ms=NOW)
    l5 = v_no_5m_no_qts.layers[4]
    assert l5.bar_state == "UNKNOWN"  # NEVER CLOSED!
    assert l5.freshness == "MISSING"
    assert l5.quote_ts_ms is None  # NEVER inferred from card as_of_ms!
    assert l5.quote_freshness == "UNKNOWN"
    assert "UNKNOWN/UNAVAILABLE" in l5.detail

    # 2. Fresh 5m watermark + quote WITHOUT timestamp -> 5m independently verified CLOSED, quote time UNKNOWN/UNAVAILABLE!
    card, ctx = _full_mtf_card_and_context(NOW)
    card["card_context"]["quote"] = {"values": {"bidPrice": "99.95", "askPrice": "100.05"}}
    v_5m_ok_q_unknown = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    l5_b = v_5m_ok_q_unknown.layers[4]
    assert l5_b.freshness == "FRESH"
    assert l5_b.bar_state == "CLOSED"
    assert l5_b.quote_ts_ms is None
    assert l5_b.quote_freshness == "UNKNOWN"
    assert "UNKNOWN/UNAVAILABLE" in l5_b.detail

    # 3. Quote at exact boundary (60s) -> FRESH; 60s + 1ms -> STALE while 5m freshness stays FRESH!
    card, ctx = _full_mtf_card_and_context(NOW)
    card["card_context"]["quote"]["event_ms"] = NOW - DEFAULT_MAX_QUOTE_AGE_MS
    v_q_bound = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    assert v_q_bound.layers[4].quote_freshness == "FRESH" and v_q_bound.layers[4].bar_state == "CLOSED"

    card["card_context"]["quote"]["event_ms"] = NOW - DEFAULT_MAX_QUOTE_AGE_MS - 1
    v_q_stale = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    assert v_q_stale.layers[4].freshness == "FRESH"
    assert v_q_stale.layers[4].quote_freshness == "STALE"
    assert v_q_stale.layers[4].bar_state == "STALE"

    # 4. Quote future timestamp -> FUTURE + STALE.
    card["card_context"]["quote"]["event_ms"] = NOW + 1_000
    v_q_future = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    assert v_q_future.layers[4].quote_freshness == "FUTURE"
    assert v_q_future.layers[4].bar_state == "STALE"


def test_mtf_1d_ema_background_not_mislabeled_as_directional_regime():
    card, ctx = _full_mtf_card_and_context(NOW)

    # ABOVE_EMA + 4H UP -> 1D direction is None (EMA background bias only!), close & EMA10 preserved!
    v_above = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    d1 = v_above.layers[0]
    assert d1.direction is None
    assert d1.background_bias == "ABOVE_EMA"
    assert "EMA10" in d1.headline and "52,000" in d1.detail and "50,000" in d1.detail
    assert v_above.alignment_state == "ALIGNED"
    assert "EMA10 背景" in v_above.alignment_note
    assert "非独立确认的 1D 趋势体制" in v_above.alignment_note
    assert "1D 与 4H 方向一致" not in v_above.alignment_note

    # AT_OR_BELOW_EMA + 4H UP -> 1D direction is still None (NOT "DOWN"!), truthful conflict wording!
    card_below = copy.deepcopy(card)
    card_below["features_view"]["background_1d"]["tone"] = "AT_OR_BELOW_EMA"
    v_below = build_mtf_regime_view(card_below, market_context=ctx, now_ms=NOW)
    assert v_below.layers[0].direction is None
    assert v_below.layers[0].background_bias == "AT_OR_BELOW_EMA"
    assert v_below.alignment_state == "CONFLICT"
    assert "EMA10 背景" in v_below.alignment_note and "非新信号" in v_below.alignment_note

    # Preserve COMBINED_ONLY and SOURCE_DIGEST_MISMATCH invariants!
    stripped = copy.deepcopy(card)
    stripped["features_view"] = {}
    stripped.pop("current_regime_4h", None)
    v_comb = build_mtf_regime_view(stripped, market_context=ctx, now_ms=NOW)
    assert v_comb.layers[0].bar_state == "COMBINED_ONLY" and v_comb.layers[1].bar_state == "COMBINED_ONLY"

    bad_ctx = copy.deepcopy(ctx)
    bad_ctx["card_id"] = "f" * 64
    v_mis = build_mtf_regime_view(card, market_context=bad_ctx, now_ms=NOW)
    assert v_mis.source_digest_mismatch is True and v_mis.alignment_state == "UNKNOWN"


# =============================================================================
# P2 #5: Feishu PATCH 14-Day Anchor-Age Guard & Fail-Closed Click Fallback
# =============================================================================

def test_feishu_patch_14d_anchor_age_guard_all_cases_and_fallback(private_state, interaction):  # noqa: F811
    assert NATIVE_CARD_UPDATE_VERIFICATION_STATUS == "NOT_VERIFIED"
    assert NATIVE_CARD_UPDATE_DEFAULT_ENABLED is False

    valid_card = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "body": {"elements": [{"tag": "markdown", "content": "patch age guard test"}]},
    }
    cfg_path, cfg_sha, cfg_enabled = _make_feishu_config(private_state, enable_patch=True)
    http_calls = []

    def fake_http(method, path, headers, body_bytes, timeout_s):
        http_calls.append((method, path))
        return 200, {"code": 0, "msg": "ok", "data": {}}

    now_ref = [NOW]
    lookup = card_update_anchor_created_ms_lookup(private_state)

    # Missing DB / missing anchor -> read-only lookup returns None without creating DB!
    assert lookup("om_missing_001") is None
    assert not (private_state / CARD_UPDATES_NAME).exists()

    transport = build_feishu_patch_transport(
        http_request=fake_http,
        token_provider=lambda c: "t-age-guard-token-1234",
        clock_ms=lambda: now_ref[0],
        original_created_ms_lookup=lookup,
    )
    key_missing = CardUpdateKey("om_missing_001", HOME_CHAT, "ep-1", "cand-1", "a" * 64, 2, "EXECUTABLE", "b" * 64)
    with pytest.raises(BridgeError, match="CARD_UPDATE_MESSAGE_AGE_UNKNOWN"):
        transport("om_missing_001", valid_card, key_missing, cfg_enabled)
    assert http_calls == []

    # Record anchor and control exact created_ms to test fresh, exact limit, expired, and unknown age.
    outbox = CardUpdateOutbox(private_state)
    anchor_msg = "om_anchored_age_01"
    anchor_key = CardUpdateKey(anchor_msg, HOME_CHAT, "ep-1", "cand-1", "a" * 64, 1, "EXECUTABLE", "c" * 64)
    outbox.record_initial_delivery(anchor_key)
    created_ms = outbox.anchor_created_ms(anchor_msg)
    assert created_ms is not None and lookup(anchor_msg) == created_ms

    key_v2 = CardUpdateKey(anchor_msg, HOME_CHAT, "ep-1", "cand-1", "a" * 64, 2, "EXECUTABLE", "d" * 64)

    # 1. Fresh (< 14 days) -> allowed!
    now_ref[0] = created_ms + 3_600_000
    assert transport(anchor_msg, valid_card, key_v2, cfg_enabled) == (200, {"code": 0, "msg": "ok", "data": {}})
    assert len(http_calls) == 1

    # 2. Exactly at 14-day limit (age == FEISHU_PATCH_MAX_AGE_MS) -> allowed!
    now_ref[0] = created_ms + FEISHU_PATCH_MAX_AGE_MS
    assert transport(anchor_msg, valid_card, key_v2, cfg_enabled) == (200, {"code": 0, "msg": "ok", "data": {}})
    assert len(http_calls) == 2

    # 3. Expired (1 ms past 14 days) -> rejected, ZERO HTTP!
    now_ref[0] = created_ms + FEISHU_PATCH_MAX_AGE_MS + 1
    with pytest.raises(BridgeError, match="CARD_UPDATE_MESSAGE_EXPIRED_14D"):
        transport(anchor_msg, valid_card, key_v2, cfg_enabled)
    assert len(http_calls) == 2

    # 4. Unknown / invalid / future age -> rejected fail-closed, ZERO HTTP!
    for bad_ts in (None, 0, -100, "not-an-int", created_ms + 5_000):
        t_bad = build_feishu_patch_transport(
            http_request=fake_http,
            token_provider=lambda c: "t-age-guard-token-1234",
            clock_ms=lambda: created_ms,
            original_created_ms_lookup=lambda _mid, v=bad_ts: v,
        )
        with pytest.raises(BridgeError, match="CARD_UPDATE_MESSAGE_AGE_UNKNOWN"):
            t_bad(anchor_msg, valid_card, key_v2, cfg_enabled)
    assert len(http_calls) == 2

    # 5. End-to-end Client05Interaction: expired anchor fails closed to signed click-to-view FALLBACK (never AMBIGUOUS!).
    card, context = _qualified_candidate()
    interaction.facade = SimpleNamespace(
        state=private_state,
        latest_cards=lambda symbol=None: [card] if symbol in (None, card["symbol"]) else [],
        card_detail=lambda cid: card,
        episode_history=lambda eid, *, limit: [card],
    )
    interaction.market_context = lambda card_id: context
    assessment, = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)
    interaction.watchlist.retain_details(card, assessment=assessment)

    fb_msg = "om_patch_expired_fb"
    fb_anchor = CardUpdateKey(
        fb_msg, HOME_CHAT, card["episode_id"], card.get("opportunity_id") or card["card_id"],
        card["evaluation_receipt"]["source_publication_sha256"], 1, "EXECUTABLE", "e" * 64,
    )
    outbox.record_initial_delivery(fb_anchor)
    # Lookup reports an expired anchor age (>14d before NOW) without mutating append-only DB!
    expired_http = []
    expired_transport = build_feishu_patch_transport(
        http_request=lambda *a: (expired_http.append(a), (200, {"code": 0}))[1],
        token_provider=lambda c: "t-expired-fallback-token",
        clock_ms=lambda: NOW,
        original_created_ms_lookup=lambda _mid: NOW - FEISHU_PATCH_MAX_AGE_MS - 1_000,
    )

    def generate(prompt, **kwargs):
        reply = _v3_fixture_reply(prompt, **kwargs)
        return replace(
            reply, input_tokens=300, output_tokens=400,
            reasoning_tokens=400 - reply.visible_output_tokens, total_tokens=700,
        )

    client = Client05Interaction(
        interaction, clock_ms=lambda: NOW,
        policy=EventAdvisoryPolicy(enabled=True, advisory_version="v2", max_hermes_session_tokens=2000),
        ledger=private_state / "reviews_fb.sqlite",
        v3_backend=generate,
        capture=lambda: _capture_with_card(card, context),
        authorized=lambda: True,
        enable_workspace=True,
        update_transport=expired_transport,
        update_config_path=cfg_path,
        update_config_sha256=cfg_sha,
    )
    origin = FeishuOrigin(SENDER, HOME_CHAT, fb_msg, NOW)
    fast_btn = _bind("candidate", card["card_id"], card["symbol"])("fast")
    queued = client.handle(origin, fast_btn, signing_key=SIGNING_KEY)
    assert "排队中" in _text(queued["card"]["data"])
    client.tick(signing_key=SIGNING_KEY)
    assert expired_http == []  # Zero PATCH sent!
    # Clicking original signed button serves verified card via click-to-view fallback!
    fallback_card = client.handle(origin, fast_btn, signing_key=SIGNING_KEY)["card"]["data"]
    assert "已完成 · 已核验" in _text(fallback_card)
    with sqlite3.connect(private_state / "reviews_fb.sqlite") as db:
        delivery_val = db.execute("SELECT delivery FROM workspace_reviews_v1").fetchone()[0]
    assert delivery_val == "FALLBACK"


# =============================================================================
# P2 #6: Browser Runner Preflight & Explicit BLOCKED Reporting
# =============================================================================

def test_browser_qa_runner_preflight_reports_blocked_when_missing(tmp_path):
    runner_path = Path(__file__).resolve().parents[2] / "tests/qa/verify_v6_browser.py"
    spec = importlib.util.spec_from_file_location("verify_v6_browser", runner_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    out_dir = tmp_path / "blocked_ev"
    rc = mod.main(["--evidence-dir", str(out_dir), "--engine", "cdp", "--chrome", str(tmp_path / "no-chrome")])
    assert rc == 2
    report = json.loads((out_dir / "BROWSER_QA_REPORT.json").read_text())
    assert report["status"] == "BLOCKED"
    assert report["layouts_checked"] == 0
    assert any("Chromium" in item for item in report["missing"])

    # Also verify runtime wheel pyproject.toml contains zero playwright/browser runtime dependencies.
    pyproject_text = (Path(__file__).resolve().parents[2] / "packages/quant_agent_bridge/pyproject.toml").read_text()
    assert "playwright" not in pyproject_text.lower()
    assert "puppeteer" not in pyproject_text.lower()
