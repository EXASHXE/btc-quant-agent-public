"""Wave G / G1 product integration tests exercising REAL S9 StrategyRuntime,
REAL StrategyRuntime.verify_cycle_publishable, synthetic durable SQLite fixtures,
real subprocess boundaries, and loopback HTTPS fake Feishu transport (INT-01..INT-07).

All fixtures in this module are strictly offline synthetic test data under tmp_path.
Never touches DEV/holdout directories or external networks.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
import ssl
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from loopback import running

from quant_agent_bridge import cli as bridge_cli
from quant_agent_bridge import feishu_sender
from quant_agent_bridge.analysis_card import make_artifact
from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_agent_bridge.hermes_runs_client import DECLARED_SESSION
from quant_agent_bridge.outbox import APP_ID as OUTBOX_APP_ID
from quant_agent_bridge.outbox import DeliveryKey, Outbox
from quant_agent_bridge.proactive_analysis import AnalysisApproval, AnalysisQueue
from quant_agent_bridge.s9_publication import (
    S9PublicationGateError,
    S9ReadOnlyVerifierConfig,
    TrustedS9ReadOnlyVerifier,
    build_readonly_s9_gate,
    compute_expected_logical_publication_id,
)
from quant_core import cli as core_cli
from quant_core.admission import CausalAdapter
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.journal import MANUAL_ACTIONS
from quant_core.model import digest
from quant_core.radar_runtime import radar_state_path
from quant_core.strategy_catalog import DEFAULT_STRATEGY_CATALOG, SYNTHETIC_NOOP_ID
from quant_core.strategy_contracts import canonical_sha256
from quant_core.strategy_journal_v2 import StrategyJournalV2Reader
from quant_core.strategy_runtime import (
    CausalAdapterInputProvider,
    RuntimeExecutionError,
    StrategyRuntime,
)
from quant_core.strategy_selection import (
    APPROVAL_SCHEMA,
    SelectionManager,
    atomic_publish_json,
    build_selection_document,
)
from quant_transport.budget import BudgetLedger
from quant_transport.routes import SourceBlocked

REPO_ROOT = Path(__file__).resolve().parents[2]
RADAR_DIR = REPO_ROOT / "infrastructure/s6-radar"
if str(RADAR_DIR) not in sys.path:
    sys.path.insert(0, str(RADAR_DIR))
import run_radar

APP_SECRET = "s9-fixture-secret-only"
ACCESS_TOKEN = "t-s9-fixture-token-only"
APPROVED_DEST = "oc_s9_qa_room"
GENUINE_LANE = "PERSONAL_PUBLIC_MARKET_GENUINE"


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def _recent_aligned_cycle_ms(offset_steps: int = 0) -> int:
    now_ms = time.time_ns() // 1_000_000
    base = ((now_ms - 120_000) // 300_000) * 300_000
    return base + offset_steps * 300_000


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, int, str]]:
    """Capture exact (mode, size, ino, sha256) for every entry under root."""
    out: dict[str, tuple[int, int, int, str]] = {}
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        dp = Path(dirpath)
        st = dp.lstat()
        rel = dp.relative_to(root).as_posix()
        out[f"D:{rel}"] = (stat.S_IMODE(st.st_mode), 0, st.st_ino, "")
        for fname in filenames:
            fp = dp / fname
            fst = fp.lstat()
            sha = hashlib.sha256(fp.read_bytes()).hexdigest() if stat.S_ISREG(fst.st_mode) else ""
            out[f"F:{fp.relative_to(root).as_posix()}"] = (
                stat.S_IMODE(fst.st_mode),
                fst.st_size,
                fst.st_ino,
                sha,
            )
    return out


class _GenuineFixtureAdapter:
    """Synthetic offline wrapper around CausalAdapter stamping genuine-shaped fixture provenance.

    Strictly synthetic offline QA fixture data — never venue evidence.
    """

    def __init__(self, evidence_db: Path, *, scan_id: int = 1) -> None:
        self._inner = CausalAdapter(evidence_db, lineage_origin=ORIGIN_FIXTURE)
        self._scan_id = scan_id

    def read(self, symbol: str, *, scan: int | None = None, as_of_ms: int | None = None) -> Any:
        m = self._inner.read(symbol, scan=scan, as_of_ms=as_of_ms)
        src = dict(m.source)
        src["source_lane"] = GENUINE_LANE
        src["source_origin"] = "PERSONAL_TRANSPORT_V3"
        src["source_scan_id"] = int(src.get("source_scan_id") or self._scan_id)
        src["source_publication_sha256"] = (
            src.get("source_publication_sha256")
            if isinstance(src.get("source_publication_sha256"), str)
            and len(src["source_publication_sha256"]) == 64
            else hashlib.sha256(f"pub-{m.cutoff_ms}".encode()).hexdigest()
        )
        src["source_lineage"] = (
            src.get("source_lineage")
            if isinstance(src.get("source_lineage"), str)
            and len(src["source_lineage"]) == 64
            else hashlib.sha256(f"lin-{m.cutoff_ms}".encode()).hexdigest()
        )
        src["source_published_venue_ms"] = int(m.evaluated_ms)
        return dataclasses.replace(m, source=src)

    def rejected_reference(self, *, scan: int | None, as_of_ms: int | None) -> dict | None:
        return self._inner.rejected_reference(scan=scan, as_of_ms=as_of_ms)


@contextmanager
def _mock_feishu(certs: tuple[Path, Path], *, message_outcome: Any = None, on_token: Any = None):
    cert, key = certs
    calls: list[tuple[str, str | None, dict[str, Any]]] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                calls.append((self.path, self.headers.get("Authorization"), body))
            if self.path == feishu_sender.TOKEN_PATH:
                outcome: Any = {"code": 0, "tenant_access_token": ACCESS_TOKEN}
                if on_token is not None:
                    on_token()
            else:
                outcome = (
                    {"code": 0, "data": {"message_id": "om_s9_mock_001"}}
                    if message_outcome is None
                    else (message_outcome(body) if callable(message_outcome) else message_outcome)
                )
                if outcome == "disconnect":
                    self.close_connection = True
                    return
            response = json.dumps(outcome).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    with running(server):
        yield f"https://127.0.0.1:{server.server_address[1]}", calls


@pytest.fixture
def s9_feishu_tls(feishu_test_certs, monkeypatch):
    orig_tls = feishu_sender.tls_context

    def _trust_loopback():
        context = orig_tls()
        context.load_verify_locations(cafile=feishu_test_certs[0])
        return context

    monkeypatch.setattr(feishu_sender, "tls_context", _trust_loopback)
    return feishu_test_certs


def _write_s9_artifacts(
    cfg_dir: Path,
    *,
    selection_id: str = "sel-g1-01",
    generation: int = 1,
    destination: str = APPROVED_DEST,
    feishu_base_url: str = "https://127.0.0.1:44443",
    approval_id: str = "appr-g1-01",
    revoked: bool = False,
    valid_from_utc: str = "2025-01-01T00:00:00Z",
    valid_until_utc: str = "2028-01-01T00:00:00Z",
    include_shadow: bool = True,
) -> dict[str, Any]:
    _private_dir(cfg_dir)
    shadow_entries = (
        (((SYNTHETIC_NOOP_ID, "1"), ("BTCUSDT", "ETHUSDT", "SOLUSDT")),)
        if include_shadow
        else ()
    )
    sel_doc = build_selection_document(
        selection_id=selection_id,
        generation=generation,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=shadow_entries,
    )
    sel_path = cfg_dir / "strategy_selection.json"
    appr_path = cfg_dir / "strategy_approval.json"
    cfg_path = cfg_dir / "config.json"
    rel_path = cfg_dir / "RELEASE_MANIFEST.json"
    fei_path = cfg_dir / "feishu.json"

    sel_raw_sha = atomic_publish_json(sel_path, sel_doc, mode=0o600)
    cfg_sha = atomic_publish_json(cfg_path, {"transport_profile": {"mode": "DIRECT"}}, mode=0o600)
    rel_sha = atomic_publish_json(rel_path, {"schema": "QUANT_S5_UNIFIED_RELEASE_V1"}, mode=0o600)
    fei_doc = {
        "app_id": "cli_s9_fixture",
        "app_secret": APP_SECRET,
        "receive_id": destination,
        "receive_id_type": "chat_id",
        "base_url": feishu_base_url,
    }
    fei_sha = atomic_publish_json(fei_path, fei_doc, mode=0o600)
    appr_doc = {
        "schema": APPROVAL_SCHEMA,
        "approval_id": approval_id,
        "config_sha256": cfg_sha,
        "strategy_selection_sha256": sel_raw_sha,
        "strategy_selection_canonical_sha256": canonical_sha256(sel_doc),
        "release_manifest_sha256": rel_sha,
        "feishu_config_sha256": fei_sha,
        "approved_destination": destination,
        "valid_from_utc": valid_from_utc,
        "valid_until_utc": valid_until_utc,
        "revoked": revoked,
    }
    appr_raw_sha = atomic_publish_json(appr_path, appr_doc, mode=0o600)
    return {
        "selection_doc": sel_doc,
        "approval_doc": appr_doc,
        "selection_path": sel_path,
        "approval_path": appr_path,
        "config_path": cfg_path,
        "release_manifest_path": rel_path,
        "feishu_config_path": fei_path,
        "feishu_config_sha256": fei_sha,
        "config_sha256": cfg_sha,
        "release_manifest_sha256": rel_sha,
        "approval_raw_sha256": appr_raw_sha,
    }


def _build_s9_product_env(
    tmp_path: Path,
    *,
    cycle_ms: int | None = None,
    feishu_base_url: str = "https://127.0.0.1:44443",
    destination: str = APPROVED_DEST,
    include_shadow: bool = True,
    product_activation: bool = False,
) -> dict[str, Any]:
    """Build a complete real S9+B2 environment with synthetic durable SQLite stores."""
    c_ms = _recent_aligned_cycle_ms() if cycle_ms is None else cycle_ms
    legacy_state = _private_dir(tmp_path / "state")
    shadow_parent = _private_dir(radar_state_path(legacy_state)) if product_activation else tmp_path
    shadow_root = _private_dir(shadow_parent / ("s9" if product_activation else "shadow_root"))
    cfg_dir = _private_dir(tmp_path / "s9_cfg")

    clock = FixtureClock(c_ms - 30_000)
    evidence_db = legacy_state / "market_evidence.sqlite"
    ledger = BudgetLedger(evidence_db, clock=clock, boot="s9-g1-qa")
    scope = core_cli.offline_scope("S3_PLAN_A", clock)
    publication = collect(ledger, scope, FixtureTransport(clock), origin=ORIGIN_FIXTURE)
    scan_id = publication["scan"]
    if product_activation:
        c_ms = publication["as_of_ms"]

    artifacts = _write_s9_artifacts(
        cfg_dir,
        destination=destination,
        feishu_base_url=feishu_base_url,
        include_shadow=include_shadow,
    )
    if product_activation:
        _activate_product(legacy_state, artifacts)
    sel_mgr = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=artifacts["selection_path"],
        approval_path=artifacts["approval_path"],
        config_path=artifacts["config_path"],
        release_manifest_path=artifacts["release_manifest_path"],
        feishu_config_path=artifacts["feishu_config_path"],
        allow_unapproved_synthetic=False,
    )
    adapter = _GenuineFixtureAdapter(evidence_db, scan_id=scan_id)
    provider = CausalAdapterInputProvider(adapter=adapter, scan_resolver=lambda _ms: scan_id)
    runtime = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=sel_mgr,
        input_provider=provider,
        shadow_root=shadow_root,
        legacy_state_dir=legacy_state,
    )
    ro_config = S9ReadOnlyVerifierConfig(
        shadow_root=shadow_root,
        selection_path=artifacts["selection_path"],
        approval_path=artifacts["approval_path"],
        config_path=artifacts["config_path"],
        release_manifest_path=artifacts["release_manifest_path"],
        feishu_config_path=artifacts["feishu_config_path"],
    )
    return {
        "cycle_ms": c_ms,
        "scan_id": scan_id,
        "legacy_state": legacy_state,
        "shadow_root": shadow_root,
        "cfg_dir": cfg_dir,
        "evidence_db": evidence_db,
        "artifacts": artifacts,
        "selection_manager": sel_mgr,
        "runtime": runtime,
        "ro_config": ro_config,
    }


def _activate_product(state, artifacts):
    for key in ("config_path", "feishu_config_path"):
        original = artifacts[key]
        if original.parent != state:
            target = state / original.name
            original.rename(target)
            artifacts[key] = target
    record = {
        "schema": "QUANT_S9_PRODUCT_ACTIVATION_V1",
        **{key: str(artifacts[key]) for key in ("selection_path", "approval_path", "release_manifest_path")},
    }
    atomic_publish_json(state / "s9-product.json", record, mode=0o600)
    return record


def _worktree_env() -> dict[str, str]:
    env = os.environ.copy()
    paths = [
        str(REPO_ROOT / "packages/quant_core/src"),
        str(REPO_ROOT / "packages/quant_agent_bridge/src"),
        str(REPO_ROOT / "packages/quant_transport/src"),
        str(REPO_ROOT / "packages/quant_research/src"),
    ]
    existing = env.get("PYTHONPATH")
    if existing:
        paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _spawn_lock_holder(state_dir: Path, ready_file: Path, release_file: Path) -> subprocess.Popen[str]:
    code = (
        "import pathlib, time\n"
        "from quant_core.cli import scan_lock\n"
        f"state = pathlib.Path({str(state_dir)!r})\n"
        f"ready = pathlib.Path({str(ready_file)!r})\n"
        f"release = pathlib.Path({str(release_file)!r})\n"
        "with scan_lock(state):\n"
        "    ready.write_text('LOCKED', encoding='utf-8')\n"
        "    deadline = time.monotonic() + 15.0\n"
        "    while not release.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.02)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        env=_worktree_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10.0
    while not ready_file.exists():
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise AssertionError(f"Lock holder exited early: rc={proc.returncode} out={out} err={err}")
        if time.monotonic() >= deadline:
            proc.kill()
            raise AssertionError("Timed out waiting for child process to acquire scan_lock")
        time.sleep(0.02)
    return proc


# ---------------------------------------------------------------------------
# INT-01: Process-Boundary Writer Exclusivity, No Deadlock, Crash & Partial Halt
# ---------------------------------------------------------------------------


def test_int01_cross_process_writer_exclusivity_blocks_legacy_and_s9(tmp_path: Path) -> None:
    env = _build_s9_product_env(tmp_path)
    state_dir: Path = env["legacy_state"]
    runtime: StrategyRuntime = env["runtime"]
    cycle_ms: int = env["cycle_ms"]
    scan_id: int = env["scan_id"]

    # 1. External process holds canonical scan_lock(state_dir) -> blocks S9 AND all legacy B2 writers.
    ready = tmp_path / "lock_ready"
    release = tmp_path / "lock_release"
    holder = _spawn_lock_holder(state_dir, ready, release)
    try:
        with pytest.raises(RuntimeExecutionError, match="ACTIVE_SCAN_LOCKED"):
            runtime.run_cycle(cycle_ms)

        with pytest.raises(SourceBlocked, match="ACTIVE_SCAN_LOCKED"):
            core_cli.evaluate(state_dir, scan_id, origin=ORIGIN_FIXTURE)

        dec_proc = subprocess.run(
            [sys.executable, "-m", "quant_core.cli", "decide", "--state", str(state_dir), "--scan", str(scan_id)],
            env=_worktree_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert dec_proc.returncode == 2
        assert "ACTIVE_SCAN_LOCKED" in dec_proc.stderr

        scan_proc = subprocess.run(
            [sys.executable, "-m", "quant_core.cli", "scan", "--state", str(state_dir), "--stage", "S3_PLAN_A"],
            env=_worktree_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert scan_proc.returncode == 2
        assert "ACTIVE_SCAN_LOCKED" in scan_proc.stderr
    finally:
        release.write_text("GO", encoding="utf-8")
        holder.wait(timeout=10)
        assert holder.returncode == 0

    # 2. Once released, S9 run_cycle succeeds without deadlock.
    now_utc = datetime.now(UTC)
    rec1 = runtime.run_cycle(cycle_ms, now_utc=now_utc)
    assert rec1.cycle_status == "CYCLE_COMPLETED"
    card_id = rec1.production_card_ids[0]

    # 3. Reverse direction: S9 holding lock inside run_cycle blocks child legacy writers
    #    (quant decide, quant scan, quant-bridge feedback) AND concurrent S9 run_cycle!
    child_results: dict[str, subprocess.CompletedProcess[str]] = {}

    def _probe_contention_during_s9() -> None:
        child_results["decide"] = subprocess.run(
            [sys.executable, "-m", "quant_core.cli", "decide", "--state", str(state_dir), "--scan", str(scan_id)],
            env=_worktree_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        valid_action = min(MANUAL_ACTIONS)
        child_results["feedback"] = subprocess.run(
            [
                sys.executable,
                "-m",
                "quant_agent_bridge.cli",
                "feedback",
                "--state",
                str(state_dir),
                "--card-id",
                card_id,
                "--operator-id",
                "owner-qa",
                "--action",
                valid_action,
                "--time-ms",
                str(cycle_ms + 5000),
            ],
            env=_worktree_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        s9_probe_code = (
            "import pathlib, sys\n"
            "from quant_core.strategy_catalog import DEFAULT_STRATEGY_CATALOG\n"
            "from quant_core.strategy_runtime import StrategyRuntime, FixtureInputProvider, RuntimeExecutionError\n"
            "from quant_core.strategy_selection import SelectionManager\n"
            f"sel = SelectionManager(catalog=DEFAULT_STRATEGY_CATALOG, selection_path=pathlib.Path({str(env['artifacts']['selection_path'])!r}), "
            f"approval_path=pathlib.Path({str(env['artifacts']['approval_path'])!r}), "
            f"config_path=pathlib.Path({str(env['artifacts']['config_path'])!r}), "
            f"release_manifest_path=pathlib.Path({str(env['artifacts']['release_manifest_path'])!r}), "
            f"feishu_config_path=pathlib.Path({str(env['artifacts']['feishu_config_path'])!r}))\n"
            f"rt = StrategyRuntime(catalog=DEFAULT_STRATEGY_CATALOG, selection_manager=sel, "
            f"input_provider=FixtureInputProvider(lambda ms, syms: None), "
            f"shadow_root=pathlib.Path({str(env['shadow_root'])!r}), "
            f"legacy_state_dir=pathlib.Path({str(state_dir)!r}))\n"
            "try:\n"
            f"    rt.run_cycle({cycle_ms + 300_000})\n"
            "except RuntimeExecutionError as exc:\n"
            "    print(exc.code, file=sys.stderr)\n"
            "    raise SystemExit(2)\n"
        )
        child_results["s9"] = subprocess.run(
            [sys.executable, "-c", s9_probe_code],
            env=_worktree_env(),
            capture_output=True,
            text=True,
            check=False,
        )

    # Re-collect at next cycle_ms for Cycle 2 and inject contention probe while S9 holds writer lock.
    c2_ms = cycle_ms + 300_000
    clock2 = FixtureClock(c2_ms - 30_000)
    ledger2 = BudgetLedger(env["evidence_db"], clock=clock2, boot="s9-g1-qa-2")
    pub2 = collect(ledger2, core_cli.offline_scope("S3_PLAN_A", clock2), FixtureTransport(clock2), origin=ORIGIN_FIXTURE)
    rt2 = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=env["selection_manager"],
        input_provider=CausalAdapterInputProvider(
            adapter=_GenuineFixtureAdapter(env["evidence_db"], scan_id=pub2["scan"]),
            scan_resolver=lambda _ms: pub2["scan"],
        ),
        shadow_root=env["shadow_root"],
        legacy_state_dir=state_dir,
    )
    rec2 = rt2.run_cycle(
        c2_ms,
        now_utc=datetime.now(UTC),
        before_commit_hooks={("B2_TREND_SETUP_V1", "1", "BTCUSDT"): _probe_contention_during_s9},
    )
    assert rec2.cycle_status == "CYCLE_COMPLETED"
    for name, proc in child_results.items():
        assert proc.returncode == 2, f"{name} unexpectedly succeeded: {proc.stdout} {proc.stderr}"
        assert "ACTIVE_SCAN_LOCKED" in proc.stderr, f"{name} stderr missing ACTIVE_SCAN_LOCKED: {proc.stderr}"

    # 4. Also verify reconcile_cycle respects external lock contention.
    ready2 = tmp_path / "lock_ready2"
    release2 = tmp_path / "lock_release2"
    holder2 = _spawn_lock_holder(state_dir, ready2, release2)
    try:
        with pytest.raises(RuntimeExecutionError, match="ACTIVE_SCAN_LOCKED"):
            rt2.reconcile_cycle(rec2.cycle_id)
    finally:
        release2.write_text("GO", encoding="utf-8")
        holder2.wait(timeout=10)

    # 5. Feedback succeeds once lock is released.
    fb = AgentFacade(state_dir).record_manual_feedback(
        card_id, "owner-qa", min(MANUAL_ACTIONS), cycle_ms + 5000, "ok"
    )
    assert fb["action"] == min(MANUAL_ACTIONS)


def test_int01_crash_releases_lock_and_partial_cycle_blocks_advancement(tmp_path: Path) -> None:
    env = _build_s9_product_env(tmp_path)
    state_dir: Path = env["legacy_state"]
    cycle_ms: int = env["cycle_ms"]

    # 1. Abrupt child process crash (os._exit) while holding scan_lock releases kernel flock on exit.
    crash_code = (
        "import os, pathlib\n"
        "from quant_core.cli import scan_lock\n"
        f"with scan_lock(pathlib.Path({str(state_dir)!r})):\n"
        "    os._exit(77)\n"
    )
    crashed = subprocess.run([sys.executable, "-c", crash_code], env=_worktree_env(), check=False)
    assert crashed.returncode == 77

    # 2. Failed/partial cycle (crash on ETHUSDT after BTCUSDT commits) halts in CYCLE_PARTIAL_HALTED
    #    and blocks advancing until reconciled.
    def _fail_step_1() -> None:
        raise RuntimeError("injected mid-cycle crash")

    rt_crash = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=env["selection_manager"],
        input_provider=env["runtime"]._input_provider,
        shadow_root=env["shadow_root"],
        legacy_state_dir=state_dir,
    )
    partial_res = rt_crash.run_cycle(
        cycle_ms,
        now_utc=datetime.now(UTC),
        before_commit_hooks={("B2_TREND_SETUP_V1", "1", "ETHUSDT"): _fail_step_1},
    )
    assert partial_res.cycle_status == "CYCLE_PARTIAL_HALTED"
    assert partial_res.publication_suppressed is True

    # Read-only verifier refuses to resolve a publishable cycle while unresolved partial cycle exists.
    gate = build_readonly_s9_gate(env["ro_config"])
    with pytest.raises(S9PublicationGateError, match="^S9_CYCLE_NOT_PUBLISHABLE$"):
        gate.resolve_current_cycle_id()

    # Attempting to advance to next cycle_ms fails closed until reconciled.
    rt_clean = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=env["selection_manager"],
        input_provider=env["runtime"]._input_provider,
        shadow_root=env["shadow_root"],
        legacy_state_dir=state_dir,
    )
    with pytest.raises(RuntimeExecutionError, match="UNRESOLVED_PARTIAL_CYCLE_REQUIRES_RECONCILIATION"):
        rt_clean.run_cycle(cycle_ms + 300_000, now_utc=datetime.now(UTC))

    # Reconciling resolves the partial cycle to CYCLE_RECOVERED_COMPLETED and unblocks verification.
    partial_id = partial_res.cycle_id
    recovered = rt_clean.reconcile_cycle(partial_id, now_utc=datetime.now(UTC))
    assert recovered.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    assert gate.resolve_current_cycle_id() == partial_id


# ---------------------------------------------------------------------------
# INT-02: Dual-Identity Preservation & No Historical Resend Across Cycles
# ---------------------------------------------------------------------------


def test_int02_dual_identity_preserves_delivery_key_and_prevents_historical_resend(
    tmp_path: Path, s9_feishu_tls
) -> None:
    with _mock_feishu(s9_feishu_tls) as (url, calls):
        env = _build_s9_product_env(tmp_path, feishu_base_url=url)
        rec1 = env["runtime"].run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
        assert rec1.cycle_status == "CYCLE_COMPLETED"
        cycle_1 = rec1.cycle_id
        btc_card_id = rec1.production_card_ids[0]

        gate1 = build_readonly_s9_gate(env["ro_config"])
        facade1 = AgentFacade(env["legacy_state"], s9_gate=gate1, s9_cycle_id=cycle_1)
        sender = FeishuSender(facade1, config_path=env["artifacts"]["feishu_config_path"])

        # Deliver BTC card in Cycle 1.
        out1 = sender.send(
            btc_card_id,
            live_feishu=True,
            expected_receive_id=APPROVED_DEST,
            expected_config_sha256=env["artifacts"]["feishu_config_sha256"],
        )
        assert out1["status"] == "SENT"
        assert out1["card_id"] == btc_card_id
        assert out1["message_id"] == "om_s9_mock_001"
        assert len(calls) == 2
        card = facade1.card_detail(btc_card_id)
        expected_key = DeliveryKey(btc_card_id, APPROVED_DEST, digest(card))
        assert calls[1][2]["uuid"] == expected_key.provider_uuid()
        dual1 = out1["s9_publication"]["dual_delivery_identity"]
        assert dual1["delivery_key_schema_unchanged"] is True
        assert dual1["logical_publication_id_replaces_delivery_key"] is False
        assert dual1["allows_historical_card_resend_across_cycles"] is False
        assert dual1["provider_uuid"] == expected_key.provider_uuid()
        assert dual1["logical_publication_id"] == rec1.logical_publication_id

        # Create a second independent approved S9 runtime/receipt (different selection_id & cycle_id &
        # logical_publication_id) pointing at the exact same legacy decision.sqlite containing the
        # historical BTC card (same card_id, receive_id, card_digest).
        shadow_root_2 = _private_dir(tmp_path / "shadow_root_2")
        cfg_dir_2 = _private_dir(tmp_path / "s9_cfg_2")
        artifacts_2 = _write_s9_artifacts(
            cfg_dir_2,
            selection_id="sel-g1-02",
            generation=2,
            feishu_base_url=url,
            approval_id="appr-g1-02",
        )
        sel_mgr_2 = SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=artifacts_2["selection_path"],
            approval_path=artifacts_2["approval_path"],
            config_path=artifacts_2["config_path"],
            release_manifest_path=artifacts_2["release_manifest_path"],
            feishu_config_path=artifacts_2["feishu_config_path"],
            allow_unapproved_synthetic=False,
        )
        rt2 = StrategyRuntime(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_manager=sel_mgr_2,
            input_provider=env["runtime"]._input_provider,
            shadow_root=shadow_root_2,
            legacy_state_dir=env["legacy_state"],
        )
        rec2 = rt2.run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
        assert rec2.cycle_status == "CYCLE_COMPLETED"
        cycle_2 = rec2.cycle_id
        assert cycle_2 != cycle_1
        assert rec2.logical_publication_id != rec1.logical_publication_id
        assert btc_card_id in rec2.production_card_ids

        ro_cfg_2 = S9ReadOnlyVerifierConfig(
            shadow_root=shadow_root_2,
            selection_path=artifacts_2["selection_path"],
            approval_path=artifacts_2["approval_path"],
            config_path=artifacts_2["config_path"],
            release_manifest_path=artifacts_2["release_manifest_path"],
            feishu_config_path=artifacts_2["feishu_config_path"],
        )
        gate2 = build_readonly_s9_gate(ro_cfg_2)
        facade2 = AgentFacade(env["legacy_state"], s9_gate=gate2, s9_cycle_id=cycle_2)
        sender2 = FeishuSender(facade2, config_path=artifacts_2["feishu_config_path"])

        out2 = sender2.send(
            btc_card_id,
            live_feishu=True,
            expected_receive_id=APPROVED_DEST,
            expected_config_sha256=artifacts_2["feishu_config_sha256"],
        )
        # Repeated historical card across cycles MUST return ALREADY_SENT with ZERO second POST.
        assert out2["status"] == "ALREADY_SENT"
        assert out2["message_id"] == "om_s9_mock_001"
        assert len(calls) == 2
        dual2 = out2["s9_publication"]["dual_delivery_identity"]
        assert dual2["cycle_id"] == cycle_2 != dual1["cycle_id"]
        assert dual2["logical_publication_id"] != dual1["logical_publication_id"]
        assert dual2["provider_uuid"] == dual1["provider_uuid"] == expected_key.provider_uuid()

        # Verify frozen Outbox schema & pragmas are 100% unchanged.
        outbox = Outbox(env["legacy_state"])
        with outbox._connection() as conn:
            assert conn.execute("PRAGMA application_id").fetchone()[0] == OUTBOX_APP_ID
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            assert tables == ["delivery_events"]


# ---------------------------------------------------------------------------
# INT-03: Trusted Read-Only Verifier Across Radar -> quant-bridge Subprocess Boundary
# ---------------------------------------------------------------------------


def test_int03_subprocess_radar_to_bridge_readonly_verifier_zero_writes(
    tmp_path: Path, s9_feishu_tls
) -> None:
    with _mock_feishu(s9_feishu_tls) as (url, calls):
        env = _build_s9_product_env(tmp_path, feishu_base_url=url)
        rec = env["runtime"].run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
        cycle_id = rec.cycle_id
        prod_ids = tuple(rec.production_card_ids)
        arts = env["artifacts"]

        binding = run_radar.S9BridgeBinding(
            cycle_id=cycle_id,
            shadow_root=env["shadow_root"],
            selection_path=arts["selection_path"],
            approval_path=arts["approval_path"],
            config_path=arts["config_path"],
            release_manifest_path=arts["release_manifest_path"],
            feishu_config_path=arts["feishu_config_path"],
        )
        # Verify CLI argv carries ONLY canonical local paths & cycle_id (no serialized approval/envelope).
        cli_flags = binding.cli_args()
        assert "--s9-cycle-id" in cli_flags
        assert "approved_destination" not in " ".join(cli_flags)
        assert APP_SECRET not in " ".join(cli_flags)

        # Snapshot EVERY file under shadow_root, legacy_state, and cfg_dir before read-only subprocess calls.
        # Remove .operator.lock first so we also prove read-only bridge queries do NOT recreate it!
        lock_file = env["legacy_state"] / ".operator.lock"
        if lock_file.exists():
            lock_file.unlink()
        before_shadow = _snapshot_tree(env["shadow_root"])
        before_state = _snapshot_tree(env["legacy_state"])
        before_cfg = _snapshot_tree(env["cfg_dir"])

        # Real child subprocesses reconstructing TrustedS9ReadOnlyVerifier from protected local paths:
        for sub_args in (
            ["query", "--state", str(env["legacy_state"]), "--kind", "latest", *cli_flags],
            ["query", "--state", str(env["legacy_state"]), "--kind", "card", "--card-id", prod_ids[0], *cli_flags],
            ["render", "--state", str(env["legacy_state"]), "--card-id", prod_ids[0], *cli_flags],
            ["send", "--state", str(env["legacy_state"]), "--card-id", prod_ids[0], "--dry-run", *cli_flags],
        ):
            proc = subprocess.run(
                [sys.executable, "-m", "quant_agent_bridge.cli", *sub_args],
                env=_worktree_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"CLI failed for {sub_args}: stderr={proc.stderr}"
            parsed = json.loads(proc.stdout)
            if sub_args[0] == "send":
                assert parsed["status"] == "DRY_RUN"
                assert parsed["s9_publication"]["intent"]["send_authority_granted"] is False
                assert parsed["s9_publication"]["intent"]["cycle_id"] == cycle_id

        # ZERO DB creation, ZERO writes, ZERO .operator.lock creation across all read-only subprocesses!
        assert _snapshot_tree(env["shadow_root"]) == before_shadow
        assert _snapshot_tree(env["legacy_state"]) == before_state
        assert _snapshot_tree(env["cfg_dir"]) == before_cfg
        assert not lock_file.exists()
        assert not (env["legacy_state"] / "bridge_outbox.sqlite").exists()

        # Real deliver_s9_cycle_cards boundary test (dry-run via real subprocess, then live loopback).
        def _real_subproc_call(*cmd: str) -> dict[str, Any]:
            assert cmd[0] == "quant-bridge"
            proc = subprocess.run(
                [sys.executable, "-m", "quant_agent_bridge.cli", *cmd[1:]],
                env=_worktree_env(),
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(proc.stdout)

        dry_outcomes = run_radar.deliver_s9_cycle_cards(
            state_dir=env["legacy_state"],
            card_ids=prod_ids,
            s9_binding=binding,
            live_feishu=False,
            call=_real_subproc_call,
        )
        assert [o["status"] for o in dry_outcomes] == ["DRY_RUN", "DRY_RUN", "DRY_RUN"]
        assert _snapshot_tree(env["shadow_root"]) == before_shadow
        assert _snapshot_tree(env["legacy_state"]) == before_state

        # Live loopback through bridge_cli.run (exercising exact argv parsing + local read-only gate).
        def _inproc_cli_call(*cmd: str) -> dict[str, Any]:
            assert cmd[0] == "quant-bridge"
            parsed_args = bridge_cli.parser().parse_args(list(cmd[1:]))
            return bridge_cli.run(parsed_args)

        live_outcomes = run_radar.deliver_s9_cycle_cards(
            state_dir=env["legacy_state"],
            card_ids=prod_ids[:1],
            s9_binding=binding,
            live_feishu=True,
            expected_receive_id=APPROVED_DEST,
            expected_feishu_config_sha256=arts["feishu_config_sha256"],
            call=_inproc_cli_call,
        )
        assert live_outcomes[0]["status"] == "SENT"
        assert len(calls) == 2
        # shadow_root and cfg_dir remain 100% untouched even after live delivery!
        assert _snapshot_tree(env["shadow_root"]) == before_shadow
        assert _snapshot_tree(env["cfg_dir"]) == before_cfg


def test_int03_untrusted_paths_forged_args_and_readonly_write_rejection(tmp_path: Path) -> None:
    env = _build_s9_product_env(tmp_path)
    rec = env["runtime"].run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
    cycle_id = rec.cycle_id
    card_id = rec.production_card_ids[0]
    arts = env["artifacts"]
    ro_cfg: S9ReadOnlyVerifierConfig = env["ro_config"]

    # 1. Read-only verifier refuses write operations (run_cycle / reconcile_cycle).
    verifier = TrustedS9ReadOnlyVerifier(ro_cfg)
    with pytest.raises(RuntimeExecutionError, match="READONLY_VERIFIER_WRITE_FORBIDDEN"):
        verifier.runtime.run_cycle(env["cycle_ms"])
    with pytest.raises(RuntimeExecutionError, match="READONLY_VERIFIER_WRITE_FORBIDDEN"):
        verifier.runtime.reconcile_cycle(cycle_id)

    # 2. Symlinked approval file rejected.
    sym_appr = env["cfg_dir"] / "sym_approval.json"
    sym_appr.symlink_to(arts["approval_path"])
    with pytest.raises(S9PublicationGateError, match="^S9_UNTRUSTED_PATH$"):
        build_readonly_s9_gate(dataclasses.replace(ro_cfg, approval_path=sym_appr))

    # 3. Symlinked ancestor directory rejected.
    sym_dir = tmp_path / "sym_cfg_dir"
    sym_dir.symlink_to(env["cfg_dir"])
    with pytest.raises(S9PublicationGateError, match="^S9_UNTRUSTED_PATH$"):
        build_readonly_s9_gate(dataclasses.replace(ro_cfg, approval_path=sym_dir / "strategy_approval.json"))

    # 4. Non-canonical '..' path rejected.
    dotdot = Path(f"{env['cfg_dir'].as_posix()}/../{env['cfg_dir'].name}/strategy_approval.json")
    with pytest.raises(S9PublicationGateError, match="^S9_UNTRUSTED_PATH$"):
        build_readonly_s9_gate(dataclasses.replace(ro_cfg, approval_path=dotdot))

    # 5. Bad permissions (0o644) rejected.
    arts["selection_path"].chmod(0o644)
    try:
        with pytest.raises(S9PublicationGateError, match="^S9_UNTRUSTED_PATH$"):
            build_readonly_s9_gate(ro_cfg)
    finally:
        arts["selection_path"].chmod(0o600)

    # 6. Hardlink (nlink == 2) rejected.
    hard_sel = env["cfg_dir"] / "hard_selection.json"
    os.link(arts["selection_path"], hard_sel)
    try:
        with pytest.raises(S9PublicationGateError, match="^S9_UNTRUSTED_PATH$"):
            build_readonly_s9_gate(ro_cfg)
    finally:
        hard_sel.unlink()

    # 7. Partial/incomplete --s9-* CLI bindings fail closed with S9_GATE_BINDING_INCOMPLETE.
    partial_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "quant_agent_bridge.cli",
            "send",
            "--state",
            str(env["legacy_state"]),
            "--card-id",
            card_id,
            "--s9-cycle-id",
            cycle_id,
            "--s9-shadow-root",
            str(env["shadow_root"]),
        ],
        env=_worktree_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert partial_proc.returncode == 2
    assert json.loads(partial_proc.stderr) == {"error": "S9_GATE_BINDING_INCOMPLETE"}

    # 8. CLI send with --s9-* paths but missing --s9-cycle-id fails closed.
    no_cid_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "quant_agent_bridge.cli",
            "send",
            "--state",
            str(env["legacy_state"]),
            "--card-id",
            card_id,
            "--s9-shadow-root",
            str(env["shadow_root"]),
            "--s9-selection-path",
            str(arts["selection_path"]),
            "--s9-approval-path",
            str(arts["approval_path"]),
            "--s9-config-path",
            str(arts["config_path"]),
            "--s9-release-manifest-path",
            str(arts["release_manifest_path"]),
            "--s9-feishu-config-path",
            str(arts["feishu_config_path"]),
        ],
        env=_worktree_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert no_cid_proc.returncode == 2
    assert json.loads(no_cid_proc.stderr) == {"error": "S9_GATE_BINDING_INCOMPLETE"}

    # 9. Forged --config pointing to a different feishu.json fails closed with S9_FEISHU_CONFIG_MISMATCH.
    alt_feishu = env["cfg_dir"] / "alt_feishu.json"
    atomic_publish_json(
        alt_feishu,
        {
            "app_id": "cli_s9_fixture",
            "app_secret": APP_SECRET,
            "receive_id": "oc_forged_attacker_room",
            "receive_id_type": "chat_id",
            "base_url": "https://127.0.0.1:44443",
        },
        mode=0o600,
    )
    mismatch_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "quant_agent_bridge.cli",
            "send",
            "--state",
            str(env["legacy_state"]),
            "--card-id",
            card_id,
            "--live-feishu",
            "--config",
            str(alt_feishu),
            "--s9-cycle-id",
            cycle_id,
            "--s9-shadow-root",
            str(env["shadow_root"]),
            "--s9-selection-path",
            str(arts["selection_path"]),
            "--s9-approval-path",
            str(arts["approval_path"]),
            "--s9-config-path",
            str(arts["config_path"]),
            "--s9-release-manifest-path",
            str(arts["release_manifest_path"]),
            "--s9-feishu-config-path",
            str(arts["feishu_config_path"]),
        ],
        env=_worktree_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert mismatch_proc.returncode == 2
    assert json.loads(mismatch_proc.stderr) == {"error": "S9_FEISHU_CONFIG_MISMATCH"}


# ---------------------------------------------------------------------------
# INT-04: 4-Stage Fresh Checks (Pre-Visibility, Pre-Token, Pre-Claim, Post-Claim/Pre-POST)
# ---------------------------------------------------------------------------


def test_int04_four_checkpoints_including_post_claim_revocation_and_no_retry(
    tmp_path: Path, s9_feishu_tls, monkeypatch
) -> None:
    def _revoke(appr_path: Path) -> None:
        doc = json.loads(appr_path.read_text(encoding="utf-8"))
        doc["revoked"] = True
        atomic_publish_json(appr_path, doc, mode=0o600)

    def _unrevoke(appr_path: Path) -> None:
        doc = json.loads(appr_path.read_text(encoding="utf-8"))
        doc["revoked"] = False
        atomic_publish_json(appr_path, doc, mode=0o600)

    # --- Checkpoint 1 (pre-visibility/render) & Checkpoint 3 (post-token/pre-claim) ---
    revoke_on_token = [False]
    appr_box: list[Path] = []

    def _on_token() -> None:
        if revoke_on_token[0]:
            _revoke(appr_box[0])

    with _mock_feishu(s9_feishu_tls, on_token=_on_token) as (url, calls):
        env = _build_s9_product_env(tmp_path / "cp13", feishu_base_url=url)
        appr_box.append(env["artifacts"]["approval_path"])
        rec = env["runtime"].run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
        cycle_id = rec.cycle_id
        btc_id, eth_id, sol_id = rec.production_card_ids
        gate = build_readonly_s9_gate(env["ro_config"])
        facade = AgentFacade(env["legacy_state"], s9_gate=gate, s9_cycle_id=cycle_id)
        sender = FeishuSender(facade, config_path=env["artifacts"]["feishu_config_path"])

        # Checkpoint 1: Revoked before visibility/render -> 0 HTTP calls, 0 outbox rows.
        _revoke(env["artifacts"]["approval_path"])
        with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
            sender.send(btc_id, live_feishu=True)
        assert calls == []
        assert not (env["legacy_state"] / "bridge_outbox.sqlite").exists()

        # Restore approval -> Checkpoint 3: Revoked during token fetch, BEFORE outbox.claim!
        _unrevoke(env["artifacts"]["approval_path"])
        revoke_on_token[0] = True
        with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
            sender.send(btc_id, live_feishu=True)
        # 1 token POST, ZERO message POST, ZERO outbox rows (clean pre-claim abort!).
        assert [p for p, _, _ in calls] == [feishu_sender.TOKEN_PATH]
        with Outbox(env["legacy_state"])._connection() as conn:
            assert conn.execute("SELECT count(*) FROM delivery_events").fetchone() == (0,)

        # Restore approval -> Checkpoint 4: Revoked AFTER outbox.claim commits ATTEMPTED, BEFORE message POST!
        revoke_on_token[0] = False
        _unrevoke(env["artifacts"]["approval_path"])
        calls.clear()

        real_claim = Outbox.claim
        revoked_after_claim = [False]

        def _claim_then_revoke(self_ob: Outbox, key: DeliveryKey):
            prior = real_claim(self_ob, key)
            if prior is None and key.card_id == eth_id and not revoked_after_claim[0]:
                revoked_after_claim[0] = True
                _revoke(env["artifacts"]["approval_path"])
            return prior

        monkeypatch.setattr(Outbox, "claim", _claim_then_revoke)
        with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
            sender.send(eth_id, live_feishu=True)

        # Exactly 1 token POST, ZERO message POST!
        assert [p for p, _, _ in calls] == [feishu_sender.TOKEN_PATH]
        # Outbox recorded terminal FAILED for ETH card (ATTEMPTED -> FAILED), and even if approval is
        # re-enabled later, sending the same DeliveryKey MUST return FAILED with ZERO auto-retry!
        with Outbox(env["legacy_state"])._connection() as conn:
            eth_states = [
                r[0]
                for r in conn.execute(
                    "SELECT state FROM delivery_events WHERE card_id=? ORDER BY seq", (eth_id,)
                ).fetchall()
            ]
        assert eth_states == ["ATTEMPTED", "FAILED"]

        _unrevoke(env["artifacts"]["approval_path"])
        monkeypatch.setattr(Outbox, "claim", real_claim)
        calls.clear()
        retry_res = sender.send(eth_id, live_feishu=True)
        assert retry_res["status"] == "FAILED"
        assert calls == []

        # Checkpoint 4 when outbox.finish ALSO fails -> preserves ATTEMPTED -> UNKNOWN_DELIVERY, zero retry!
        real_finish = Outbox.finish

        def _claim_revoke_sol(self_ob: Outbox, key: DeliveryKey):
            prior = real_claim(self_ob, key)
            if prior is None and key.card_id == sol_id:
                _revoke(env["artifacts"]["approval_path"])
            return prior

        def _finish_boom(self_ob: Outbox, key: DeliveryKey, state: str, message_id=None):
            if key.card_id == sol_id:
                raise sqlite3.OperationalError("simulated disk error on finish")
            return real_finish(self_ob, key, state, message_id)

        monkeypatch.setattr(Outbox, "claim", _claim_revoke_sol)
        monkeypatch.setattr(Outbox, "finish", _finish_boom)
        with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
            sender.send(sol_id, live_feishu=True)
        assert [p for p, _, _ in calls] == [feishu_sender.TOKEN_PATH]

        monkeypatch.setattr(Outbox, "claim", real_claim)
        monkeypatch.setattr(Outbox, "finish", real_finish)
        _unrevoke(env["artifacts"]["approval_path"])
        calls.clear()
        sol_retry = sender.send(sol_id, live_feishu=True)
        assert sol_retry["status"] == "UNKNOWN_DELIVERY"
        assert calls == []


def test_int04_concurrent_claim_race_and_composed_checks(
    tmp_path: Path, s9_feishu_tls, monkeypatch
) -> None:
    # 1. Concurrent claim race on same DeliveryKey: exactly ONE message POST!
    with _mock_feishu(s9_feishu_tls) as (url, calls):
        env = _build_s9_product_env(tmp_path / "race", feishu_base_url=url)
        rec = env["runtime"].run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
        cycle_id = rec.cycle_id
        btc_id, eth_id, _sol_id = rec.production_card_ids

        barrier = threading.Barrier(2, timeout=5.0)
        real_claim = Outbox.claim

        def _synchronized_claim(self_ob: Outbox, key: DeliveryKey):
            if key.card_id == btc_id:
                barrier.wait()
            return real_claim(self_ob, key)

        monkeypatch.setattr(Outbox, "claim", _synchronized_claim)

        def _worker(_idx: int) -> dict[str, Any]:
            gate = build_readonly_s9_gate(env["ro_config"])
            fac = AgentFacade(env["legacy_state"], s9_gate=gate, s9_cycle_id=cycle_id)
            snd = FeishuSender(fac, config_path=env["artifacts"]["feishu_config_path"])
            return snd.send(btc_id, live_feishu=True, expected_receive_id=APPROVED_DEST)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_worker, [0, 1]))
        monkeypatch.setattr(Outbox, "claim", real_claim)

        statuses = sorted(o["status"] for o in outcomes)
        assert statuses in (["ALREADY_SENT", "SENT"], ["SENT", "UNKNOWN_DELIVERY"])
        msg_posts = [p for p, _, _ in calls if p.startswith(feishu_sender.MESSAGES_PATH)]
        assert len(msg_posts) == 1

        # 2. Destination mismatch against Owner approval (even if feishu.json matches expected_receive_id) fails closed!
        tampered_fei = json.loads(env["artifacts"]["feishu_config_path"].read_text(encoding="utf-8"))
        tampered_fei["receive_id"] = "oc_unauthorized_other_room"
        atomic_publish_json(env["artifacts"]["feishu_config_path"], tampered_fei, mode=0o600)
        gate_bad = build_readonly_s9_gate(env["ro_config"])
        fac_bad = AgentFacade(env["legacy_state"], s9_gate=gate_bad, s9_cycle_id=cycle_id)
        snd_bad = FeishuSender(fac_bad, config_path=env["artifacts"]["feishu_config_path"])
        calls.clear()
        with pytest.raises(S9PublicationGateError, match="^(S9_APPROVAL_DRIFT_OR_UNAPPROVED|S9_DESTINATION_NOT_APPROVED|S9_FEISHU_CONFIG_MISMATCH)$"):
            snd_bad.send(eth_id, live_feishu=True, expected_receive_id="oc_unauthorized_other_room")
        assert calls == []

    # 3. Provider disconnect yields UNKNOWN_DELIVERY and never auto-retries.
    with _mock_feishu(s9_feishu_tls, message_outcome="disconnect") as (url2, calls2):
        env2 = _build_s9_product_env(tmp_path / "disc", feishu_base_url=url2)
        rec2 = env2["runtime"].run_cycle(env2["cycle_ms"], now_utc=datetime.now(UTC))
        gate2 = build_readonly_s9_gate(env2["ro_config"])
        fac2 = AgentFacade(env2["legacy_state"], s9_gate=gate2, s9_cycle_id=rec2.cycle_id)
        snd2 = FeishuSender(fac2, config_path=env2["artifacts"]["feishu_config_path"])
        cid = rec2.production_card_ids[0]
        r1 = snd2.send(cid, live_feishu=True)
        r2 = snd2.send(cid, live_feishu=True)
        assert r1["status"] == "UNKNOWN_DELIVERY" and r2["status"] == "UNKNOWN_DELIVERY"
        assert len([p for p, _, _ in calls2 if p.startswith(feishu_sender.MESSAGES_PATH)]) == 1


# ---------------------------------------------------------------------------
# INT-05: Product Visibility Gating, Immutable Historical Audit, & Card A/B Independence
# ---------------------------------------------------------------------------


def test_int05_s9_visibility_gating_audit_history_and_card_ab_independence(tmp_path: Path) -> None:
    env = _build_s9_product_env(tmp_path, include_shadow=True)
    rec = env["runtime"].run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
    cycle_id = rec.cycle_id
    prod_ids = tuple(rec.production_card_ids)
    shadow_ids = [o.card_id for o in rec.shadow_outcomes if o.card_id is not None]
    assert len(rec.shadow_outcomes) == 3
    if not shadow_ids:
        # Shadow strategy emitted isolated error cards or no card_id; test with synthetic shadow IDs as well.
        shadow_ids = [hashlib.sha256(f"shadow-isolated-{i}".encode()).hexdigest() for i in range(3)]
    else:
        for outcome in rec.shadow_outcomes:
            assert outcome.journal_path is not None
            v2_cards = StrategyJournalV2Reader(Path(outcome.journal_path)).cards()
            assert outcome.card_id in {c["card_id"] for c in v2_cards}
    assert set(shadow_ids).isdisjoint(set(prod_ids))

    gate = build_readonly_s9_gate(env["ro_config"])
    facade = AgentFacade(
        env["legacy_state"],
        s9_gate=gate,
        s9_cycle_id=cycle_id,
        s9_known_shadow_card_ids=shadow_ids,
    )

    # 1. Eligible production cards are visible in S9 mode.
    latest = facade.latest_cards()
    assert {c["card_id"] for c in latest} == set(prod_ids)
    btc_card = facade.card_detail(prod_ids[0])
    assert btc_card["card_id"] == prod_ids[0]

    # 2. Shadow card IDs and non-eligible cards are rejected (zero silent fallback).
    with pytest.raises(S9PublicationGateError, match="^S9_SHADOW_CARD_FORBIDDEN$"):
        facade.card_detail(shadow_ids[0])
    unknown_id = hashlib.sha256(b"non-eligible-card").hexdigest()
    with pytest.raises(S9PublicationGateError, match="^S9_CARD_NOT_IN_PRODUCTION_IDS$"):
        facade.card_detail(unknown_id)

    # 3. Card B (analysis) visibility & send_analysis gated on S9 eligible production IDs!
    radar_root = _private_dir(radar_state_path(env["legacy_state"]))
    queue_b = AnalysisQueue(radar_root)
    now_ms = time.time_ns() // 1_000_000
    pub_sha = btc_card["evaluation_receipt"]["source_publication_sha256"]
    card_as_of = btc_card["evaluated_ms"]
    card_cutoff = card_as_of - 60_000
    created_ms = max(card_as_of, now_ms - 5_000)
    expires_ms = card_as_of + 200_000

    telemetry = {
        "declared_session_key": DECLARED_SESSION,
        "physical_session_id": "sess-s9-qa-01",
        "provider": "fixture",
        "model": "fixture-model",
        "route_source": "fixture",
        "usage_provenance": "UNKNOWN",
        "normalized": {
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "cache_read_tokens": None,
            "cache_write_tokens": None,
        },
        "latency_ms": 120,
        "raw_usage": None,
        "reasoning_tokens": None,
        "physical_attempt_ids": None,
        "main_requests": None,
        "retry_requests": None,
        "auxiliary_requests": None,
        "cache_billing_benefit": None,
        "native_profile": None,
    }
    interpretation = {
        "thesis": ["MONITOR_REGIME"],
        "risks": ["NO_CLEAR_OPPORTUNITY"],
        "invalidation": ["RECHECK_CLOSED_BARS"],
        "missingness": ["NO_ACCOUNT_CONTEXT"],
    }

    def _persist_analysis(tick_offset: int, fact_cards: list[dict[str, Any]], missing_syms: list[str]) -> str:
        from quant_core.model import encode as b2_encode

        evt_id = hashlib.sha256(f"evt-s9-{tick_offset}".encode()).hexdigest()
        obs = {
            "facts": fact_cards,
            "events": [{"id": evt_id, "code": "FOUR_HOUR_SUMMARY", "symbol": None}],
            "missing_symbols": missing_syms,
        }
        art = make_artifact(
            observation_data=obs,
            interpretation=interpretation,
            telemetry=telemetry,
            release_sha=env["artifacts"]["release_manifest_sha256"],
            request_sha=hashlib.sha256(f"req-{tick_offset}".encode()).hexdigest(),
            run_id=f"run_{hashlib.sha256(f's9-qa-{tick_offset}'.encode()).hexdigest()[:32]}",
            tick=card_as_of - tick_offset,
            created_ms=created_ms + tick_offset,
            expires_ms=expires_ms,
        )
        payload = b2_encode(art)
        with queue_b.connect() as db:
            db.execute(
                "INSERT INTO analysis_artifacts VALUES (?,?,?,?,?,?)",
                (
                    art["analysis_id"],
                    art["tick_ms"],
                    art["created_ms"],
                    APPROVED_DEST,
                    payload,
                    hashlib.sha256(payload.encode()).hexdigest(),
                ),
            )
            db.executemany(
                "INSERT INTO analysis_card_refs VALUES (?,?)",
                ((fact["card_id"], art["analysis_id"]) for fact in fact_cards),
            )
            db.commit()
        return art["analysis_id"]

    good_fact = {
        "symbol": btc_card["symbol"],
        "card_id": btc_card["card_id"],
        "card_sha": digest(btc_card),
        "episode_id": btc_card.get("episode_id"),
        "market_state": btc_card["market_status"],
        "as_of_ms": card_as_of,
        "cutoff_ms": card_cutoff,
        "publication_sha": pub_sha,
        "context_sha": None,
        "source_sha": None,
        "context_status": "UNAVAILABLE",
        "blockers": [],
        "missing_features": [],
    }
    shadow_fact = {
        "symbol": "ETHUSDT",
        "card_id": shadow_ids[0],
        "card_sha": "f" * 64,
        "episode_id": None,
        "market_state": "NO_SETUP",
        "as_of_ms": card_as_of,
        "cutoff_ms": card_cutoff,
        "publication_sha": pub_sha,
        "context_sha": None,
        "source_sha": None,
        "context_status": "UNAVAILABLE",
        "blockers": [],
        "missing_features": [],
    }
    good_analysis_id = _persist_analysis(1, [good_fact], ["ETHUSDT", "SOLUSDT"])
    bad_analysis_id = _persist_analysis(2, [good_fact, shadow_fact], ["SOLUSDT"])

    # Querying analysis for btc_card fails closed because bad_analysis_id contains a shadow fact card_id!
    with pytest.raises(BridgeError, match="^S9_CARD_NOT_IN_PRODUCTION_IDS$"):
        facade.query("analysis", card_id=btc_card["card_id"])

    # Card B send_analysis rejects bad_analysis_id (shadow fact) before touching network/outbox!
    approval_b = AnalysisApproval(
        "fixture",
        "fixture-model",
        APPROVED_DEST,
        env["artifacts"]["release_manifest_sha256"],
        now_ms - 60_000,
        now_ms + 300_000,
        True,
        feishu_config_sha=env["artifacts"]["feishu_config_sha256"],
    )
    sender = FeishuSender(facade, config_path=env["artifacts"]["feishu_config_path"])
    with pytest.raises(S9PublicationGateError, match="^S9_SHADOW_CARD_FORBIDDEN$"):
        sender.send_analysis(bad_analysis_id, analysis_root=radar_root, approve=lambda: approval_b)
    assert not (radar_root / "analysis-outbox" / "bridge_outbox.sqlite").exists()

    # 4. Revoke S9 approval -> ALL current product visibility fails closed,
    #    while immutable historical audit & replay remain intact!
    doc = json.loads(env["artifacts"]["approval_path"].read_text(encoding="utf-8"))
    doc["revoked"] = True
    atomic_publish_json(env["artifacts"]["approval_path"], doc, mode=0o600)

    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
        facade.latest_cards()
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
        facade.card_detail(prod_ids[0])
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
        facade.market_context(symbol="BTCUSDT")
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
        facade.episode_history("ep-any")
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
        sender.send_analysis(good_analysis_id, analysis_root=radar_root, approve=lambda: approval_b)

    # Immutable historical audit & replay continue working cleanly:
    assert len(facade.audit_cards()) == 3
    assert facade.audit_card_detail(prod_ids[0])["card_id"] == prod_ids[0]
    assert facade.query("card", card_id=prod_ids[0], audit_history=True)["card_id"] == prod_ids[0]
    assert facade.query("episode", episode_id="ep-none", audit_history=True) == []
    assert facade.query("health", audit_history=True)["journal_integrity"] == "OK"

    # Audit flag rejected on live current product visibility kinds:
    for disallowed_kind in ("latest", "market_context", "analysis"):
        with pytest.raises(BridgeError, match="^AUDIT_HISTORY_UNSUPPORTED_FOR_KIND$"):
            facade.query(disallowed_kind, card_id=prod_ids[0], audit_history=True)

    # CLI --audit-history succeeds on card while revoked:
    cli_audit = subprocess.run(
        [
            sys.executable,
            "-m",
            "quant_agent_bridge.cli",
            "query",
            "--state",
            str(env["legacy_state"]),
            "--kind",
            "card",
            "--card-id",
            prod_ids[0],
            "--audit-history",
            "--s9-cycle-id",
            cycle_id,
            "--s9-shadow-root",
            str(env["shadow_root"]),
            "--s9-selection-path",
            str(env["artifacts"]["selection_path"]),
            "--s9-approval-path",
            str(env["artifacts"]["approval_path"]),
            "--s9-config-path",
            str(env["artifacts"]["config_path"]),
            "--s9-release-manifest-path",
            str(env["artifacts"]["release_manifest_path"]),
            "--s9-feishu-config-path",
            str(env["artifacts"]["feishu_config_path"]),
        ],
        env=_worktree_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_audit.returncode == 0
    assert json.loads(cli_audit.stdout)["card_id"] == prod_ids[0]


# ---------------------------------------------------------------------------
# INT-06: Real StrategyRuntime.verify_cycle_publishable Matrix
# ---------------------------------------------------------------------------


def test_int06_real_strategy_runtime_verify_cycle_publishable_matrix(tmp_path: Path) -> None:
    env = _build_s9_product_env(tmp_path)
    rec = env["runtime"].run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
    cycle_id = rec.cycle_id
    prod_ids = tuple(rec.production_card_ids)
    arts = env["artifacts"]

    now_t0 = datetime.now(UTC).replace(microsecond=0)
    gate = build_readonly_s9_gate(env["ro_config"])

    # 1. Fresh verification against real StrategyRuntime.verify_cycle_publishable.
    before_shadow = _snapshot_tree(env["shadow_root"])
    intent = gate.prepare_publication_intent(cycle_id, card_id=prod_ids[0], now_utc=now_t0)
    assert intent.cycle_id == cycle_id
    assert intent.cycle_status == "CYCLE_COMPLETED"
    assert intent.production_card_ids == prod_ids
    assert intent.logical_publication_id == compute_expected_logical_publication_id(cycle_id, prod_ids)
    assert intent.recovery_identity_id == rec.recovery_identity_id
    assert intent.approval_id == "appr-g1-01"
    assert intent.approval_raw_sha256 == arts["approval_raw_sha256"]
    assert intent.approval_classification == "UNCHANGED"
    assert intent.checked_at_utc == now_t0.isoformat().replace("+00:00", "Z")
    assert intent.send_authority_granted is False
    assert intent.cross_database_atomicity_claimed is False
    assert _snapshot_tree(env["shadow_root"]) == before_shadow

    # Delivery target verification matches approved destination & feishu config digest.
    target = gate.verify_delivery_target(
        receive_id=APPROVED_DEST,
        feishu_config_sha256=arts["feishu_config_sha256"],
        intent=intent,
        now_utc=now_t0,
    )
    assert target is not None and target["approved_destination"] == APPROVED_DEST

    # Tampered intent digest fails closed.
    tampered = dataclasses.replace(intent, intent_digest="0" * 64)
    with pytest.raises(S9PublicationGateError, match="^S9_INTENT_TAMPERED$"):
        gate.recheck_publication_intent(tampered, now_utc=now_t0 + timedelta(seconds=1))

    # 2. NEXT_GENERATION_PENDING: publish Gen 2 chained selection + approval on disk while Cycle 1 still verifies!
    gen2_doc = build_selection_document(
        selection_id="sel-g1-02",
        generation=2,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        previous_selection_sha256=canonical_sha256(arts["selection_doc"]),
    )
    gen2_raw_sha = atomic_publish_json(arts["selection_path"], gen2_doc, mode=0o600)
    gen2_appr = {
        "schema": APPROVAL_SCHEMA,
        "approval_id": "appr-g1-02",
        "config_sha256": arts["config_sha256"],
        "strategy_selection_sha256": gen2_raw_sha,
        "strategy_selection_canonical_sha256": canonical_sha256(gen2_doc),
        "release_manifest_sha256": arts["release_manifest_sha256"],
        "feishu_config_sha256": arts["feishu_config_sha256"],
        "approved_destination": APPROVED_DEST,
        "valid_from_utc": "2025-01-01T00:00:00Z",
        "valid_until_utc": "2028-01-01T00:00:00Z",
        "revoked": False,
    }
    atomic_publish_json(arts["approval_path"], gen2_appr, mode=0o600)

    rechecked_ng = gate.recheck_publication_intent(
        intent, expected_card_id=prod_ids[0], now_utc=now_t0 + timedelta(seconds=5)
    )
    assert rechecked_ng.approval_classification == "NEXT_GENERATION_PENDING"
    assert rechecked_ng.intent_digest == intent.intent_digest
    target_ng = gate.verify_delivery_target(
        receive_id=APPROVED_DEST,
        feishu_config_sha256=arts["feishu_config_sha256"],
        intent=rechecked_ng,
        now_utc=now_t0 + timedelta(seconds=5),
    )
    assert target_ng is not None and target_ng["approval_id"] == "appr-g1-02"

    # 3. Expired approval fails closed even with previously valid cached intent.
    expired_appr = dict(gen2_appr, valid_until_utc="2025-02-01T00:00:00Z")
    atomic_publish_json(arts["approval_path"], expired_appr, mode=0o600)
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_EXPIRED$"):
        gate.recheck_publication_intent(intent, now_utc=now_t0 + timedelta(seconds=10))

    # 4. Unauthorized config drift fails closed.
    atomic_publish_json(arts["approval_path"], gen2_appr, mode=0o600)
    atomic_publish_json(arts["config_path"], {"transport_profile": {"mode": "DRIFTED"}}, mode=0o600)
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_DRIFT_OR_UNAPPROVED$"):
        gate.recheck_publication_intent(intent, now_utc=now_t0 + timedelta(seconds=15))

    # 5. Zero writes to shadow_root across every read-only verification check.
    assert _snapshot_tree(env["shadow_root"]) == before_shadow


# ---------------------------------------------------------------------------
# INT-07: Default B2 Behavior Unchanged When S9 Disabled
# ---------------------------------------------------------------------------


def test_int07_b2_default_invariance_when_s9_disabled(
    private_state, write_card, s9_feishu_tls
) -> None:
    card = write_card(
        stamp=_recent_aligned_cycle_ms(),
        status="NO_SETUP",
        lane=GENUINE_LANE,
        symbol="BTCUSDT",
    )
    cid = card["card_id"]

    # Default AgentFacade & FeishuSender dry-run & live loopback have zero S9 keys/behavior changes.
    facade = AgentFacade(private_state)
    assert facade.s9_gate is None
    assert [c["card_id"] for c in facade.latest_cards()] == [cid]
    dry = FeishuSender(facade).send(cid)
    assert dry["status"] == "DRY_RUN" and "s9_publication" not in dry

    with _mock_feishu(s9_feishu_tls) as (url, calls):
        cfg_path = private_state / "feishu.json"
        atomic_publish_json(
            cfg_path,
            {
                "app_id": "cli_b2_default",
                "app_secret": APP_SECRET,
                "receive_id": APPROVED_DEST,
                "receive_id_type": "chat_id",
                "base_url": url,
            },
            mode=0o600,
        )
        live = FeishuSender(facade, config_path=cfg_path).send(cid, live_feishu=True)
        assert live == {"status": "SENT", "card_id": cid, "message_id": "om_s9_mock_001"}
        assert "s9_publication" not in live
        assert len(calls) == 2

    # Default CLI query & render without --s9-* work unchanged.
    proc = subprocess.run(
        [sys.executable, "-m", "quant_agent_bridge.cli", "query", "--state", str(private_state), "--kind", "latest"],
        env=_worktree_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert [c["card_id"] for c in json.loads(proc.stdout)] == [cid]


def _product_command(module, state, *args):
    return subprocess.run(
        [sys.executable, "-m", module, *args, "--state", str(state)], env=_worktree_env(),
        capture_output=True, text=True, check=False, timeout=45,
    )


def test_g1c_normal_core_and_bridge_cannot_bypass_revocation(tmp_path):
    env = _build_s9_product_env(tmp_path, product_activation=True, cycle_ms=time.time_ns() // 1_000_000 - 1000)
    state = env["legacy_state"]
    cycle = env["runtime"].run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
    cid = cycle.production_card_ids[0]

    def bridge(*args):
        return _product_command("quant_agent_bridge.cli", state, *args)

    dry = bridge("send", "--card-id", cid, "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert json.loads(dry.stdout)["s9_publication"]["intent"]["cycle_id"] == cycle.cycle_id
    assert bridge("render", "--card-id", cid).returncode == 0
    mismatch = bridge("send", "--card-id", cid, "--dry-run", "--s9-cycle-id", "f" * 64)
    assert json.loads(mismatch.stderr)["error"] == "S9_CURRENT_CYCLE_MISMATCH"
    mismatched_path = bridge("render", "--card-id", cid, "--s9-shadow-root", str(tmp_path))
    assert json.loads(mismatched_path.stderr)["error"] == "S9_GATE_BINDING_MISMATCH"
    shadow_id = next((outcome.card_id for outcome in cycle.shadow_outcomes if outcome.card_id), "e" * 64)
    assert len(cycle.shadow_outcomes) == 3
    assert shadow_id not in cycle.production_card_ids
    denied_shadow = bridge("query", "--kind", "card", "--card-id", shadow_id)
    assert json.loads(denied_shadow.stderr)["error"] == "S9_CARD_NOT_IN_PRODUCTION_IDS"

    arts = env["artifacts"]
    approval_path = arts["approval_path"]
    original = arts["approval_doc"]
    denial_cases = (
        (original | {"revoked": True}, "S9_APPROVAL_REVOKED"),
        (original | {"valid_until_utc": "2025-01-03T00:00:00Z"}, "S9_APPROVAL_EXPIRED"),
        (original | {"config_sha256": "f" * 64}, "S9_APPROVAL_DRIFT_OR_UNAPPROVED"),
    )
    for denied_approval, error in denial_cases:
        atomic_publish_json(approval_path, denied_approval, mode=0o600)
        activation = core_cli.read_s9_product_activation(state)
        gate = bridge_cli.product_s9_gate(activation)
        with pytest.raises(S9PublicationGateError) as denied:
            gate.prepare_publication_intent(cycle.cycle_id)
        assert denied.value.code == error, (denied.value, denied.value.reason)
        for args in (
            ("send", "--card-id", cid, "--dry-run"), ("render", "--card-id", cid),
            ("query", "--kind", "latest"), ("query", "--kind", "health"), ("query", "--kind", "events"),
        ):
            proc = bridge(*args)
            assert proc.returncode == 2, proc.stdout
            assert json.loads(proc.stderr)["error"] == error, (args, proc.stderr)
    atomic_publish_json(approval_path, original | {"revoked": True}, mode=0o600)

    audit = bridge("query", "--kind", "card", "--card-id", cid, "--audit-history")
    assert audit.returncode == 0 and json.loads(audit.stdout)["card_id"] == cid
    clock = FixtureClock(env["cycle_ms"] + 270_000)
    ledger = BudgetLedger(env["evidence_db"], clock=clock, boot="s9-g1c-scratch")
    newer = collect(ledger, core_cli.offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)
    decision_path = state / "decision.sqlite"
    journal_before = decision_path.read_bytes()
    for cmd in (("decide", "--scan", str(newer["scan"]), "--symbol", "BTCUSDT"),
                ("scan", "--stage", "S3_PLAN_A", "--radar-v2")):
        proc = _product_command("quant_core.cli", state, *cmd)
        assert proc.returncode == 2, proc.stdout
        assert json.loads(proc.stderr)["error"] == "S9_B2_WRITER_DISABLED"
    with pytest.raises(SourceBlocked, match="S9_B2_WRITER_DISABLED"):
        core_cli.evaluate(state, newer["scan"])
    assert decision_path.read_bytes() == journal_before
    assert not (state / "bridge_outbox.sqlite").exists()


@pytest.mark.parametrize("fault", [
    "deleted", "partial", "duplicate", "mode", "link", "hardlink", "alias", "missing-shadow",
])
def test_g1c_active_binding_fault_never_falls_back(tmp_path, fault):
    env = _build_s9_product_env(tmp_path, product_activation=True)
    state = env["legacy_state"]
    marker = state / "s9-product.json"
    expected = "S9_ACTIVATION_INVALID"
    if fault == "deleted":
        marker.unlink()
        expected = "S9_ACTIVATION_MISSING"
    elif fault == "partial":
        marker.write_text('{"schema":"QUANT_S9_PRODUCT_ACTIVATION_V1"}')
    elif fault == "duplicate":
        marker.write_text('{"schema":"QUANT_S9_PRODUCT_ACTIVATION_V1","schema":"duplicate"}')
    elif fault == "mode":
        marker.chmod(0o644)
        expected = "PROTECTED_SCOPE_PERMISSIONS"
    elif fault == "link":
        target = state / "copied.json"
        marker.rename(target)
        marker.symlink_to(target)
        expected = "PROTECTED_SCOPE_OPEN_FAILED"
    elif fault == "hardlink":
        os.link(marker, state / "duplicate-inode.json")
        expected = "PROTECTED_SCOPE_PERMISSIONS"
    elif fault == "alias":
        data = json.loads(marker.read_bytes())
        atomic_publish_json(marker, data | {"selection_path": data["approval_path"]}, mode=0o600)
        expected = "S9_ACTIVATION_PATH_ALIAS"
    else:
        env["shadow_root"].rmdir()
        expected = "S9_SHADOW_ROOT_MISSING"
    for module, args in (
        ("quant_core.cli", ("scan", "--stage", "S3_PLAN_A", "--radar-v2")),
        ("quant_agent_bridge.cli", ("query", "--kind", "latest")),
    ):
        response = _product_command(module, state, *args)
        assert response.returncode == 2, response.stdout
        assert json.loads(response.stderr)["error"] == expected, response.stderr
    assert not (state / "decision.sqlite").exists()
    assert not (state / "bridge_outbox.sqlite").exists()


def test_g1c_stale_product_preserves_explicit_audit(tmp_path):
    stale_ms = time.time_ns() // 1_000_000 - 300_000
    env = _build_s9_product_env(tmp_path, product_activation=True, cycle_ms=stale_ms)
    cycle = env["runtime"].run_cycle(env["cycle_ms"], now_utc=datetime.now(UTC))
    state, card_id = env["legacy_state"], cycle.production_card_ids[0]
    current = _product_command("quant_agent_bridge.cli", state, "query", "--kind", "card", "--card-id", card_id)
    assert current.returncode == 2
    assert json.loads(current.stderr)["error"] == "S9_CURRENT_CYCLE_STALE"
    audit = _product_command("quant_agent_bridge.cli", state, "query", "--kind", "card",
                             "--card-id", card_id, "--audit-history")
    assert audit.returncode == 0, audit.stderr
    assert json.loads(audit.stdout)["card_id"] == card_id


def _recurrence_fixture(state, artifacts, tmp_path):
    timer = tmp_path / "quant-s6-radar.timer"
    timer.write_bytes((RADAR_DIR / "quant-s6-radar.timer.in").read_bytes())
    approval = tmp_path / "owner-recurrence-v2.json"
    doc = json.loads((RADAR_DIR / "owner-approved.example.json").read_bytes())
    doc.update(
        approved_destination=APPROVED_DEST, revoked=False, valid_from_utc="2026-01-01T00:00:00Z",
        valid_until_utc="2027-01-01T00:00:00Z", config_sha256=artifacts["config_sha256"],
        release_manifest_sha256=artifacts["release_manifest_sha256"],
        feishu_config_sha256=artifacts["feishu_config_sha256"],
    )
    atomic_publish_json(approval, doc, mode=0o600)
    policy = run_radar.load_sibling("cadence_policy")

    def loaded(args):
        fields = {
            "LoadState": "loaded", "FragmentPath": str(timer), "DropInPaths": "", "NeedDaemonReload": "no",
            "TimersCalendar": "{ OnCalendar=" + policy.CALENDAR + " ; next_elapse=fixture }",
            "TimersMonotonic": "", "Unit": "quant-s6-radar.service", "Persistent": "no",
            "AccuracyUSec": "1s", "RandomizedDelaySec": "0", "RandomizedDelayUSec": "0",
        }
        return subprocess.CompletedProcess(args, 0, "\n".join(f"{k}={v}" for k, v in fields.items()), "")

    def release_verified(path, pin):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == pin

    return {
        "state_dir": state, "timer_unit_path": timer, "approval_path": approval,
        "release_manifest_path": artifacts["release_manifest_path"], "systemd_runner": loaded,
        "expected_uid": os.geteuid(), "release_verifier": release_verified,
    }


@pytest.mark.parametrize("mode", ["delivery", "restart", "pre-claim-revoke", "post-claim-revoke"])
def test_g1c_real_radar_main_owns_scan_and_bridge_subprocess(mode, tmp_path, feishu_test_certs, monkeypatch, capsys):
    import loopback

    from quant_core.reader import CoreJournalReader
    from quant_core.strategy_journal_v2 import CycleReceiptReaderV2, cycle_receipt_store_path
    from quant_transport import clock as system_clock
    from quant_transport.scope import default_personal_config

    # A deterministic synthetic four-hour cadence slot exercises real summary selection.
    tick = time.time_ns() // 1_000_000 // 14_400_000 * 14_400_000
    mono_start = time.monotonic_ns()
    def wall_ns():
        return (tick + 20_000) * 1_000_000 + time.monotonic_ns() - mono_start

    def now():
        return datetime.fromtimestamp(wall_ns() / 1_000_000_000, tz=UTC)

    monkeypatch.setattr(system_clock, "time", SimpleNamespace(time_ns=wall_ns, monotonic_ns=time.monotonic_ns))
    # The venue helper samples once to pick a candle interior. Its later samples
    # use the same artificial wall as the ledger, with real elapsed time.
    wall_samples = iter(((tick + 150_000) * 1_000_000,))
    monkeypatch.setattr(loopback, "time", SimpleNamespace(
        time_ns=lambda: next(wall_samples, None) or wall_ns(), monotonic=time.monotonic, sleep=time.sleep,
    ))
    pki_dir = _private_dir(tmp_path / "test-pki")
    venue_ca, leaves = loopback.certificates(pki_dir)
    original_context = ssl.create_default_context

    def trust_scratch_venue():
        context = original_context()
        context.load_verify_locations(cafile=venue_ca)
        return context

    monkeypatch.setattr(ssl, "create_default_context", trust_scratch_venue)

    def revoke_at_token():
        atomic_publish_json(arts["approval_path"], arts["approval_doc"] | {"revoked": True}, mode=0o600)

    with loopback.serve_venue(leaves["good"], keep_alive=True) as venue, \
            loopback.serve_proxy(venue.server_address[1]) as proxy, \
            _mock_feishu(feishu_test_certs, on_token=revoke_at_token if mode == "pre-claim-revoke" else None) as (
                feishu_url, feishu_calls,
            ):
        state = _private_dir(tmp_path / "state")
        shadow = _private_dir(_private_dir(radar_state_path(state)) / "s9")
        arts = _write_s9_artifacts(tmp_path / "s9-config", feishu_base_url=feishu_url)
        config = default_personal_config() | {
            "transport_profile": {"mode": "EXPLICIT_LOCAL_PROXY",
                                  "proxy_uri": f"http://127.0.0.1:{proxy.server_address[1]}"},
        }
        arts["config_sha256"] = atomic_publish_json(arts["config_path"], config, mode=0o600)
        arts["approval_doc"]["config_sha256"] = arts["config_sha256"]
        atomic_publish_json(arts["approval_path"], arts["approval_doc"], mode=0o600)
        _activate_product(state, arts)
        runner_args = _recurrence_fixture(state, arts, tmp_path)
        calls = []
        child_errors = []
        child_env = _worktree_env() | {"SSL_CERT_FILE": str(feishu_test_certs[0])}
        child_code = """
import json, sys
from datetime import datetime
from types import SimpleNamespace
from pathlib import Path
from quant_agent_bridge import cli, feishu_sender, s9_publication
from quant_agent_bridge.outbox import Outbox
from quant_core.strategy_selection import atomic_publish_json
class FixtureDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(int(sys.argv[1]) / 1000, tz)
cli.datetime = s9_publication.datetime = FixtureDatetime
feishu_sender.time = SimpleNamespace(time_ns=lambda: int(sys.argv[1]) * 1_000_000)
if sys.argv[2] == "revoke":
    claim_original = Outbox.claim
    approval_path = Path(sys.argv[3])
    def claim(self, key):
        result = claim_original(self, key)
        atomic_publish_json(approval_path, json.loads(approval_path.read_bytes()) | {"revoked": True}, mode=0o600)
        return result
    Outbox.claim = claim
raise SystemExit(cli.main(sys.argv[4:]))
"""
        def bridge_call(*cmd, revoke=False, check=True):
            assert cmd[0] == "quant-bridge", "enabled Radar must never call the legacy quant scan"
            calls.append(cmd)
            proc = subprocess.run(
                [sys.executable, "-c", child_code, str(int(now().timestamp() * 1000)), "revoke" if revoke else "plain",
                 str(arts["approval_path"]), *cmd[1:]],
                env=child_env, capture_output=True, text=True, check=False, timeout=45,
            )
            if proc.returncode:
                child_errors.append(proc.stderr)
            if check:
                proc.check_returncode()
            return proc

        def dispatch(*cmd):
            return json.loads(bridge_call(*cmd, revoke=mode == "post-claim-revoke").stdout)

        recurrence = run_radar.run_recurrence

        def fixture_recurrence(*, timer_unit_path):
            assert timer_unit_path == runner_args["timer_unit_path"]
            return recurrence(**runner_args, clock=now, call=dispatch)

        monkeypatch.setattr(run_radar, "run_recurrence", fixture_recurrence)
        main_args = ["--expected-cadence", "15m-5m", "--timer-unit",
                     str(runner_args["timer_unit_path"]), "--verify-systemd-timer"]
        if mode == "restart":
            run_cycle = StrategyRuntime.run_cycle

            def interrupted(self, *args, **kw):
                def stop():
                    raise RuntimeError("synthetic interruption before ETH commit")
                return run_cycle(self, *args, **kw, before_commit_hooks={("B2_TREND_SETUP_V1", "1", "ETHUSDT"): stop})

            with monkeypatch.context() as crash:
                crash.setattr(StrategyRuntime, "run_cycle", interrupted)
                assert run_radar.main(main_args) == 1
            failed = json.loads(capsys.readouterr().out)
            assert failed["scan"] == "FAILED_RESERVED", failed
            reader = CycleReceiptReaderV2(cycle_receipt_store_path(shadow))
            pending = reader.latest_unresolved_cycle()
            assert pending["status"] == "CYCLE_PARTIAL_HALTED"
            hidden = bridge_call("quant-bridge", "query", "--state", str(state), "--kind", "latest", check=False)
            assert json.loads(hidden.stderr)["error"] == "S9_CYCLE_NOT_PUBLISHABLE"
            calls.clear()
            assert run_radar.main(main_args) == 0
            recovered = json.loads(capsys.readouterr().out)
            assert recovered["scan"] == "CYCLE_RECOVERED_COMPLETED", recovered
            assert recovered["s9_cycle_id"] == pending["cycle_id"]
            assert reader.latest_unresolved_cycle() is None
            assert not calls and not feishu_calls
        else:
            expected_exit = int(mode.endswith("-revoke"))
            exit_code = run_radar.main(main_args)
            result = json.loads(capsys.readouterr().out)
            assert exit_code == expected_exit, (result["delivery"], child_errors, result.get("s9_error"))
            assert result["scan"] == "PUBLISHED" and result["analysis"] == "NOT_AUTHORIZED", result
            assert len(result["cards"]) == 3 and result["attempts"] == 39
            assert calls and all("--s9-cycle-id" in call for call in calls)
            cards = CoreJournalReader(state / "decision.sqlite").cards()
            assert {card["card_id"] for card in cards} == set(result["cards"])
            assert {card["evaluation_receipt"]["source_scan_id"] for card in cards} == {1}
            reader = CycleReceiptReaderV2(cycle_receipt_store_path(shadow))
            current = reader.latest_for_cycle(result["s9_cycle_id"])
            assert current["status"] == "CYCLE_COMPLETED"
            assert current["receipt_id"] == result["s9_cycle_receipt_id"]
            assert current["production_card_ids_deduped"] == result["cards"]
            assert current["boundary_identity"]["cycle_ms"] > tick
            assert current["boundary_identity"]["bar_cutoff_ms"] // 300_000 * 300_000 == tick
            first = result["delivery"][0]
            if mode.endswith("-revoke"):
                assert [call[0] for call in feishu_calls] == [feishu_sender.TOKEN_PATH]
                card = next(card for card in cards if card["card_id"] == first["card_id"])
                key = DeliveryKey(card["card_id"], APPROVED_DEST, digest(card))
                outbox = Outbox(state)
                if mode == "post-claim-revoke":
                    assert first["state"] == "FAILED"
                    atomic_publish_json(arts["approval_path"], arts["approval_doc"], mode=0o600)
                    repeated = bridge_call(*calls[0], check=False)
                    assert repeated.returncode == 0, repeated.stderr
                    assert json.loads(repeated.stdout)["status"] == "FAILED"
                    assert len(feishu_calls) == 1
                else:
                    assert first["state"] == "UNKNOWN_DELIVERY"
                    assert outbox.prior_result(key) is None
            else:
                assert first["state"] == "SENT"
                posts = [body for path, _, body in feishu_calls if "/messages?" in path]
                assert len(posts) == len(result["delivery"]) == 3
                card = next(card for card in cards if card["card_id"] == first["card_id"])
                assert posts[0]["uuid"] == DeliveryKey(card["card_id"], APPROVED_DEST, digest(card)).provider_uuid()
                repeated = bridge_call(*calls[0])
                assert json.loads(repeated.stdout)["status"] == "ALREADY_SENT"
                mismatch = list(calls[0])
                mismatch[mismatch.index("--expected-receive-id") + 1] = "oc_wrong_scratch_destination"
                denied = bridge_call(*mismatch, check=False)
                assert json.loads(denied.stderr)["error"] == "FEISHU_DESTINATION_MISMATCH"
                replayed = bridge_call("quant-bridge", "query", "--kind", "replay", "--state", str(state),
                                       "--card-id", first["card_id"])
                assert json.loads(replayed.stdout)["status"] == "REPLAY_MATCH"
                assert len(feishu_calls) == 6
        assert len(venue.records) == 39
        assert len(proxy.records) >= 1
        assert not (radar_state_path(state) / "analysis.sqlite").exists()
