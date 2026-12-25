"""Offline tests for PKG-INFRA20-ANDROID-PUSH-R3: UnifiedPush registry, ntfy routing, escalation, routes, and T1-T6."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.push.escalation import (
    ESCALATION_STATUS_REQUIRED,
    UNATTENDED_FALLBACK_POLICY,
    FileEscalationSink,
    escalation_summary,
    evaluate_missed_receipts,
    reconcile_on_relaunch,
)
from quant_api.push.notifier import Notification, PushNotifier, Severity
from quant_api.push.ntfy import NtfyPushAdapter
from quant_api.push.registry import (
    PushInstallationRegistry,
    endpoint_digest,
    redact_endpoint,
    validate_push_endpoint,
)
from quant_api.push.routes import build_push_router
from quant_api.terminal_store import TerminalStore

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = 1_766_275_200_000
TOPICS = {
    Severity.CRITICAL: "quant-critical-test",
    Severity.OPPORTUNITY: "quant-opp-test",
    Severity.INFO: "quant-info-test",
}


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://ntfy.public.example/up123",
        "https://user:pass@ntfy.private.ts.net/up123",
        "https://ntfy.private.ts.net/up123?token=leak",
        "https://ntfy.private.ts.net/up123#frag",
        "https://ntfy.private.ts.net/",
        "https://ntfy.private.ts.net/../etc/passwd",
        "ftp://ntfy.private.ts.net/up123",
        "https://ntfy.private.ts.net/up 123",
    ],
)
def test_registry_rejects_unsafe_endpoints(bad_url):
    with pytest.raises(ValueError):
        validate_push_endpoint(bad_url)


def test_registry_registration_rotation_redaction_and_unregister(tmp_path):
    store = TerminalStore(Config(tmp_path).terminal_db)
    reg = PushInstallationRegistry(store)

    ep1 = "https://ntfy.private.ts.net/up_secret_alpha_1111"
    ep2 = "http://127.0.0.1:8080/up_local_beta_2222"

    r1 = reg.register(
        installation_id="android-dev-1",
        distributor="io.heckel.ntfy",
        endpoint_url=ep1 + "/",
        now_ms=NOW,
    )
    assert r1["status"] == "REGISTERED"
    assert r1["active"] is True
    assert r1["rotated_from_sha256"] is None
    assert r1["endpoint_sha256"] == endpoint_digest(ep1)
    assert r1["endpoint_redacted"] == redact_endpoint(ep1)
    assert "up_secret_alpha_" not in r1["endpoint_redacted"]
    assert "endpoint_url" not in r1

    # Atomic endpoint rotation preserves previous digest
    r2 = reg.register(
        installation_id="android-dev-1",
        distributor="io.heckel.ntfy",
        endpoint_url=ep2,
        now_ms=NOW + 5000,
    )
    assert r2["status"] == "ROTATED"
    assert r2["active"] is True
    assert r2["rotated_from_sha256"] == r1["endpoint_sha256"]
    assert r2["endpoint_sha256"] == endpoint_digest(ep2)

    active = reg.list_active_endpoints()
    assert len(active) == 1
    assert active[0].endpoint_url == ep2

    # Record receipt timestamp monotonically
    assert reg.record_receipt_activity("android-dev-1", NOW + 9000) is True
    assert reg.record_receipt_activity("android-dev-1", NOW + 6000) is True
    fetched = reg.get_installation("android-dev-1")
    assert fetched is not None and fetched["last_receipt_ms"] == NOW + 9000

    # Unregister clears active flag
    unreg = reg.unregister("android-dev-1", NOW + 12000)
    assert unreg is not None and unreg["active"] is False and unreg["status"] == "UNREGISTERED"
    assert reg.list_active_endpoints() == []


def test_ntfy_routes_to_active_installations_respects_same_origin_auth_and_rotation(tmp_path):
    store = TerminalStore(Config(tmp_path).terminal_db)
    reg = PushInstallationRegistry(store)
    ep_same = "https://ntfy.private.ts.net/up_same_origin_01"
    ep_other = "https://up.other-private.ts.net/up_cross_origin_02"
    reg.register(
        installation_id="inst-same",
        distributor="io.heckel.ntfy",
        endpoint_url=ep_same,
        now_ms=NOW,
    )
    reg.register(
        installation_id="inst-other",
        distributor="org.unifiedpush.other",
        endpoint_url=ep_other,
        now_ms=NOW + 1,
    )

    seen_requests: list[tuple[str, str | None, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        auth = req.headers.get("authorization")
        body = req.content.decode("utf-8")
        seen_requests.append((url, auth, body))
        parsed = urlsplit(url)
        if parsed.path in ("", "/"):
            topic = json.loads(body)["topic"]
            return httpx.Response(200, json={"event": "message", "topic": topic, "id": "ack-topic"})
        topic = parsed.path.rstrip("/").rsplit("/", 1)[-1]
        return httpx.Response(200, json={"event": "message", "topic": topic, "id": f"ack-{topic}"})

    adapter = NtfyPushAdapter(
        "https://ntfy.private.ts.net",
        TOPICS,
        "ntfy-bearer-secret",
        transport=httpx.MockTransport(handler),
        registry=reg,
    )
    notifier = PushNotifier(store, adapter, lambda: NOW + 100)
    notif = Notification(
        Severity.CRITICAL,
        "crit-route-1",
        1,
        NOW + 60_000,
        "GUARDIAN_MISSING_STOP",
    )
    assert notifier.notify(notif) == "PROVIDER_ACK"
    assert adapter.last_delivery_report is not None
    assert adapter.last_delivery_report["installation_count"] == 2
    assert adapter.last_delivery_report["installation_acked_count"] == 2

    # Same-origin endpoint receives Bearer token; cross-origin endpoint does NOT receive ntfy secret
    same_req = next(r for r in seen_requests if r[0] == ep_same)
    other_req = next(r for r in seen_requests if r[0] == ep_other)
    assert same_req[1] == "Bearer ntfy-bearer-secret"
    assert other_req[1] is None
    assert "key=crit-route-1 rev=1" in same_req[2]

    # If ALL registered installation endpoints fail, adapter MUST NOT fabricate PROVIDER_ACK
    def fail_endpoints(req: httpx.Request) -> httpx.Response:
        parsed = urlsplit(str(req.url))
        if parsed.path in ("", "/"):
            topic = json.loads(req.content.decode("utf-8"))["topic"]
            return httpx.Response(200, json={"event": "message", "topic": topic, "id": "ack-topic"})
        return httpx.Response(503)

    failing_adapter = NtfyPushAdapter(
        "https://ntfy.private.ts.net",
        TOPICS,
        "ntfy-bearer-secret",
        transport=httpx.MockTransport(fail_endpoints),
        registry=reg,
    )
    notif2 = Notification(Severity.CRITICAL, "crit-route-fail", 1, NOW + 60_000, "KILL_SWITCH")
    assert PushNotifier(store, failing_adapter, lambda: NOW + 200).notify(notif2) == "ATTEMPTED"
    assert store.receipts("crit-route-fail", 1) == ("ATTEMPTED",)


def test_android15_stopped_state_escalation_bounded_and_relaunch_reconciliation(tmp_path):
    store = TerminalStore(Config(tmp_path).terminal_db)
    clock = [NOW]

    def ok_handler(req: httpx.Request) -> httpx.Response:
        topic = json.loads(req.content.decode("utf-8"))["topic"]
        return httpx.Response(200, json={"event": "message", "topic": topic, "id": "ack-1"})

    adapter = NtfyPushAdapter(
        "https://ntfy.private.ts.net",
        TOPICS,
        "token-1",
        transport=httpx.MockTransport(ok_handler),
    )
    notifier = PushNotifier(store, adapter, lambda: clock[0])

    crit = Notification(Severity.CRITICAL, "crit-stop-1", 1, NOW + 600_000, "GUARDIAN_MISSING_STOP")
    opp = Notification(
        Severity.OPPORTUNITY,
        "opp-stop-1",
        1,
        NOW + 300_000,
        "OPPORTUNITY",
        episode_id="ep-stop-01",
        symbol="ETHUSDT",
        direction="SHORT",
    )
    assert notifier.notify(crit) == "PROVIDER_ACK"
    assert notifier.notify(opp) == "PROVIDER_ACK"

    # Before SLA (30s < 60s): zero escalations
    clock[0] = NOW + 30_000
    pre = evaluate_missed_receipts(store, clock[0], critical_receipt_sla_sec=60)
    assert pre["missed_receipt_count"] == 0

    # After SLA (65s >= 60s): both CRITICAL and OPPORTUNITY escalate, bounded by max_escalations=2
    sink_file = tmp_path / "escalations.jsonl"
    sink = FileEscalationSink(sink_file)
    clock[0] = NOW + 65_000
    for expected_emitted in (2, 2, 0):
        res = evaluate_missed_receipts(
            store,
            clock[0],
            critical_receipt_sla_sec=60,
            escalation_sink=sink,
            max_escalations_per_item=2,
        )
        assert res["missed_receipt_count"] == 2
        assert res["critical_missed_count"] == 1
        assert res["opportunity_manual_review_count"] == 1
        assert res["escalations_emitted"] == expected_emitted
        assert all(i["status"] == ESCALATION_STATUS_REQUIRED for i in res["items"])
        assert all(i["unattended_policy"] == UNATTENDED_FALLBACK_POLICY for i in res["items"])
        clock[0] += 60_000

    lines = [json.loads(ln) for ln in sink_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 4  # 2 notifications x 2 bounded attempts

    # Read-only summary reflects missed alerts without mutating DB
    summary = escalation_summary(store, clock[0], critical_receipt_sla_sec=60)
    assert summary["missed_receipt_count"] == 2

    # User relaunches app after Android 15 force-stop: reconcile returns missed alerts truthfully
    rec = reconcile_on_relaunch(store, "android-stop-1", clock[0])
    assert rec["fabricated_device_receipt"] is False
    assert rec["pending_count"] == 2
    assert store.receipts("crit-stop-1", 1) == ("ATTEMPTED", "PROVIDER_ACK")
    assert store.receipts("opp-stop-1", 1) == ("ATTEMPTED", "PROVIDER_ACK")

    # Genuine HUMAN_ACTION resolves escalations without fabricating DEVICE_RECEIPT
    notifier.receipt("crit-stop-1", 1, "HUMAN_ACTION", "owner-ui-ack-1")
    notifier.receipt("opp-stop-1", 1, "HUMAN_ACTION", "owner-ui-ack-2")
    after = evaluate_missed_receipts(store, clock[0] + 1000, critical_receipt_sla_sec=60)
    assert after["missed_receipt_count"] == 0
    assert after["resolved_count"] == 2
    assert store.receipts("crit-stop-1", 1) == ("ATTEMPTED", "PROVIDER_ACK", "HUMAN_ACTION")


def test_push_router_endpoints_and_auth_boundaries(tmp_path):
    async def _run():
        config = Config(tmp_path, api_token="owner-secret-token")
        app = create_app(config, now=lambda: NOW)
        app.include_router(
            build_push_router(config, app.state.store, app.state.notifier, app.state.now)
        )
        headers = {"Authorization": "Bearer owner-secret-token"}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as cli:
            # Unauthenticated & query-token attempts must fail with 401
            assert (await cli.get("/v1/push/installations")).status_code == 401
            assert (
                await cli.get("/v1/push/installations?token=owner-secret-token")
            ).status_code == 401

            # Reject public HTTP endpoint
            bad = await cli.post(
                "/v1/push/installations/register",
                headers=headers,
                json={
                    "installation_id": "inst-1",
                    "distributor": "io.heckel.ntfy",
                    "endpoint_url": "http://public.example.com/up1",
                },
            )
            assert bad.status_code == 422

            # Register valid private HTTPS endpoint
            ok = await cli.post(
                "/v1/push/installations/register",
                headers=headers,
                json={
                    "installation_id": "inst-1",
                    "distributor": "io.heckel.ntfy",
                    "endpoint_url": "https://ntfy.private.ts.net/up_token_9999",
                },
            )
            assert ok.status_code == 200
            body = ok.json()
            assert body["installation"]["status"] == "REGISTERED"
            assert "up_token_9999" not in json.dumps(body)

            listed = await cli.get("/v1/push/installations", headers=headers)
            assert listed.status_code == 200
            assert listed.json()["active_count"] == 1
            assert "up_token_9999" not in listed.text

            reconciled = await cli.post(
                "/v1/push/reconcile",
                headers=headers,
                json={"installation_id": "inst-1"},
            )
            assert reconciled.status_code == 200
            assert reconciled.json()["fabricated_device_receipt"] is False

            deleted = await cli.delete("/v1/push/installations/inst-1", headers=headers)
            assert deleted.status_code == 200
            assert deleted.json()["unregistered"] is True

    asyncio.run(_run())


def test_offline_t1_t6_qualification_script_passes():
    script = REPO_ROOT / "scripts/ops/qualify_android_push_t1_t6.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--offline-check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    report = json.loads(proc.stdout)
    assert report["all_offline_checks_passed"] is True
    assert report["live_device_qualified"] is False
    assert report["adb_broadcast_qualifies_ntfy"] is False
    assert set(report["scenarios"]) == {
        "T1_registration_and_authenticated_delivery",
        "T2_endpoint_rotation_isolation",
        "T3_duplicate_suppression_and_idempotency",
        "T4_process_death_background_wake",
        "T5_android15_force_stop_escalation",
        "T6_relaunch_reconciliation_and_unregister",
    }


def test_android_native_mirror_in_sync_and_zero_firebase():
    android_src = REPO_ROOT / "apps/terminal/android/app/src/main/java/com/quant/terminal"
    mirror_dir = REPO_ROOT / "apps/terminal/android-native"
    kt_files = sorted(p.name for p in android_src.glob("*.kt"))
    mirror_kt = sorted(p.name for p in mirror_dir.glob("*.kt"))
    assert kt_files == mirror_kt
    assert set(kt_files) >= {
        "QuantNtfyParser.kt",
        "QuantReceiptWorker.kt",
        "QuantRegistrationSyncWorker.kt",
        "QuantUnifiedPushPlugin.kt",
        "QuantUnifiedPushReceiver.kt",
        "QuantUnifiedPushState.kt",
    }
    for name in kt_files:
        assert (android_src / name).read_bytes() == (mirror_dir / name).read_bytes(), name

    manifest = (REPO_ROOT / "apps/terminal/android/app/src/main/AndroidManifest.xml").read_text(
        encoding="utf-8"
    )
    for action in (
        "org.unifiedpush.android.connector.NEW_ENDPOINT",
        "org.unifiedpush.android.connector.UNREGISTERED",
        "org.unifiedpush.android.connector.REGISTRATION_FAILED",
        "org.unifiedpush.android.connector.MESSAGE",
        "org.unifiedpush.android.distributor.REGISTER",
    ):
        assert action in manifest
    build_gradle = (REPO_ROOT / "apps/terminal/android/app/build.gradle").read_text(
        encoding="utf-8"
    )
    for forbidden in ("firebase", "com.google.gms", "play-services"):
        assert forbidden not in manifest.lower()
        assert forbidden not in build_gradle.lower()

    receiver_src = (android_src / "QuantUnifiedPushReceiver.kt").read_text(encoding="utf-8")
    assert "expectedToken != null && !QuantUnifiedPushState.tokenMatches" not in receiver_src
    assert receiver_src.count("expectedToken == null || !QuantUnifiedPushState.tokenMatches") == 3

    for worker_name in ("QuantRegistrationSyncWorker.kt", "QuantReceiptWorker.kt"):
        worker_src = (android_src / worker_name).read_text(encoding="utf-8")
        assert "QuantUnifiedPushState.validateApiBaseUrl(" in worker_src
        assert "QuantUnifiedPushState.validateEndpointUrl(" in worker_src


def test_app_mounts_push_router_and_cross_process_burnin_routes_to_registered_endpoint(
    tmp_path: Path,
):
    from quant_api.auth import PROXY_FORWARDING_HEADERS
    from quant_api.push.ntfy import resolve_cli_push_adapter

    assert "tailscale-user-profile-pic" in PROXY_FORWARDING_HEADERS

    api_cfg = Config(
        tmp_path,
        api_token="stage-a-owner-token",
        require_auth=True,
    )
    cfg = Config(
        tmp_path,
        ntfy_base_url="http://127.0.0.1:9000",
        ntfy_topics=(
            ("CRITICAL", "quant-critical-test"),
            ("OPPORTUNITY", "quant-opp-test"),
            ("INFO", "quant-info-test"),
        ),
    )
    app = create_app(api_cfg, now=lambda: NOW)

    async def _exercise_api():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as cli:
            unauth = await cli.get(
                "/v1/push/installations",
                headers={"Tailscale-User-Profile-Pic": "https://tailscale.example/avatar.png"},
            )
            assert unauth.status_code == 401

            headers = {"Authorization": "Bearer stage-a-owner-token"}
            reg = await cli.post(
                "/v1/push/installations/register",
                headers=headers,
                json={
                    "installation_id": "android-cross-proc-01",
                    "distributor": "io.heckel.ntfy",
                    "endpoint_url": "http://127.0.0.1:9000/up_cross_proc_01",
                },
            )
            assert reg.status_code == 200
            assert reg.json()["installation"]["active"] is True

    asyncio.run(_exercise_api())

    seen_requests: list[tuple[str, str | None]] = []

    def _ntfy_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), request.headers.get("authorization")))
        path = urlsplit(str(request.url)).path.rstrip("/")
        topic = path.rsplit("/", 1)[-1] if path else json.loads(request.content)["topic"]
        return httpx.Response(200, json={"id": f"ack-{topic}", "event": "message", "topic": topic})

    burnin_store = TerminalStore(cfg.terminal_db)
    adapter = resolve_cli_push_adapter(
        cfg,
        environ={"QUANT_NTFY_TOKEN": "ntfy-secret-token"},
        transport=httpx.MockTransport(_ntfy_handler),
        store=burnin_store,
    )
    notifier = PushNotifier(burnin_store, adapter, lambda: NOW + 1_000)
    outcome = notifier.notify(
        Notification(
            Severity.OPPORTUNITY,
            "opp-cross-proc-1",
            1,
            NOW + 300_000,
            "OPPORTUNITY",
            "ep-cross-1",
            "BTCUSDT",
            "LONG",
        )
    )
    assert outcome == "PROVIDER_ACK"
    urls = [u for u, _ in seen_requests]
    assert "http://127.0.0.1:9000/up_cross_proc_01" in urls
    assert adapter.last_delivery_report is not None
    assert adapter.last_delivery_report["installation_acked_count"] == 1


def test_burnin_runner_poll_triggers_missed_receipt_escalation_and_reconciles(tmp_path: Path):
    from quant_api.pilot1_feed import STEP, BurnInRunner

    from quant_transport.clock import Sample, VenueTime

    cfg = Config(tmp_path, trade_mode="SIMULATION")
    store = TerminalStore(cfg.terminal_db)
    current_ms = [NOW]
    emitted: list[dict] = []

    class _AckAdapter:
        def send(self, _notification):
            return "prov-ack-1"

    notifier = PushNotifier(store, _AckAdapter(), lambda: current_ms[0])
    assert (
        notifier.notify(
            Notification(
                Severity.CRITICAL,
                "crit-stopped-1",
                1,
                NOW + 120_000,
                "PILOT_FEED_GAP",
            )
        )
        == "PROVIDER_ACK"
    )

    slot = (NOW // STEP) * STEP

    class _StubFeed:
        def clock(self):
            return current_ms[0]

        def sync_venue_time(self):
            t = current_ms[0]
            return VenueTime(Sample(t, t), t, t)

        def venue_clock_telemetry(self, _vt=None):
            return (0, 0)

    class _StubPilot:
        last_ms = slot

    class _StubWorker:
        pilot = _StubPilot()

        def poll_terminal_commands(self, _store):
            return []

    class _StubRuntime:
        config = cfg
        worker = _StubWorker()

    runner = BurnInRunner(
        _StubFeed(),
        _StubRuntime(),
        notifier,
        poll_buffer_sec=0,
        critical_receipt_sla_sec=60,
        escalation_sink=lambda ev: (emitted.append(ev) or True),
    )

    current_ms[0] = slot + 65_000
    runner.poll()

    assert len(emitted) == 1
    assert emitted[0]["dedupe_key"] == "crit-stopped-1"
    assert emitted[0]["event_type"] == ESCALATION_STATUS_REQUIRED

    app = create_app(cfg, now=lambda: current_ms[0])

    async def _check_reconcile():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as cli:
            rec = await cli.post(
                "/v1/push/reconcile",
                json={"installation_id": "android-cross-proc-01"},
            )
            assert rec.status_code == 200
            body = rec.json()
            assert body["fabricated_device_receipt"] is False
            assert body["pending_count"] == 1
            assert body["critical_pending_count"] == 1
            assert body["pending_notifications"][0]["dedupe_key"] == "crit-stopped-1"

    asyncio.run(_check_reconcile())
