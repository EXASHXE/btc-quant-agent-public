#!/usr/bin/env python3
"""Offline & target-device T1-T6 qualification harness for QUANT Android UnifiedPush/ntfy delivery.

IMPORTANT QUALIFICATION BOUNDARY:
- ``--offline-check`` runs a 100% offline synthetic T1-T6 simulation using an in-process FastAPI
  server (``create_app`` + ``build_push_router``), ``TerminalStore``, and ``httpx.MockTransport``
  simulating an authenticated private ``ntfy`` server. Zero external network traffic is generated.
- Injected ``adb shell am broadcast`` CANNOT qualify real ``ntfy`` delivery on physical hardware.
  Live target-device qualification requires real self-hosted ``ntfy`` + an installed UnifiedPush
  distributor (e.g., ``io.heckel.ntfy``) on Android 15 following ``T1_T6_RUNBOOK.md``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _rel in (
    "apps/quant_api/src",
    "packages/quant_core/src",
    "packages/quant_transport/src",
    "packages/quant_runtime/src",
):
    _src = str(_REPO_ROOT / _rel)
    if _src not in sys.path:
        sys.path.insert(0, _src)

import httpx
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.push.escalation import (
    ESCALATION_STATUS_REQUIRED,
    UNATTENDED_FALLBACK_POLICY,
    evaluate_missed_receipts,
)
from quant_api.push.notifier import Notification, Severity
from quant_api.push.ntfy import NtfyPushAdapter
from quant_api.push.registry import PushInstallationRegistry
from quant_api.push.routes import build_push_router

BASE_NOW_MS = 1_766_275_200_000  # 2025-12-21T00:00:00Z synthetic clock
TOPICS = {
    Severity.CRITICAL: "quant-critical-qual",
    Severity.OPPORTUNITY: "quant-opp-qual",
    Severity.INFO: "quant-info-qual",
}


class _SyntheticClock:
    def __init__(self, start_ms: int):
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance_sec(self, seconds: int) -> int:
        self.now_ms += seconds * 1000
        return self.now_ms


async def _run_offline_t1_t6_async(critical_receipt_sla_sec: int = 60) -> dict[str, Any]:
    clock = _SyntheticClock(BASE_NOW_MS)
    ntfy_posts: list[dict[str, Any]] = []
    escalation_events: list[dict[str, Any]] = []
    expected_token = "synthetic-ntfy-qual-token"
    api_token = "synthetic-api-qual-token"
    auth_headers = {"Authorization": f"Bearer {api_token}"}

    def mock_ntfy_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {expected_token}", (
            "Missing or invalid Bearer token on ntfy publish"
        )
        url_str = str(request.url)
        parsed = urlsplit(url_str)
        if parsed.path in ("", "/"):
            body = json.loads(request.content.decode("utf-8"))
            topic = body["topic"]
            msg_id = f"ntfy-topic-{len(ntfy_posts) + 1}"
            ntfy_posts.append(
                {
                    "kind": "topic",
                    "url": url_str,
                    "topic": topic,
                    "message": body["message"],
                    "id": msg_id,
                }
            )
            return httpx.Response(200, json={"event": "message", "topic": topic, "id": msg_id})

        topic = parsed.path.rstrip("/").rsplit("/", 1)[-1]
        msg_id = f"ntfy-up-{len(ntfy_posts) + 1}"
        ntfy_posts.append(
            {
                "kind": "installation_endpoint",
                "url": url_str,
                "topic": topic,
                "message": request.content.decode("utf-8"),
                "priority": request.headers.get("priority"),
                "id": msg_id,
            }
        )
        return httpx.Response(200, json={"event": "message", "topic": topic, "id": msg_id})

    with tempfile.TemporaryDirectory(prefix="quant-push-qual-") as tmpdir:
        config = Config(
            Path(tmpdir),
            api_token=api_token,
            ntfy_base_url="https://ntfy.private.ts.net",
            ntfy_topics=(
                ("CRITICAL", TOPICS[Severity.CRITICAL]),
                ("OPPORTUNITY", TOPICS[Severity.OPPORTUNITY]),
                ("INFO", TOPICS[Severity.INFO]),
            ),
        )
        adapter = NtfyPushAdapter(
            "https://ntfy.private.ts.net",
            TOPICS,
            expected_token,
            transport=httpx.MockTransport(mock_ntfy_handler),
        )
        app = create_app(config, now=clock, push_adapter=adapter)
        registry = PushInstallationRegistry(app.state.store)
        app.include_router(
            build_push_router(
                config,
                app.state.store,
                app.state.notifier,
                app.state.now,
                critical_receipt_sla_sec=critical_receipt_sla_sec,
                registry=registry,
            )
        )

        scenarios: dict[str, dict[str, Any]] = {}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as cli:
            # T1: Registration + Authenticated Installation Delivery + Authentic DEVICE_RECEIPT
            ep1 = "https://ntfy.private.ts.net/up_inst_alpha_0001"
            r_unauth = await cli.get("/v1/push/installations")
            assert r_unauth.status_code == 401
            r_reg1 = await cli.post(
                "/v1/push/installations/register",
                headers=auth_headers,
                json={
                    "installation_id": "android-qual-01",
                    "distributor": "io.heckel.ntfy",
                    "endpoint_url": ep1,
                },
            )
            assert r_reg1.status_code == 200, r_reg1.text
            reg1_body = r_reg1.json()["installation"]
            assert reg1_body["status"] == "REGISTERED"
            assert "up_inst_alpha_" not in reg1_body["endpoint_redacted"]

            n1 = Notification(
                Severity.CRITICAL,
                "qual-t1-crit",
                1,
                clock() + 300_000,
                "GUARDIAN_MISSING_STOP",
            )
            assert app.state.notifier.notify(n1) == "PROVIDER_ACK"
            up_posts_t1 = [p for p in ntfy_posts if p["kind"] == "installation_endpoint"]
            assert len(up_posts_t1) == 1 and up_posts_t1[0]["url"] == ep1

            clock.advance_sec(2)
            r_rcpt1 = await cli.post(
                "/v1/notifications/receipt",
                headers=auth_headers,
                json={
                    "dedupe_key": "qual-t1-crit",
                    "revision": 1,
                    "state": "DEVICE_RECEIPT",
                    "evidence_id": f"up-{up_posts_t1[0]['id']}",
                },
            )
            assert r_rcpt1.status_code == 200
            assert r_rcpt1.json()["receipts"] == ["ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT"]
            scenarios["T1_registration_and_authenticated_delivery"] = {
                "passed": True,
                "endpoint_sha256": reg1_body["endpoint_sha256"],
                "receipts": r_rcpt1.json()["receipts"],
            }

            # T2: Endpoint Rotation & Stale-Endpoint Isolation
            clock.advance_sec(5)
            ep2 = "https://ntfy.private.ts.net/up_inst_beta_0002"
            r_reg2 = await cli.post(
                "/v1/push/installations/register",
                headers=auth_headers,
                json={
                    "installation_id": "android-qual-01",
                    "distributor": "io.heckel.ntfy",
                    "endpoint_url": ep2,
                },
            )
            assert r_reg2.status_code == 200
            reg2_body = r_reg2.json()["installation"]
            assert reg2_body["status"] == "ROTATED"
            assert reg2_body["rotated_from_sha256"] == reg1_body["endpoint_sha256"]

            before_t2 = len(ntfy_posts)
            n2 = Notification(
                Severity.CRITICAL,
                "qual-t2-rotated",
                1,
                clock() + 300_000,
                "KILL_SWITCH",
            )
            assert app.state.notifier.notify(n2) == "PROVIDER_ACK"
            new_up_posts = [
                p for p in ntfy_posts[before_t2:] if p["kind"] == "installation_endpoint"
            ]
            assert len(new_up_posts) == 1 and new_up_posts[0]["url"] == ep2
            clock.advance_sec(1)
            r_rcpt2 = await cli.post(
                "/v1/notifications/receipt",
                headers=auth_headers,
                json={
                    "dedupe_key": "qual-t2-rotated",
                    "revision": 1,
                    "state": "DEVICE_RECEIPT",
                    "evidence_id": f"up-{new_up_posts[0]['id']}",
                },
            )
            assert r_rcpt2.status_code == 200
            scenarios["T2_endpoint_rotation_isolation"] = {
                "passed": True,
                "rotated_from_sha256": reg2_body["rotated_from_sha256"],
                "active_sha256": reg2_body["endpoint_sha256"],
            }

            # T3: Duplicate Suppression & Truthful Direct Human Action
            assert app.state.notifier.notify(n2) == "DEDUPLICATED"
            r_dup_same = await cli.post(
                "/v1/notifications/receipt",
                headers=auth_headers,
                json={
                    "dedupe_key": "qual-t2-rotated",
                    "revision": 1,
                    "state": "DEVICE_RECEIPT",
                    "evidence_id": f"up-{new_up_posts[0]['id']}",
                },
            )
            assert r_dup_same.status_code == 200
            r_dup_conflict = await cli.post(
                "/v1/notifications/receipt",
                headers=auth_headers,
                json={
                    "dedupe_key": "qual-t2-rotated",
                    "revision": 1,
                    "state": "DEVICE_RECEIPT",
                    "evidence_id": "forged-conflicting-id",
                },
            )
            assert r_dup_conflict.status_code == 409
            scenarios["T3_duplicate_suppression_and_idempotency"] = {
                "passed": True,
                "duplicate_notify_result": "DEDUPLICATED",
                "conflict_status_code": r_dup_conflict.status_code,
            }

            # T4: App Process Death (NOT force-stopped): receiver wakes & posts receipt within SLA
            clock.advance_sec(5)
            n4 = Notification(
                Severity.CRITICAL,
                "qual-t4-process-death",
                1,
                clock() + 300_000,
                "LIQUIDATION_BUFFER",
            )
            assert app.state.notifier.notify(n4) == "PROVIDER_ACK"
            clock.advance_sec(5)
            r_rcpt4 = await cli.post(
                "/v1/notifications/receipt",
                headers=auth_headers,
                json={
                    "dedupe_key": "qual-t4-process-death",
                    "revision": 1,
                    "state": "DEVICE_RECEIPT",
                    "evidence_id": "up-bg-wake-t4",
                },
            )
            assert r_rcpt4.status_code == 200
            eval_t4 = evaluate_missed_receipts(
                app.state.store,
                clock(),
                critical_receipt_sla_sec=critical_receipt_sla_sec,
                escalation_sink=lambda ev: escalation_events.append(ev) or True,
            )
            assert eval_t4["missed_receipt_count"] == 0
            scenarios["T4_process_death_background_wake"] = {
                "passed": True,
                "escalations_triggered": eval_t4["escalations_emitted"],
                "distinction": "PROCESS_DEATH_ALLOWS_UNIFIEDPUSH_WAKE",
            }

            # T5: Android 15 Force-Stop (OS blocks ALL broadcasts -> Missed-Receipt Escalation)
            clock.advance_sec(10)
            n5_crit = Notification(
                Severity.CRITICAL,
                "qual-t5-stopped-crit",
                1,
                clock() + 600_000,
                "RECONCILE_REQUIRED",
            )
            n5_opp = Notification(
                Severity.OPPORTUNITY,
                "qual-t5-stopped-opp",
                1,
                clock() + 600_000,
                "OPPORTUNITY",
                episode_id="ep-qual-t5-01",
                symbol="BTCUSDT",
                direction="LONG",
            )
            assert app.state.notifier.notify(n5_crit) == "PROVIDER_ACK"
            assert app.state.notifier.notify(n5_opp) == "PROVIDER_ACK"
            # No DEVICE_RECEIPT arrives because Android 15 force-stop blocks broadcasts until relaunch.
            clock.advance_sec(critical_receipt_sla_sec + 5)
            eval_t5 = evaluate_missed_receipts(
                app.state.store,
                clock(),
                critical_receipt_sla_sec=critical_receipt_sla_sec,
                escalation_sink=lambda ev: escalation_events.append(ev) or True,
            )
            assert eval_t5["critical_missed_count"] == 1
            assert eval_t5["opportunity_manual_review_count"] == 1
            assert eval_t5["escalations_emitted"] == 2
            assert all(i["status"] == ESCALATION_STATUS_REQUIRED for i in eval_t5["items"])
            assert all(
                i["unattended_policy"] == UNATTENDED_FALLBACK_POLICY for i in eval_t5["items"]
            )
            scenarios["T5_android15_force_stop_escalation"] = {
                "passed": True,
                "status": ESCALATION_STATUS_REQUIRED,
                "escalations_emitted": eval_t5["escalations_emitted"],
                "unattended_opportunity_policy": UNATTENDED_FALLBACK_POLICY,
                "distinction": "ANDROID_15_FORCE_STOP_BLOCKS_BROADCASTS_UNTIL_RELAUNCH",
            }

            # T6: Post-Force-Stop User Relaunch Reconciliation + Truthful HUMAN_ACTION + Unregister
            clock.advance_sec(15)
            r_reconcile = await cli.post(
                "/v1/push/reconcile",
                headers=auth_headers,
                json={"installation_id": "android-qual-01", "include_expired": False},
            )
            assert r_reconcile.status_code == 200
            rec_body = r_reconcile.json()
            assert rec_body["fabricated_device_receipt"] is False
            assert rec_body["pending_count"] == 2
            assert rec_body["critical_pending_count"] == 1
            assert rec_body["opportunity_manual_review_count"] == 1
            # Verify DEVICE_RECEIPT was NOT fabricated by reconcile
            assert app.state.store.receipts("qual-t5-stopped-crit", 1) == (
                "ATTEMPTED",
                "PROVIDER_ACK",
            )
            # Owner genuinely acknowledges missed alerts in UI -> HUMAN_ACTION clears escalation
            for key in ("qual-t5-stopped-crit", "qual-t5-stopped-opp"):
                r_ack = await cli.post(
                    "/v1/notifications/receipt",
                    headers=auth_headers,
                    json={
                        "dedupe_key": key,
                        "revision": 1,
                        "state": "HUMAN_ACTION",
                        "evidence_id": f"ui-relaunch-ack-{key}",
                    },
                )
                assert r_ack.status_code == 200
            eval_after = evaluate_missed_receipts(
                app.state.store,
                clock(),
                critical_receipt_sla_sec=critical_receipt_sla_sec,
            )
            assert eval_after["missed_receipt_count"] == 0
            assert eval_after["resolved_count"] == 2

            r_unreg = await cli.delete(
                "/v1/push/installations/android-qual-01",
                headers=auth_headers,
            )
            assert r_unreg.status_code == 200
            assert r_unreg.json()["unregistered"] is True
            assert r_unreg.json()["installation"]["status"] == "UNREGISTERED"
            scenarios["T6_relaunch_reconciliation_and_unregister"] = {
                "passed": True,
                "pending_surfaced_on_relaunch": rec_body["pending_count"],
                "fabricated_device_receipt": rec_body["fabricated_device_receipt"],
                "resolved_after_human_action": eval_after["resolved_count"],
                "unregistered": True,
            }

    return {
        "mode": "OFFLINE_SYNTHETIC_QUALIFICATION",
        "live_device_qualified": False,
        "adb_broadcast_qualifies_ntfy": False,
        "critical_receipt_sla_sec": critical_receipt_sla_sec,
        "all_offline_checks_passed": all(s["passed"] for s in scenarios.values()),
        "ntfy_mock_posts": len(ntfy_posts),
        "escalation_events_emitted": len(escalation_events),
        "scenarios": scenarios,
    }


def run_offline_t1_t6(critical_receipt_sla_sec: int = 60) -> dict[str, Any]:
    return asyncio.run(_run_offline_t1_t6_async(critical_receipt_sla_sec=critical_receipt_sla_sec))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="QUANT Android UnifiedPush/ntfy T1-T6 qualification harness"
    )
    parser.add_argument(
        "--offline-check",
        action="store_true",
        help="Run 100%% offline synthetic T1-T6 qualification suite (zero external traffic)",
    )
    parser.add_argument("--critical-receipt-sla-sec", type=int, default=60)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    if not args.offline_check:
        parser.error("Pass --offline-check for offline synthetic qualification (see T1_T6_RUNBOOK.md for physical Android 15 execution).")

    report = run_offline_t1_t6(critical_receipt_sla_sec=args.critical_receipt_sla_sec)
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["all_offline_checks_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
