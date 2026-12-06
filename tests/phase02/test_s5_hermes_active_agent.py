"""Pinned native Runs and dual-card effects, using only isolated fixtures."""

import importlib.util
import json
import sqlite3
import subprocess
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from quant_agent_bridge import feishu_sender, hermes_runs_client
from quant_agent_bridge.analysis_card import (
    VOCABULARY,
    AnalysisCardError,
    make_artifact,
    observation,
    read_analysis,
    render_analysis,
)
from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.feishu_card import render_card
from quant_agent_bridge.hermes_runs_client import (
    CREDENTIAL_NAME,
    DECLARED_SESSION,
    FEISHU_CREDENTIAL_NAME,
    HermesRunsClient,
    RunsError,
    normalized_telemetry,
    scoped_credential,
)
from quant_agent_bridge.proactive_analysis import AnalysisApproval, AnalysisQueue, drive_native_once
from quant_core.cli import private_state as make_private
from quant_core.model import digest, encode
from quant_core.radar_runtime import radar_state_path

DAY = 1_735_689_600_000
PIN = "c" * 64
RUN = "run_" + "d" * 32
DEST = "fixture-room"
TOKEN = "mock-quant-native-credential"
VALID_OUTPUT = {key: [options[0]] for key, options in VOCABULARY.items()}
REPO = Path(__file__).resolve().parents[2]


def plan(tick, *, card=None, summary=False):
    stamp = tick + 1_000 if card is None else card["evaluated_ms"]
    source_sha = (card or {}).get("evaluation_receipt", {}).get("source_publication_sha256", "b" * 64)
    return {
        "tick_ms": tick,
        "facts": [{
            "symbol": "BTCUSDT", "card_id": (card or {}).get("card_id", "a" * 64), "episode_id": None,
            "card_sha": digest(card) if card is not None else "e" * 64,
            "state": "NO_SETUP" if summary else "EXECUTABLE", "cutoff_ms": stamp - 100, "as_of_ms": stamp,
            "publication_sha": source_sha, "source_sha": None, "context_sha": None,
            "context_status": "CONTEXT_ABSENT", "blockers": [], "missing_features": {"flow": "UNKNOWN"},
        }],
        "events": [{"id": sha256(str(tick).encode()).hexdigest(),
                    "code": "FOUR_HOUR_SUMMARY" if summary else "FIRST_EXECUTABLE",
                    **({} if summary else {"symbol": "BTCUSDT"}), "important": not summary}],
        "missing_symbols": ["ETHUSDT", "SOLUSDT"] if summary else [],
    }


@pytest.fixture
def credentials(tmp_path):
    directory = tmp_path / "scoped"
    directory.mkdir(mode=0o700)
    token = directory / CREDENTIAL_NAME
    token.write_text(TOKEN)
    token.chmod(0o400)
    return directory


def approval():
    return AnalysisApproval("fixture-provider", "fixture-model", DEST, PIN, DAY, DAY + 2 * 86_400_000, True)


@contextmanager
def wire(queue, *, fail_admit=False, replayed=False):
    class Server(ThreadingHTTPServer):
        allow_reuse_address = True

    calls = []
    statuses = ["running"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            return

        def respond(self, code, body, headers=None):
            payload = encode(body).encode()
            self.send_response(code)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            value = json.loads(self.rfile.read(length))
            calls.append(("POST", self.path))
            assert self.headers["Authorization"] == "Bearer " + TOKEN
            if self.path.endswith("/stop"):
                assert self.path == f"/v1/runs/{RUN}/stop"
                self.respond(200, {"run_id": RUN, "status": "stopping"})
                return
            assert self.path == "/v1/runs" and self.headers["X-Hermes-Session-Key"] == DECLARED_SESSION
            held = queue.native_active()
            assert held["phase"] == "INTENT" and self.headers["Idempotency-Key"] == held["idempotency_key"]
            expected = encode({"body": value, "gateway_session_key": DECLARED_SESSION}).encode()
            assert held["request_sha"] == sha256(expected).hexdigest()
            assert TOKEN not in encode(value) and set(value) == {"provider", "model", "instructions", "input"}
            assert set(json.loads(value["input"])) == {"observation", "vocabulary"}
            if fail_admit:
                self.close_connection = True
                return
            headers = {"X-Hermes-Session-Key": DECLARED_SESSION}
            if replayed:
                headers["Idempotency-Replayed"] = "true"
            self.respond(202, {"run_id": RUN, "status": "queued" if replayed else "started", "replayed": replayed}, headers)

        def do_GET(self):
            assert self.headers["Authorization"] == "Bearer " + TOKEN
            assert self.path == f"/v1/runs/{RUN}"
            calls.append(("GET", self.path))
            current = statuses[0]
            record = {"status": current} if isinstance(current, str) else current
            self.respond(200, {"object": "hermes.run", "run_id": RUN, "session_id": "physical-tip-a"} | record)

    server = Server(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    worker.start()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(hermes_runs_client, "PORT", server.server_port)
            yield calls, statuses
    finally:
        server.shutdown()
        server.server_close()
        worker.join(1)


def advance(root, credentials, approved, wall, mono, boot="fixture-boot"):
    return drive_native_once(AnalysisQueue(root), approve=lambda: approved, client=HermesRunsClient(credentials),
                            wall_ms=wall, mono_ms=mono, boot=boot)


@pytest.mark.parametrize("replayed", [False, True])
def test_native_post_intent_exact_status_deadline_and_restart(private_state, credentials, replayed):
    queue, allowed = AnalysisQueue(private_state), approval()
    assert queue.enqueue(plan(DAY), release_sha=PIN, destination=DEST, now_ms=DAY + 2000) == "PLANNED"
    with wire(queue, replayed=replayed) as (calls, state):
        assert advance(private_state, credentials, allowed, DAY + 2000, 2000)["state"] == "ADMITTED"
        assert advance(private_state, credentials, allowed, DAY + 3000, 3000)["state"] == "RUNNING"
        state[0] = {"status": "running", "session_id": "physical-tip-b"}
        result = advance(private_state, credentials, allowed, DAY + 92_000, 92_000)
        assert result["state"] == "STOP_REQUESTED" and queue.native_active()["run_id"] == RUN
        advance(private_state, credentials, allowed, DAY + 93_000, 93_000)
        assert calls.count(("POST", f"/v1/runs/{RUN}/stop")) == 1
        state[0] = "cancelled"
        assert advance(private_state, credentials, allowed, DAY + 94_000, 94_000)["state"] == "CANCELLED"
        assert queue.native_active() is None
    assert calls.count(("POST", "/v1/runs")) == 1
    with sqlite3.connect(queue.path) as db:
        receipt = json.loads(db.execute("SELECT receipt FROM native_runs").fetchone()[0])
    assert receipt["status_observed_session_ids"] == ["physical-tip-a", "physical-tip-b", "physical-tip-a"]
    assert receipt["session_ancestry"] is None


def test_unknown_admission_is_not_a_repost_or_new_attempt(private_state, credentials):
    queue, allowed = AnalysisQueue(private_state), approval()
    queue.enqueue(plan(DAY), release_sha=PIN, destination=DEST, now_ms=DAY + 2000)
    with wire(queue, fail_admit=True) as (calls, _):
        assert advance(private_state, credentials, allowed, DAY + 2000, 2000)["state"] == "ADMISSION_UNKNOWN"
        queue.enqueue(plan(DAY + 300_000), release_sha=PIN, destination=DEST, now_ms=DAY + 302_000)
        assert advance(private_state, credentials, allowed, DAY + 302_000, 302_000)["state"] == "ADMISSION_UNKNOWN"
    assert calls == [("POST", "/v1/runs")]


def test_waiting_approval_requests_stop_and_never_approves(private_state, credentials):
    queue, allowed = AnalysisQueue(private_state), approval()
    queue.enqueue(plan(DAY), release_sha=PIN, destination=DEST, now_ms=DAY + 2000)
    with wire(queue) as (calls, state):
        advance(private_state, credentials, allowed, DAY + 2000, 2000)
        state[0] = "waiting_for_approval"
        assert advance(private_state, credentials, allowed, DAY + 3000, 3000)["state"] == "STOP_REQUESTED"
        assert advance(private_state, credentials, allowed, DAY + 4000, 4000)["state"] == "WAITING_FOR_APPROVAL"
        assert queue.native_active() is not None
    assert [path for method, path in calls if method == "POST"] == ["/v1/runs", f"/v1/runs/{RUN}/stop"]


def test_scoped_credential_and_exact_route_reject_substitution(credentials):
    client = HermesRunsClient(credentials)
    with pytest.raises(RunsError, match="RUN_ID"):
        client.status("../resolve-unknown", deadline=0)
    token = credentials / CREDENTIAL_NAME
    token.chmod(0o644)
    with pytest.raises(RunsError, match="CREDENTIAL_FILE"):
        scoped_credential(credentials, CREDENTIAL_NAME)
    with pytest.raises(RunsError, match="UNAPPROVED"):
        scoped_credential(credentials, "../config.yaml")
    assert TOKEN not in repr(client)


def test_telemetry_preserves_missingness_without_attempt_or_billing_inference():
    rows = normalized_telemetry({"usage": {"input_tokens": 0, "cache_read_tokens": 17,
                                          "completion_tokens": 999, "reasoning_tokens": 4},
                                 "session_id": "physical-tip", "runtime": {"provider": "fixture-provider"}})
    assert rows["normalized"]["input_tokens"] == 0 and rows["normalized"]["cache_read_tokens"] == 17
    assert rows["usage_provenance"] == "HERMES_NORMALIZED_SESSION_COUNTERS"
    assert rows["normalized"]["output_tokens"] is None
    assert all(rows[field] is None for field in ("cache_billing_benefit", "physical_attempt_ids", "auxiliary_requests",
                                                 "raw_usage", "reasoning_tokens", "native_profile"))


@pytest.mark.parametrize("effect", ["ack", "unknown", "invalid", "stale", "provider_drift"])
def test_dual_delivery_persists_before_send_and_keeps_card_a_independent(
    private_state, write_card, credentials, monkeypatch, effect,
):
    stamp = DAY + 1000
    card = write_card(lane="PERSONAL_PUBLIC_MARKET_GENUINE", status="NO_SETUP", stamp=stamp)
    operator_config = private_state / "feishu.json"
    feishu_bytes = encode({"app_id": "mock-app", "app_secret": "mock-private-feishu",
                          "receive_id": DEST, "receive_id_type": "chat_id"}).encode()
    operator_config.write_bytes(feishu_bytes)
    operator_config.chmod(0o600)
    feishu_path = credentials / FEISHU_CREDENTIAL_NAME
    feishu_path.write_bytes(feishu_bytes)
    feishu_path.chmod(0o400)
    allowed = replace(approval(), feishu_config_sha=sha256(feishu_bytes).hexdigest())
    root = make_private(radar_state_path(private_state))
    queue = AnalysisQueue(root)
    queue.enqueue(plan(DAY, card=card, summary=True), release_sha=PIN, destination=DEST, now_ms=DAY + 2000)
    with wire(queue) as (_, state):
        assert advance(root, credentials, allowed, DAY + 2000, 2000)["state"] == "ADMITTED"
        state[0] = {
            "status": "completed",
            "runtime": {"provider": "fallback-provider" if effect == "provider_drift" else allowed.provider,
                        "model": allowed.model},
            "usage": {"cache_read_tokens": 0, "input_tokens": 200},
            "output": encode({"prices": [10000]}) if effect == "invalid" else encode(VALID_OUTPUT),
        }
        now = DAY + (250_000 if effect == "stale" else 3000)
        observed = advance(root, credentials, allowed, now, now - DAY)
    if effect in {"invalid", "provider_drift"}:
        assert observed["state"] in {"COMPLETED_OUTPUT_REJECTED", "COMPLETED_RUNTIME_UNVERIFIED"}
        assert "analysis_id" not in observed
        return
    artifact_id = observed["analysis_id"]
    stored, destination = read_analysis(root, artifact_id)
    assert destination == DEST and stored["observation"]["facts"][0]["card_id"] == card["card_id"]
    monkeypatch.setattr(feishu_sender.time, "time_ns", lambda: now * 1_000_000)
    posts = []
    def post(_host, _port, _context, path, data, **_):
        if path == feishu_sender.TOKEN_PATH:
            return 200, {"code": 0, "tenant_access_token": "mock-feishu-token"}
        posts.append(data)
        if effect == "unknown" and "QUANT · Analysis" in data["content"]:
            return None, {}
        return 200, {"code": 0, "data": {"message_id": "mock-ack"}}

    monkeypatch.setattr(feishu_sender, "post_json", post)
    monkeypatch.setattr(feishu_sender, "tls_context", lambda: None)
    facade = AgentFacade(private_state)
    sender = feishu_sender.FeishuSender(facade, credentials_directory=credentials)
    auth = lambda: allowed
    if effect == "stale":
        with pytest.raises(BridgeError, match="STALE"):
            sender.send_analysis(artifact_id, analysis_root=root, approve=auth)
        assert facade.query("analysis", card_id=card["card_id"])[0]["freshness"] == "STALE_AUDIT_ONLY"
        assert not posts
        return
    assert facade.query("analysis", card_id=card["card_id"])[0]["artifact"] == stored
    expected = "UNKNOWN_DELIVERY" if effect == "unknown" else "SENT"
    assert sender.send_analysis(artifact_id, analysis_root=root, approve=auth)["status"] == expected
    retry = sender.send_analysis(artifact_id, analysis_root=root, approve=auth)["status"]
    assert retry == ("UNKNOWN_DELIVERY" if effect == "unknown" else "ALREADY_SENT")
    assert sender.send(card["card_id"], live_feishu=True)["status"] == "SENT"
    assert len(posts) == 2 and posts[0]["uuid"] != posts[1]["uuid"]
    for path, expected_id in (
        (root / "analysis-outbox/bridge_outbox.sqlite", "analysis:" + artifact_id),
        (private_state / "bridge_outbox.sqlite", card["card_id"]),
    ):
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT DISTINCT card_id FROM delivery_events").fetchall() == [(expected_id,)]


def test_production_entrypoint_inspects_no_secret_or_gateway(capsys, monkeypatch):
    path = REPO / "infrastructure/s6-radar/run_analysis.py"
    spec = importlib.util.spec_from_file_location("d1_run_analysis", path)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, "read_approval", lambda: pytest.fail("dormant entrypoint opened approval"))
    assert runner.main([]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["state"] == "PRODUCTION_DISPATCH_DISABLED"
    assert set(receipt["blockers"]) == {"PROACTIVE_PRINCIPAL_BINDING_UNVERIFIED",
                                         "PROACTIVE_MEMORY_ISOLATION_UNVERIFIED",
                                         "UPSTREAM_HARD_BUDGET_UNENFORCEABLE"}


def test_managed_bundle_upgrade_and_rollback_preserve_owner_content(tmp_path):
    asset_path = "packages/quant_agent_bridge/hermes_assets"
    script = REPO / asset_path / "local_upgrade.py"
    spec = importlib.util.spec_from_file_location("d1_local_upgrade", script)
    upgrade = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(upgrade)
    target, old_root, new_root = [tmp_path / name for name in ("home-fixture", "old-assets", "new-assets")]
    for root in (target, old_root, new_root):
        root.mkdir(mode=0o700)
    (target / upgrade.MARKER).write_bytes(upgrade.MARKER_BYTES)
    (target / upgrade.MARKER).chmod(0o600)
    configs, originals = {}, {}
    for side, root in (("old", old_root), ("new", new_root)):
        pins = {}
        for name, block in upgrade.MANAGED.items():
            relative = asset_path + "/" + name
            raw = (subprocess.check_output(["git", "show", "03af5397311641b042daef0b808047fed0fcc18e:" + relative])
                   if side == "old" else (REPO / relative).read_bytes())
            dest = root / name
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            dest.write_bytes(raw)
            pins[relative] = sha256(raw).hexdigest()
            if side == "old":
                dest = target / name
                dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                originals[name] = b"owner prefix\n" + raw + b"\nowner tail\n" if block else raw
                dest.write_bytes(originals[name])
        manifest = tmp_path / f"{side}-manifest.json"
        manifest.write_text(encode({"managed_assets": pins}))
        configs.update({side + "_assets": root, side + "_manifest": manifest,
                        side + "_pin": sha256(manifest.read_bytes()).hexdigest()})
    user = target / "memories/USER.md"
    user.write_text("owner private fixture")
    upgrade.plan(target, **configs)
    pin = sha256((target / ".s5-upgrade/manifest.json").read_bytes()).hexdigest()
    assert upgrade.execute(target, "apply", manifest_pin=pin)["status"] == "APPLIED"
    for name in ("SOUL.md", "memories/MEMORY.md"):
        assert (target / name).read_text().startswith("owner prefix\n")
    assert upgrade.execute(target, "rollback", manifest_pin=pin)["status"] == "ROLLED_BACK"
    assert user.read_text() == "owner private fixture"
    assert all((target / name).read_bytes() == raw for name, raw in originals.items())


def _sample_artifact(*, state="EXECUTABLE", event_code="FIRST_EXECUTABLE", summary=False,
                     blockers=None, missing_features=None, interpretation=None):
    tick = DAY
    card_id = "a" * 64
    obs_plan = {
        "tick_ms": tick,
        "facts": [{
            "symbol": "BTCUSDT",
            "card_id": card_id,
            "card_sha": "e" * 64,
            "episode_id": None if summary else "f" * 64,
            "state": state,
            "cutoff_ms": tick + 5_000,
            "as_of_ms": tick + 15_000,
            "publication_sha": "b" * 64,
            "context_sha": None,
            "source_sha": None,
            "context_status": "PARTIAL" if missing_features else "OK",
            "blockers": blockers or [],
            "missing_features": missing_features or {},
        }],
        "events": [{
            "id": sha256(f"{tick}:{event_code}".encode()).hexdigest(),
            "code": event_code,
            **({} if summary else {"symbol": "BTCUSDT"}),
        }],
        "missing_symbols": ["ETHUSDT", "SOLUSDT"] if summary else [],
    }
    telemetry = normalized_telemetry({
        "usage": {"input_tokens": 120, "output_tokens": 30, "cache_read_tokens": 0},
        "session_id": "fixture-session",
        "runtime": {"provider": "fixture-provider", "model": "fixture-model"},
    })
    return make_artifact(
        observation_data=observation(obs_plan),
        interpretation=interpretation or VALID_OUTPUT,
        telemetry=telemetry,
        release_sha=PIN,
        request_sha="d" * 64,
        run_id=RUN,
        tick=tick,
        created_ms=tick + 16_000,
        expires_ms=tick + 120_000,
    )


@pytest.mark.parametrize(("state", "event_code", "summary", "blockers", "missing_features"), [
    ("EXECUTABLE", "FIRST_EXECUTABLE", False, [], {}),
    ("WATCH", "NEW_WATCH", False, ["INDEPENDENT_15M_PENDING"], {"oi": "STALE"}),
    ("INVALID", "INVALIDATION", False, ["STRUCTURAL_INVALIDATION"], {}),
    ("NO_SETUP", "FOUR_HOUR_SUMMARY", True, ["REGIME_NOT_DIRECTIONAL"], {"flow": "UNKNOWN"}),
])
def test_render_analysis_chinese_visual_separation_and_immutability(
    state, event_code, summary, blockers, missing_features
):
    artifact = _sample_artifact(
        state=state,
        event_code=event_code,
        summary=summary,
        blockers=blockers,
        missing_features=missing_features,
        interpretation={key: list(values) for key, values in VOCABULARY.items()},
    )
    original = deepcopy(artifact)
    original_digest = digest(artifact)

    rendered = render_analysis(artifact)
    assert render_analysis(artifact) == rendered
    assert artifact == original and digest(artifact) == original_digest

    header = rendered["header"]
    assert header["template"] == "indigo"
    assert header["title"]["content"] == "QUANT · Analysis · 辅助解读（Card B）"

    elements = rendered["elements"]
    assert [el["tag"] for el in elements] == ["div", "div", "hr", "div", "div", "note"]
    assert elements[0]["text"]["content"] == "**确定性事实（不可变 Card A 观测）**"
    assert elements[3]["text"]["content"] == "**辅助解读（受控枚举 · 不改变 Card A）**"

    facts_text = elements[1]["text"]["content"]
    interp_text = elements[4]["text"]["content"]
    footer_text = elements[5]["elements"][0]["content"]

    assert state in facts_text and event_code in facts_text and ("a" * 64) in facts_text
    assert "+08:00" in facts_text
    for blocker in blockers:
        assert blocker in facts_text
    for feat in missing_features:
        assert feat.upper() in facts_text
    if summary:
        assert "缺失标的：ETHUSDT、SOLUSDT" in facts_text

    for items in VOCABULARY.values():
        for enum_val in items:
            assert enum_val in interp_text
    assert ("a" * 64) not in interp_text and "fixture-provider" not in interp_text

    assert artifact["analysis_id"] in footer_text
    assert "当前新鲜度：UNKNOWN" in footer_text
    assert "STALE_AUDIT_ONLY" in footer_text
    assert "账户：UNAVAILABLE · TRADE DISABLED" in footer_text
    assert "辅助解读不改变 Card A 判定" in footer_text

    full_text = json.dumps(rendered, ensure_ascii=False)
    for forbidden in ("当前可执行", "实时盘口", "当前有效", "实时新鲜", "立即下单"):
        assert forbidden not in full_text


def test_render_analysis_fail_closed_invalid_state_free_text_and_tampering():
    base = _sample_artifact()

    bad_state = deepcopy(base)
    bad_state["observation"]["facts"][0]["market_state"] = "UNKNOWN_STATUS"
    with pytest.raises(AnalysisCardError):
        render_analysis(bad_state)

    bad_interp = deepcopy(base)
    bad_interp["interpretation"]["thesis"] = ["**bold** <at id=all> BUY NOW"]
    with pytest.raises(AnalysisCardError, match="^ANALYSIS_OUTPUT_ENUM$"):
        render_analysis(bad_interp)

    bad_account = deepcopy(base)
    bad_account["account"] = "AVAILABLE"
    with pytest.raises(AnalysisCardError, match="^ANALYSIS_ARTIFACT_INVALID$"):
        render_analysis(bad_account)

    bad_trade = deepcopy(base)
    bad_trade["trade_execution"] = "ENABLED"
    with pytest.raises(AnalysisCardError, match="^ANALYSIS_ARTIFACT_INVALID$"):
        render_analysis(bad_trade)

    tampered_id = deepcopy(base)
    tampered_id["analysis_id"] = "0" * 64
    with pytest.raises(AnalysisCardError, match="^ANALYSIS_ARTIFACT_BINDING$"):
        render_analysis(tampered_id)


def test_card_a_render_and_delivery_unaffected_when_card_b_absent_or_stale(
    private_state, write_card, credentials, monkeypatch
):
    stamp = DAY + 1000
    card = write_card(lane="PERSONAL_PUBLIC_MARKET_GENUINE", status="WATCH", stamp=stamp)
    before_card_a = render_card(card)
    facade = AgentFacade(private_state)
    dry_before = feishu_sender.FeishuSender(facade).send(card["card_id"])
    assert dry_before["status"] == "DRY_RUN" and dry_before["card"] == before_card_a

    root = make_private(radar_state_path(private_state))
    queue = AnalysisQueue(root)
    allowed = approval()
    queue.enqueue(plan(DAY, card=card), release_sha=PIN, destination=DEST, now_ms=DAY + 2000)
    with wire(queue) as (_, state):
        assert advance(root, credentials, allowed, DAY + 2000, 2000)["state"] == "ADMITTED"
        state[0] = {
            "status": "completed",
            "runtime": {"provider": allowed.provider, "model": allowed.model},
            "usage": {"input_tokens": 100},
            "output": encode(VALID_OUTPUT),
        }
        observed = advance(root, credentials, allowed, DAY + 250_000, 250_000)
    stored, _ = read_analysis(root, observed["analysis_id"])
    rendered_b = render_analysis(stored)
    assert "QUANT · Analysis · 辅助解读（Card B）" in rendered_b["header"]["title"]["content"]
    monkeypatch.setattr(feishu_sender.time, "time_ns", lambda: (DAY + 250_000) * 1_000_000)
    dry_after = feishu_sender.FeishuSender(facade).send(card["card_id"])
    assert dry_after["status"] == "DRY_RUN" and dry_after["card"] == before_card_a
    assert render_card(card) == before_card_a
    assert card["market_status"] == "WATCH"
