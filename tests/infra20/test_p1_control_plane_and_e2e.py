"""P1-B backend control plane, pairing security, warmup hydration, and full E2E lifecycle tests."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import urllib.request
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.execution_worker import ExecutionWorker
from quant_api.exogenous_feed import EXOGENOUS_SCHEMA_VERSION, S2ExogenousCollector
from quant_api.feed_v2.parsers import FEATURE_CACHE_DB
from quant_api.feed_v2.store import HourlyFeatureCacheV2
from quant_api.push.notifier import OfflineNoopPushAdapter, PushNotifier
from quant_api.terminal_store import TerminalStore
from quant_api.worker.warmup import WarmupInsufficientError

from quant_core.manifest import ManifestStore, StrategyCatalogEntry
from quant_core.plugins.composite import COMPOSITE_STRATEGY_ID, CompositePortfolioPlugin
from quant_core.portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    HourlyFeatureBarV2,
)
from quant_core.strategy_contracts import HOUR_MS, StrategyContractError
from quant_core.strategy_v2 import CrossAssetFrameV2
from quant_runtime import cli

REPO_ROOT = Path(__file__).resolve().parents[2]
API_TOKEN = "p1-test-owner-token-20261226-xyz"
BASE_MS = 1_704_067_200_000  # 2024-01-01T00:00:00Z (strictly pre-Holdout)
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")

_OPPOSITE_STUB_CODE = """
from decimal import Decimal
from quant_core.portfolio_v2 import PORTFOLIO_STATE_SYMBOL, PortfolioTargetDecisionV2
from quant_core.strategy_v2 import ExecutionPolicyHint, StrategyStateV2

class OppositeStubPlugin:
    def __init__(self, manifest):
        self._manifest = manifest

    @property
    def manifest_v2(self):
        return self._manifest

    def initial_state(self, cycle_ms):
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=cycle_ms,
            payload={"bar_count": 0},
        )

    def evaluate_portfolio_v2(self, frame, *, state=None, positions=None, equity_usdt=None, filter_specs=None):
        st = state or self.initial_state(0)
        n_new = max((len(frame.bars.get(s, {}).get("1h", ())) for s in self._manifest.symbols), default=1)
        prev_bc = int(st.payload.get("bar_count", 0))
        new_bc = prev_bc + n_new
        # Deliberately emit opposite BTC direction (-0.80) and +0.60 ETH so netting executes cleanly.
        w_map = {"BTCUSDT": Decimal("-0.80"), "ETHUSDT": Decimal("0.60"), "SOLUSDT": Decimal("0.20")}
        nxt = st.with_payload({"bar_count": new_bc}, updated_ms=frame.cycle_ms)
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.cycle_ms,
            target_weights=w_map,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            catastrophe_stops={},
            execution_hint=ExecutionPolicyHint("TAKER"),
            next_state=nxt,
        )
"""


def _register_opposite_def3m(state_root: Path, *, warmup_1h: int = 24) -> CandidateManifestV2:
    folder = state_root / "manifests" / "SP2_DEFENSIVE_RB5_R1B_3M"
    folder.mkdir(parents=True, exist_ok=True)
    plugin_path = folder / "def3m_stub.py"
    plugin_path.write_text(_OPPOSITE_STUB_CODE, encoding="utf-8")
    art_sha = hashlib.sha256(plugin_path.read_bytes()).hexdigest()
    manifest = CandidateManifestV2.build(
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        strategy_version="1.0.0",
        plugin_module="def3m_stub.py",
        plugin_class="OppositeStubPlugin",
        symbols=SYMBOLS,
        warmup_bars={"1h": warmup_1h, "5m": 12},
        parameters={},
        execution_profile=ExecutionProfileSpecV2(),
        catastrophe_stop=CatastropheStopSpecV2(
            floor_pct=Decimal("0.20"),
            atr_24h_mult=Decimal("3"),
            max_distance_pct=Decimal("0.25"),
            liquidation_safety_fraction=Decimal("0.60"),
        ),
        governance_ceiling="ELIGIBLE_ALLOWED",
        artifact_sha256=art_sha,
    )
    (folder / "candidate_manifest.json").write_text(manifest.to_json() + "\n", encoding="utf-8")
    ManifestStore(state_root).register_strategy(
        StrategyCatalogEntry(
            strategy_id=manifest.strategy_id,
            strategy_version=manifest.strategy_version,
            manifest_path="SP2_DEFENSIVE_RB5_R1B_3M/candidate_manifest.json",
            qualification="QUALIFIED",
            mode="INACTIVE",
            allocation=Decimal("0"),
            dev_metrics={"net": "18.24", "sharpe": "1.61", "drawdown": "-6.42"},
            spec_sha256=manifest.spec_sha256,
            artifact_sha256=manifest.artifact_sha256,
            governance_ceiling="ELIGIBLE_ALLOWED",
        )
    )
    return manifest


def _seed_feature_and_s2_cache(state_root: Path, *, num_hours: int = 30) -> int:
    """Seed local HourlyFeatureCacheV2 (strictly pre-Holdout) with rising closes so example_v1 fires LONG."""
    cache = HourlyFeatureCacheV2(state_root / FEATURE_CACHE_DB)
    bars_by_sym: dict[str, list[HourlyFeatureBarV2]] = {s: [] for s in SYMBOLS}
    bases = {"BTCUSDT": Decimal("60000"), "ETHUSDT": Decimal("3000"), "SOLUSDT": Decimal("150")}
    for i in range(num_hours):
        o_ms = BASE_MS + i * HOUR_MS
        e_ms = o_ms + HOUR_MS
        factor = Decimal("1") + Decimal("0.005") * Decimal(i)
        for sym in SYMBOLS:
            p = (bases[sym] * factor).quantize(Decimal("0.01"))
            bars_by_sym[sym].append(
                HourlyFeatureBarV2(
                    open_ms=o_ms,
                    end_ms=e_ms,
                    open=p,
                    high=p + Decimal("1"),
                    low=p - Decimal("1"),
                    close=p,
                    volume=Decimal("100"),
                    quote_volume=p * Decimal("100"),
                    taker_buy_volume=Decimal("50"),
                    taker_sell_volume=Decimal("50"),
                    rv_5m=Decimal("0.0001"),
                    up_rv_5m=Decimal("0.00005"),
                    dn_rv_5m=Decimal("0.00005"),
                    prem_mean=Decimal("0.0001"),
                    source={"finality": "COMPLETE", "gk_5m": "0.00008"},
                )
            )
    cache.upsert_bars_batch(bars_by_sym)
    cutoff_ms = BASE_MS + num_hours * HOUR_MS

    s2_path = state_root / "exogenous" / "s2_cache.json"
    s2_path.parent.mkdir(parents=True, exist_ok=True)
    s2_doc = {
        "schema_version": EXOGENOUS_SCHEMA_VERSION,
        "updated_ms": cutoff_ms,
        "series": {
            "qqq": [{"available_ms": cutoff_ms - HOUR_MS, "fetched_ms": cutoff_ms - HOUR_MS, "value": "420"}],
            "stablecoin_supply": [{"available_ms": cutoff_ms - HOUR_MS, "fetched_ms": cutoff_ms - HOUR_MS, "value": "150000000000"}],
            "btc_etf_net_flow_musd": [{"available_ms": cutoff_ms - HOUR_MS, "fetched_ms": cutoff_ms - HOUR_MS, "value": "120"}],
        },
        "source_status": {},
        "macro_calendar": [],
    }
    s2_path.write_text(json.dumps(s2_doc), encoding="utf-8")
    _ = S2ExogenousCollector
    return cutoff_ms


def _single_bar_frame(cutoff_ms: int, *, prices: dict[str, Decimal] | None = None) -> CrossAssetFrameV2:
    px = prices or {"BTCUSDT": Decimal("69000"), "ETHUSDT": Decimal("3450"), "SOLUSDT": Decimal("172.50")}
    bars: dict[str, dict[str, tuple[HourlyFeatureBarV2, ...]]] = {}
    for sym in SYMBOLS:
        p = px[sym]
        bars[sym] = {
            "1h": (
                HourlyFeatureBarV2(
                    open_ms=cutoff_ms - HOUR_MS,
                    end_ms=cutoff_ms,
                    open=p,
                    high=p + Decimal("1"),
                    low=p - Decimal("1"),
                    close=p,
                    volume=Decimal("100"),
                    quote_volume=p * Decimal("100"),
                    taker_buy_volume=Decimal("50"),
                    taker_sell_volume=Decimal("50"),
                    rv_5m=Decimal("0.0001"),
                    up_rv_5m=Decimal("0.00005"),
                    dn_rv_5m=Decimal("0.00005"),
                    prem_mean=Decimal("0.0001"),
                    source={"finality": "COMPLETE", "gk_5m": "0.00008"},
                ),
            )
        }
    return CrossAssetFrameV2(
        generation_id="1" * 64,
        cycle_ms=cutoff_ms,
        bar_cutoff_ms=cutoff_ms,
        symbols=SYMBOLS,
        evidence_lane="SYNTHETIC",
        source_origin="test",
        source_publication_sha256="2" * 64,
        bars=bars,
    )


def test_pairing_security_ttl_capacity_burn_and_rate_limit(tmp_path: Path) -> None:
    now_box = [BASE_MS]
    cfg = Config(tmp_path, api_token=API_TOKEN, require_auth=True, trade_mode="DISABLED")
    app = create_app(cfg, now=lambda: now_box[0], push_adapter=OfflineNoopPushAdapter())
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {API_TOKEN}"}

    # Unauthenticated pair creation fails closed.
    assert client.post("/v1/auth/pair", json={"ttl_sec": 120}).status_code == 401
    # TTL out of range fails closed.
    assert client.post("/v1/auth/pair", json={"ttl_sec": 0}, headers=hdr).status_code == 422
    assert client.post("/v1/auth/pair", json={"ttl_sec": 301}, headers=hdr).status_code == 422

    # Valid code created without raw token leak, exchanged once, then burned (410).
    res = client.post("/v1/auth/pair", json={"ttl_sec": 10}, headers=hdr)
    assert res.status_code == 201
    body = res.json()
    assert API_TOKEN not in json.dumps(body)
    code = body["code"]
    ex1 = client.post("/v1/auth/pair/exchange", json={"code": code})
    assert ex1.status_code == 200 and ex1.json()["token"] == API_TOKEN
    ex2 = client.post("/v1/auth/pair/exchange", json={"code": code})
    assert ex2.status_code == 410

    # Expired code returns 410.
    exp_code = client.post("/v1/auth/pair", json={"ttl_sec": 5}, headers=hdr).json()["code"]
    now_box[0] += 5_000  # expires_at_ms is exclusive
    assert client.post("/v1/auth/pair/exchange", json={"code": exp_code}).status_code == 410

    # Capacity bounded to 16 active codes.
    codes = []
    for _ in range(16):
        r = client.post("/v1/auth/pair", json={"ttl_sec": 60}, headers=hdr)
        assert r.status_code == 201
        codes.append(r.json()["code"])
    assert client.post("/v1/auth/pair", json={"ttl_sec": 60}, headers=hdr).status_code == 429

    # Brute-force failure guard returns 429 after 10 bad attempts.
    for _ in range(10):
        assert client.post("/v1/auth/pair/exchange", json={"code": "wrong_code_1234"}).status_code == 401
    assert client.post("/v1/auth/pair/exchange", json={"code": "wrong_code_1234"}).status_code == 429


def test_shadow_toggle_allowed_in_disabled_simulation_and_live_pilot_and_hold_rejected(
    tmp_path: Path,
) -> None:
    # LIVE_OWNER_CONFIRMED remains hard-blocked in API Config (J4_HOLD).
    with pytest.raises(ValueError, match="INVALID_TRADE_MODE"):
        Config(tmp_path, trade_mode="LIVE_OWNER_CONFIRMED")  # type: ignore[arg-type]

    hdr = {"Authorization": f"Bearer {API_TOKEN}"}
    for idx, mode in enumerate(("DISABLED", "LIVE_PILOT", "SIMULATION")):
        mode_root = tmp_path / mode.lower()
        _register_opposite_def3m(mode_root)
        cfg = Config(mode_root, api_token=API_TOKEN, require_auth=True, trade_mode="DISABLED")
        if mode == "SIMULATION":
            cfg = Config(mode_root, api_token=API_TOKEN, require_auth=True, trade_mode="SIMULATION")
        elif mode == "LIVE_PILOT":
            # Verify LIVE_PILOT trade_mode gate on app route without bypassing Config invariant.
            object.__setattr__(cfg, "trade_mode", "LIVE_PILOT")
        app = create_app(
            cfg,
            now=lambda offset=idx: BASE_MS + offset * 1000,
            push_adapter=OfflineNoopPushAdapter(),
        )
        client = TestClient(app)

        ops = client.get("/v1/ops", headers=hdr).json()
        assert ops["freshness_status"] == "AVAILABLE"
        assert len(ops["strategy_catalog"]) >= 1
        assert ops["shadow_writable"] is True
        assert ops["strategy_writable"] is (mode == "SIMULATION")

        # Toggle INACTIVE -> SHADOW -> INACTIVE.
        r_on = client.post(
            "/v1/commands",
            headers=hdr,
            json={
                "idempotency_key": f"sh-on-{mode}",
                "command_type": "STRATEGY_SET_MODE",
                "strategy_id": "SP2_DEFENSIVE_RB5_R1B_3M",
                "target_mode": "SHADOW",
            },
        )
        assert r_on.status_code == 200 and r_on.json()["result"]["mode"] == "SHADOW"

        r_off = client.post(
            "/v1/commands",
            headers=hdr,
            json={
                "idempotency_key": f"sh-off-{mode}",
                "command_type": "STRATEGY_SET_MODE",
                "strategy_id": "SP2_DEFENSIVE_RB5_R1B_3M",
                "target_mode": "INACTIVE",
            },
        )
        assert r_off.status_code == 200 and r_off.json()["result"]["mode"] == "INACTIVE"

        # Active allocation changes remain forbidden outside SIMULATION.
        r_alloc = client.post(
            "/v1/commands",
            headers=hdr,
            json={
                "idempotency_key": f"alloc-{mode}",
                "command_type": "STRATEGY_SET_ALLOCATIONS",
                "allocations": {"SP2_DEFENSIVE_RB5_R1B_3M": "0.5"},
                "confirm": True,
            },
        )
        assert r_alloc.status_code == (200 if mode == "SIMULATION" else 403)

        # HOLD strategy always rejected fail-closed in every mode.
        r_hold = client.post(
            "/v1/commands",
            headers=hdr,
            json={
                "idempotency_key": f"hold-{mode}",
                "command_type": "STRATEGY_SET_MODE",
                "strategy_id": "SP2_ALPHA_SC4_R1B_3M",
                "target_mode": "SHADOW",
            },
        )
        assert r_hold.status_code == (409 if mode in ("DISABLED", "SIMULATION", "LIVE_PILOT") else 403)
        assert r_hold.json()["reason"] == "STRATEGY_ON_HOLD"


def test_warmup_insufficient_fails_closed(tmp_path: Path) -> None:
    insufficient_root = tmp_path / "insufficient"
    _register_opposite_def3m(insufficient_root, warmup_1h=24)
    ManifestStore(insufficient_root).set_allocations({"SP2_DEFENSIVE_RB5_R1B_3M": "1"})
    # Seed only 5 bars (< 24 required).
    _seed_feature_and_s2_cache(insufficient_root, num_hours=5)
    cfg = Config(insufficient_root, trade_mode="SIMULATION")
    with pytest.raises(WarmupInsufficientError, match="WARMUP_INSUFFICIENT"):
        ExecutionWorker(cfg, now=lambda: BASE_MS + 10 * HOUR_MS)

    # Completely missing market_features_v2.sqlite also fails closed before emitting weights.
    missing_root = tmp_path / "missing_cache"
    _register_opposite_def3m(missing_root, warmup_1h=24)
    ManifestStore(missing_root).set_allocations({"SP2_DEFENSIVE_RB5_R1B_3M": "1"})
    cfg_missing = Config(missing_root, trade_mode="SIMULATION")
    worker_missing = ExecutionWorker(cfg_missing, now=lambda: BASE_MS + 10 * HOUR_MS)
    assert ManifestStore(missing_root).load().reload_required
    with pytest.raises(WarmupInsufficientError, match="WARMUP_INSUFFICIENT"):
        worker_missing.run_portfolio_cycle(_single_bar_frame(BASE_MS + 10 * HOUR_MS))
    assert ManifestStore(missing_root).load().reload_required
    cutoff = _seed_feature_and_s2_cache(missing_root)
    worker_missing.now = lambda: cutoff + HOUR_MS
    worker_missing.run_portfolio_cycle(_single_bar_frame(cutoff + HOUR_MS))
    assert not ManifestStore(missing_root).load().reload_required


def test_full_e2e_example_v1_lifecycle_and_upgrade_rollback(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    app_root = tmp_path / "app"
    state_root = tmp_path / "state"
    src_copy = tmp_path / "src_repo"
    # Copy minimal installable repo layout for quant install/upgrade/rollback rehearsal.
    shutil.copytree(REPO_ROOT / "infrastructure/infra20", src_copy / "infrastructure/infra20")
    for proj in ("packages/quant_runtime", "packages/quant_transport", "packages/quant_core", "apps/quant_api"):
        dest = src_copy / proj
        dest.parent.mkdir(parents=True, exist_ok=True)
        (dest).mkdir()
        shutil.copyfile(REPO_ROOT / proj / "pyproject.toml", dest / "pyproject.toml")
        shutil.copytree(
            REPO_ROOT / proj / "src",
            dest / "src",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    # Minimal quant_research stub for dev profile release staging check.
    qr_dir = src_copy / "packages/quant_research"
    qr_dir.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "packages/quant_research/pyproject.toml", qr_dir / "pyproject.toml")
    (qr_dir / "src/quant_research").mkdir(parents=True)
    (qr_dir / "src/quant_research/__init__.py").write_text("", encoding="utf-8")

    monkeypatch.setenv("QUANT_API_TOKEN", API_TOKEN)
    monkeypatch.setenv("TRADE_MODE", "DISABLED")

    # 1. quant install --profile dev
    rc = cli.main(
        [
            "install",
            "--profile",
            "dev",
            "--root",
            str(app_root),
            "--state-root",
            str(state_root),
            "--repo-src",
            str(src_copy),
            "--json",
        ]
    )
    inst = json.loads(capsys.readouterr().out)
    assert rc == 0 and inst["ok"] is True
    pin1 = inst["current"]

    # 2. quant strategy release example_v1 (real subprocess release gate G1+G2+G3+J3 + -I -S -B)
    rc_rel = cli.main(
        [
            "strategy",
            "release",
            "example_v1",
            "--state-root",
            str(state_root),
            "--governance-ceiling",
            "ELIGIBLE_ALLOWED",
            "--json",
        ]
    )
    rel_out = json.loads(capsys.readouterr().out)
    assert rc_rel == 0, rel_out
    assert rel_out["gates"]["G1"] == "PASS" and rel_out["gates"]["J3"] == "PASS"

    # Register opposite-sign DEF-3M partner strategy (ELIGIBLE_ALLOWED).
    _register_opposite_def3m(state_root, warmup_1h=24)

    # Seed local HourlyFeatureCacheV2 + S2 cache (30 bars >= 24 warmup).
    cutoff_ms = _seed_feature_and_s2_cache(state_root, num_hours=30)

    # 3. Launch real loopback observer quant-api & verify `quant pair` + `/exchange`.
    cfg_obs = Config(state_root, api_token=API_TOKEN, require_auth=True, trade_mode="SIMULATION")
    obs_app = create_app(
        cfg_obs,
        now=lambda: cutoff_ms,
        push_adapter=OfflineNoopPushAdapter(),
        execution_worker=None,
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(obs_app, host="127.0.0.1", port=port, access_log=False, log_level="error"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    while not server.started:
        assert thread.is_alive()

    try:
        rc_pair = cli.main(["pair", "--base-url", base_url, "--ttl-sec", "60", "--json"])
        pair_out = json.loads(capsys.readouterr().out)
        assert rc_pair == 0 and pair_out["mode"] == "online"
        from urllib.parse import parse_qs, urlsplit

        code = parse_qs(urlsplit(pair_out["uri"]).query)["code"][0]
        req = urllib.request.Request(
            base_url + "/v1/auth/pair/exchange",
            data=json.dumps({"code": code}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            exchanged_token = json.loads(resp.read())["token"]
        assert exchanged_token == API_TOKEN

        hdr = {"Authorization": f"Bearer {exchanged_token}"}
        obs_client = TestClient(obs_app)

        # 4. Shadow toggle in SIMULATION.
        r_sh = obs_client.post(
            "/v1/commands",
            headers=hdr,
            json={
                "idempotency_key": "e2e-sh-1",
                "command_type": "STRATEGY_SET_MODE",
                "strategy_id": "example_v1",
                "target_mode": "SHADOW",
            },
        )
        assert r_sh.status_code == 200

        # 5. STRATEGY_SET_ALLOCATIONS: example_v1 50% + DEF-3M 50% -> reload_required=True!
        r_alloc = obs_client.post(
            "/v1/commands",
            headers=hdr,
            json={
                "idempotency_key": "e2e-alloc-1",
                "command_type": "STRATEGY_SET_ALLOCATIONS",
                "allocations": {"example_v1": "0.50", "SP2_DEFENSIVE_RB5_R1B_3M": "0.50"},
                "confirm": True,
            },
        )
        assert r_alloc.status_code == 200
        assert r_alloc.json()["result"]["reload_required"] is True
        assert obs_client.get("/v1/ops", headers=hdr).json()["reload_required"] is True

        # 6. Clean worker restart -> automatic causal warmup hydration clears reload_required!
        term_store = TerminalStore(cfg_obs.terminal_db)
        worker = ExecutionWorker(
            cfg_obs,
            now=lambda: cutoff_ms,
            notifier=PushNotifier(term_store, OfflineNoopPushAdapter(), lambda: cutoff_ms),
            initial_cash=Decimal("10000"),
        )
        assert worker.loaded_primary is not None
        assert worker.loaded_primary.strategy_id == COMPOSITE_STRATEGY_ID
        assert isinstance(worker.loaded_primary.plugin, CompositePortfolioPlugin)
        assert ManifestStore(state_root).load().reload_required is False
        assert obs_client.get("/v1/ops", headers=hdr).json()["reload_required"] is False

        # Run cycle 1: single new 1h bar -> relies on hydrated warmup state!
        next_ms = cutoff_ms + HOUR_MS
        worker.now = lambda: next_ms
        cyc = worker.run_portfolio_cycle(_single_bar_frame(next_ms))
        assert cyc.gross_leverage_after <= DEFAULT_MAX_GROSS_LEVERAGE
        assert cyc.uncovered_protection_qty == Decimal("0")
        # Opposite-sign BTC netting: example_v1 wants +0.50*0.50=+0.25, DEF-3M wants -0.80*0.50=-0.40 -> net -0.15!
        assert worker.rebalancer is not None
        tgt = worker.rebalancer.latest_decision["target_weights"]  # type: ignore[index]
        assert Decimal(tgt["BTCUSDT"]) == Decimal("-0.15")
        # ETH both long: +0.25 + +0.30 = +0.55
        assert Decimal(tgt["ETHUSDT"]) == Decimal("0.55")

        # A rejected flatten cannot advance the virtual state or persist a pause.
        before = worker.rebalancer.state.state_sha256
        with monkeypatch.context() as patcher:
            patcher.setattr(worker.rebalancer, "filter_resolver", lambda symbol, now: None)
            blocked = worker.execute_command(
                command_id="exit-blocked",
                idempotency_key="exit-blocked",
                command_type="STRATEGY_SET_MODE",
                payload={"strategy_id": "example_v1", "target_mode": "FLATTEN_AND_PAUSE", "confirm": True},
            )
        assert blocked["accepted"] is False and blocked["status"] == "FLATTEN_FAULT"
        assert worker.rebalancer.state.state_sha256 == before
        assert ManifestStore(state_root).load().entry_by_id("example_v1").mode == "ACTIVE"

        # 7. PAUSE_NEW_ENTRIES immediate on example_v1 (sibling untouched).
        pause_res = worker.execute_command(
            command_id="e2e-pause-1",
            idempotency_key="e2e-pause-1",
            command_type="STRATEGY_SET_MODE",
            payload={"strategy_id": "example_v1", "target_mode": "PAUSE_NEW_ENTRIES"},
        )
        assert pause_res["accepted"] is True and pause_res["mode"] == "PAUSE_NEW_ENTRIES"
        assert worker.loaded_primary.plugin.get_child_modes(worker.rebalancer.state)["example_v1"] == "PAUSE_NEW_ENTRIES"
        assert worker.loaded_primary.plugin.get_child_modes(worker.rebalancer.state)["SP2_DEFENSIVE_RB5_R1B_3M"] == "ACTIVE"

        # 8. FLATTEN_AND_PAUSE via observer queue -> truthful 202 PENDING -> worker poll -> PROCESSED!
        r_flat = obs_client.post(
            "/v1/commands",
            headers=hdr,
            json={
                "idempotency_key": "e2e-flat-1",
                "command_type": "STRATEGY_SET_MODE",
                "strategy_id": "example_v1",
                "target_mode": "FLATTEN_AND_PAUSE",
                "confirm": True,
            },
        )
        assert r_flat.status_code == 202
        assert r_flat.json()["command_status"] == "PENDING"
        assert r_flat.json()["result"]["status"] == "QUEUED_FOR_WORKER"

        worker.now = lambda: next_ms + 5000
        polled = worker.poll_terminal_commands(term_store)
        assert len(polled) == 1
        assert polled[0]["accepted"] is True
        assert polled[0]["status"] == "FLATTENED_AND_PAUSED"
        # After example_v1 flattened, only DEF-3M remains (BTC=-0.40, ETH=+0.30, SOL=+0.10)!
        after_tgt = worker.rebalancer.latest_decision["target_weights"]  # type: ignore[index]
        assert Decimal(after_tgt["BTCUSDT"]) == Decimal("-0.40")
        assert Decimal(after_tgt["ETHUSDT"]) == Decimal("0.30")
        assert Decimal(after_tgt["SOLUSDT"]) == Decimal("0.10")
        assert worker.engine.total_uncovered_protection_qty() == Decimal("0")

        # 9. Restart zero-drift verification.
        saved_state_sha = worker.rebalancer.state.state_sha256  # type: ignore[union-attr]
        saved_pos = dict(worker.engine.positions)
        worker2 = ExecutionWorker(
            cfg_obs,
            now=lambda: next_ms + 10_000,
            initial_cash=Decimal("10000"),
        )
        assert worker2.rebalancer is not None
        assert worker2.rebalancer.state.state_sha256 == saved_state_sha  # type: ignore[union-attr]
        assert worker2.engine.positions == saved_pos
        assert worker2.engine.total_uncovered_protection_qty() == Decimal("0")
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()

    # 10. quant upgrade & rollback preserving DELETE journal SQLite DBs.
    (src_copy / "apps/quant_api/src/quant_api/__init__.py").write_text(
        '"""QUANT API."""\n__version__ = "1.3.0"\n# v2\n', encoding="utf-8"
    )
    rc_up = cli.main(
        ["upgrade", "--root", str(app_root), "--target", str(src_copy), "--skip-health", "--json"]
    )
    up_out = json.loads(capsys.readouterr().out)
    assert rc_up == 0 and up_out["previous"] == pin1 and up_out["current"] != pin1
    rc_rb = cli.main(["rollback", "--root", str(app_root), "--skip-health", "--json"])
    rb_out = json.loads(capsys.readouterr().out)
    assert rc_rb == 0 and rb_out["current"] == pin1
    for db_rel in ("terminal/terminal_app.sqlite", "execution/trade_execution.sqlite"):
        db_file = state_root / db_rel
        assert db_file.is_file()
        with closing(sqlite3.connect(db_file)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert os.environ.get("TRADE_MODE") == "DISABLED"
    _ = subprocess


def test_auth_pair_no_store_headers_and_strict_ttl_bool_rejected(tmp_path: Path) -> None:
    cfg = Config(
        state_root=tmp_path,
        require_auth=True,
        api_token="tok-nostore-0123456789abcdef",
        trade_mode="DISABLED",
    )
    app = create_app(cfg, now=lambda: BASE_MS)
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.api_token}"}

    r_bool = client.post("/v1/auth/pair", headers=hdr, json={"ttl_sec": True})
    assert r_bool.status_code == 422

    r_ok = client.post("/v1/auth/pair", headers=hdr, json={"ttl_sec": 60})
    assert r_ok.status_code == 201
    assert r_ok.headers.get("cache-control") == "no-store"

    r_ex = client.post("/v1/auth/pair/exchange", json={"code": r_ok.json()["code"]})
    assert r_ex.status_code == 200
    assert r_ex.headers.get("cache-control") == "no-store"

    r_gone = client.post("/v1/auth/pair/exchange", json={"code": r_ok.json()["code"]})
    assert r_gone.status_code == 410
    assert r_gone.headers.get("cache-control") == "no-store"


def test_warmup_s2_hydration_is_strictly_causal_per_bar(tmp_path: Path) -> None:
    """Every hydrated warmup bar must receive an S2 snapshot with as_of_ms <= bar_end_ms."""
    from quant_api.exogenous.cache import EXOGENOUS_SCHEMA_VERSION
    from quant_api.exogenous_feed import CACHE_REL_PATH
    from quant_api.feed_v2.store import HourlyFeatureCacheV2
    from quant_api.worker.warmup import FEATURE_CACHE_DB, hydrate_active_plugin_warmup

    from quant_core.manifest_loader import ManifestLoader
    from quant_core.portfolio_v2 import CandidateManifestV2, HourlyFeatureBarV2

    plugin_dir = tmp_path / "manifests" / "s2_causal_probe"
    plugin_dir.mkdir(parents=True)
    plugin_file = plugin_dir / "s2_probe.py"
    plugin_file.write_text(
        '''
from decimal import Decimal
from quant_core.portfolio_v2 import (
    EXOGENOUS_S2_CONTEXT_KEY, PORTFOLIO_STATE_SYMBOL, CandidateManifestV2,
    PortfolioTargetDecisionV2, S2SnapshotV2,
)
from quant_core.strategy_v2 import StrategyStateV2

class ProbePlugin:
    def __init__(self, manifest: CandidateManifestV2) -> None:
        self._manifest = manifest

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._manifest

    def initial_state(self, cycle_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=cycle_ms,
            payload={"bar_count": 0, "seen_as_of": [], "seen_vals": []},
        )

    def evaluate_portfolio_v2(self, frame, *, state=None, positions=None, equity_usdt=None, filter_specs=None):
        st = state or self.initial_state(0)
        snap = S2SnapshotV2.from_context_payload(frame.context)
        assert snap is not None and snap.as_of_ms <= frame.bar_cutoff_ms
        pts = snap.series.get("qqq", ())
        latest_val = str(pts[-1].value) if pts else "NONE"
        seen_as_of = list(st.payload["seen_as_of"]) + [snap.as_of_ms]
        seen_vals = list(st.payload["seen_vals"]) + [latest_val]
        ns = st.with_payload(
            {"bar_count": int(st.payload["bar_count"]) + 1, "seen_as_of": seen_as_of, "seen_vals": seen_vals},
            updated_ms=frame.cycle_ms,
        )
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.cycle_ms,
            target_weights={"BTCUSDT": Decimal("0")},
            catastrophe_stops={},
            next_state=ns,
        )
''',
        encoding="utf-8",
    )
    from quant_core.manifest_loader import compute_file_sha256

    manifest = CandidateManifestV2.build(
        strategy_id="s2_causal_probe",
        strategy_version="1.0.0",
        plugin_module="s2_probe.py",
        plugin_class="ProbePlugin",
        symbols=("BTCUSDT",),
        warmup_bars={"1h": 4},
        required_s2_series=("qqq",),
        parameters={},
        governance_ceiling="ELIGIBLE_ALLOWED",
        artifact_sha256=compute_file_sha256(plugin_file),
    )
    mpath = plugin_dir / "candidate_manifest.json"
    mpath.write_text(manifest.to_json() + "\n", encoding="utf-8")

    cache = HourlyFeatureCacheV2(tmp_path / FEATURE_CACHE_DB)
    bars = [
        HourlyFeatureBarV2(
            open_ms=BASE_MS + i * HOUR_MS,
            end_ms=BASE_MS + (i + 1) * HOUR_MS,
            open=Decimal("40000"),
            high=Decimal("40100"),
            low=Decimal("39900"),
            close=Decimal("40050"),
            volume=Decimal("10"),
            quote_volume=Decimal("400500"),
            taker_buy_volume=Decimal("5"),
            taker_sell_volume=Decimal("5"),
            tradable=True,
        )
        for i in range(4)
    ]
    cache.upsert_bars_batch({"BTCUSDT": bars})

    # Write S2 points whose value changes at bar 3 (BASE_MS + 3*H): bars 1 & 2 MUST NOT see bar 3's value!
    s2_path = tmp_path / CACHE_REL_PATH
    s2_path.parent.mkdir(parents=True, exist_ok=True)
    s2_path.write_text(
        json.dumps(
            {
                "schema_version": EXOGENOUS_SCHEMA_VERSION,
                "updated_ms": BASE_MS + 4 * HOUR_MS,
                "series": {
                    "qqq": [
                        {
                            "observation_date": "2026-01-01",
                            "available_ms": BASE_MS,
                            "fetched_ms": BASE_MS,
                            "value": "100",
                        },
                        {
                            "observation_date": "2026-01-02",
                            "available_ms": BASE_MS + 3 * HOUR_MS,
                            "fetched_ms": BASE_MS + 3 * HOUR_MS,
                            "value": "999",
                        },
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    loaded = ManifestLoader().load(mpath)
    warm_state, report = hydrate_active_plugin_warmup(
        state_root=tmp_path, loaded=loaded, state=None, as_of_ms=BASE_MS + 4 * HOUR_MS
    )
    assert report["s2_causal_probe"]["hydrated"] is True
    assert warm_state.payload["bar_count"] == 4
    assert list(warm_state.payload["seen_vals"]) == ["100", "100", "999", "999"]
    assert list(warm_state.payload["seen_as_of"]) == [
        BASE_MS + HOUR_MS,
        BASE_MS + 2 * HOUR_MS,
        BASE_MS + 3 * HOUR_MS,
        BASE_MS + 4 * HOUR_MS,
    ]


def test_single_strategy_flatten_and_pause_never_reopens_from_stale_latest_decision(
    tmp_path: Path,
) -> None:
    """After single-strategy FLATTEN_AND_PAUSE, next cycle in PAUSE_NEW_ENTRIES must stay flat."""
    from quant_core.manifest import ManifestStore, StrategyCatalogEntry
    from quant_core.manifest_loader import compute_file_sha256
    from quant_core.portfolio_v2 import CandidateManifestV2, HourlyFeatureBarV2
    from quant_core.strategy_v2 import CrossAssetFrameV2

    plugin_dir = tmp_path / "manifests" / "single_flat_test"
    plugin_dir.mkdir(parents=True)
    pfile = plugin_dir / "single_flat.py"
    pfile.write_text(
        '''
from decimal import Decimal
from quant_core.portfolio_v2 import PORTFOLIO_STATE_SYMBOL, CandidateManifestV2, PortfolioTargetDecisionV2
from quant_core.strategy_v2 import StrategyStateV2

class SingleFlatPlugin:
    def __init__(self, manifest: CandidateManifestV2) -> None:
        self._manifest = manifest

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._manifest

    def initial_state(self, cycle_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=cycle_ms,
            payload={"bar_count": 0},
        )

    def evaluate_portfolio_v2(self, frame, *, state=None, positions=None, equity_usdt=None, filter_specs=None):
        st = state or self.initial_state(0)
        ns = st.with_payload({"bar_count": int(st.payload["bar_count"]) + 1}, updated_ms=frame.cycle_ms)
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.cycle_ms,
            target_weights={"BTCUSDT": Decimal("0.50")},
            catastrophe_stops={"BTCUSDT": Decimal("36000")},
            next_state=ns,
        )
''',
        encoding="utf-8",
    )
    m = CandidateManifestV2.build(
        strategy_id="single_flat_test",
        strategy_version="1.0.0",
        plugin_module="single_flat.py",
        plugin_class="SingleFlatPlugin",
        symbols=("BTCUSDT",),
        warmup_bars={"1h": 1},
        parameters={},
        governance_ceiling="ELIGIBLE_ALLOWED",
        artifact_sha256=compute_file_sha256(pfile),
    )
    mpath = plugin_dir / "candidate_manifest.json"
    mpath.write_text(m.to_json() + "\n", encoding="utf-8")

    store = ManifestStore(tmp_path)
    store.register_strategy(
        StrategyCatalogEntry(
            strategy_id=m.strategy_id,
            strategy_version=m.strategy_version,
            manifest_path="single_flat_test/candidate_manifest.json",
            qualification="QUALIFIED",
            mode="INACTIVE",
            allocation=Decimal("0"),
            spec_sha256=m.spec_sha256,
            artifact_sha256=m.artifact_sha256,
            governance_ceiling="ELIGIBLE_ALLOWED",
        )
    )
    store.set_allocations({"single_flat_test": "1"})

    cfg = Config(state_root=tmp_path, trade_mode="SIMULATION", require_auth=False)
    worker = ExecutionWorker(cfg, now=lambda: BASE_MS + HOUR_MS, initial_cash=Decimal("10000"))

    def _frame(i: int) -> CrossAssetFrameV2:
        om = BASE_MS + i * HOUR_MS
        em = om + HOUR_MS
        bar = HourlyFeatureBarV2(
            open_ms=om,
            end_ms=em,
            open=Decimal("40000"),
            high=Decimal("40200"),
            low=Decimal("39800"),
            close=Decimal("40000"),
            volume=Decimal("100"),
            quote_volume=Decimal("4000000"),
            taker_buy_volume=Decimal("50"),
            taker_sell_volume=Decimal("50"),
            tradable=True,
        )
        return CrossAssetFrameV2(
            generation_id="0" * 64,
            cycle_ms=em,
            bar_cutoff_ms=em,
            symbols=("BTCUSDT",),
            evidence_lane="TEST",
            source_origin="TEST",
            source_publication_sha256="0" * 64,
            bars={"BTCUSDT": {"1h": (bar,)}},
            availability_mask={"BTCUSDT": {"1h": True}},
            context={},
        )

    # Cycle 0 opens +0.50 BTCUSDT; latest_decision records target_weights={"BTCUSDT": "0.5"}.
    res0 = worker.run_portfolio_cycle(_frame(0))
    assert res0.positions_after["BTCUSDT"] > Decimal("0")

    # FLATTEN_AND_PAUSE flattens position to 0 and enters PAUSE_NEW_ENTRIES.
    worker.now = lambda: BASE_MS + HOUR_MS + 5000
    flat_res = worker.execute_command(
        command_id="sf-flat",
        idempotency_key="sf-flat",
        command_type="STRATEGY_SET_MODE",
        payload={"strategy_id": "single_flat_test", "target_mode": "FLATTEN_AND_PAUSE", "confirm": True},
    )
    assert flat_res["accepted"] is True
    assert worker.engine.positions.get("BTCUSDT", Decimal("0")) == Decimal("0")

    # Cycle 1 under PAUSE_NEW_ENTRIES MUST remain completely flat (not reopen from stale latest_decision)!
    worker.now = lambda: BASE_MS + 2 * HOUR_MS
    res1 = worker.run_portfolio_cycle(_frame(1))
    assert res1.positions_after.get("BTCUSDT", Decimal("0")) == Decimal("0")
    assert res1.executed_orders == ()


def test_pending_replacement_keeps_emergency_exit_and_single_pause_restart(tmp_path: Path) -> None:
    sid = _register_opposite_def3m(tmp_path).strategy_id
    store = ManifestStore(tmp_path)
    store.set_allocations({sid: "1"})
    cutoff = _seed_feature_and_s2_cache(tmp_path)
    cfg = Config(tmp_path, trade_mode="SIMULATION", require_auth=True, api_token=API_TOKEN)
    now = [cutoff]

    def restart():
        return ExecutionWorker(cfg, now=lambda: now[0], initial_cash=Decimal("10000"))

    worker = restart()
    now[0] += HOUR_MS
    worker.run_portfolio_cycle(_single_bar_frame(now[0]))
    assert any(worker.engine.positions.values())
    worker.execute_command(
        command_id="pause", idempotency_key="pause", command_type="STRATEGY_SET_MODE",
        payload={"strategy_id": sid, "target_mode": "PAUSE_NEW_ENTRIES"},
    )
    resumed = restart()
    assert resumed.loaded_primary.strategy_id == sid
    assert resumed._single_strategy_mode == "PAUSE_NEW_ENTRIES"
    assert resumed.engine.positions == worker.engine.positions
    now[0] += HOUR_MS
    resumed.run_portfolio_cycle(_single_bar_frame(now[0]))
    assert all(
        abs(qty) <= abs(worker.engine.positions[sym])
        for sym, qty in resumed.engine.positions.items()
    )

    app = create_app(cfg, now=lambda: now[0], push_adapter=OfflineNoopPushAdapter())
    client = TestClient(app, headers={"Authorization": f"Bearer {API_TOKEN}"})
    change = client.post("/v1/commands", json={
        "idempotency_key": "disable-all", "command_type": "STRATEGY_SET_ALLOCATIONS",
        "allocations": {sid: "0"}, "confirm": True,
    })
    assert change.status_code == 200 and change.json()["result"]["reload_required"]
    with pytest.raises(StrategyContractError, match="HOT_SWAP_REQUIRES_FLAT_POSITIONS"):
        restart()
    assert client.get("/v1/ops").json()["strategy_states"][sid] == "PAUSE_NEW_ENTRIES"
    pending = client.post("/v1/commands", json={
        "idempotency_key": "emergency", "command_type": "STRATEGY_SET_MODE",
        "strategy_id": sid, "target_mode": "FLATTEN_AND_PAUSE", "confirm": True,
    })
    assert pending.status_code == 202
    result, = resumed.poll_terminal_commands(TerminalStore(cfg.terminal_db))
    assert result["status"] == "FLATTENED_AND_PAUSED"
    assert not any(resumed.engine.positions.values())
    assert store.load().entry_by_id(sid).mode == "INACTIVE"
    assert restart().loaded_primary is None
    assert not store.load().reload_required
    projection = client.get("/v1/ops").json()
    assert projection["strategy_states"][sid] == "INACTIVE"
    assert not projection["reload_required"]


def test_warmup_rejects_gap_on_first_cycle_and_restart(tmp_path: Path) -> None:
    sid = _register_opposite_def3m(tmp_path).strategy_id
    ManifestStore(tmp_path).set_allocations({sid: "1"})
    cutoff = _seed_feature_and_s2_cache(tmp_path)
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    late = cutoff + 73 * HOUR_MS
    for _ in range(2):
        worker = ExecutionWorker(cfg, now=lambda: late)
        assert ManifestStore(tmp_path).load().reload_required
        with pytest.raises(WarmupInsufficientError, match="WARMUP_INSUFFICIENT"):
            worker.run_portfolio_cycle(_single_bar_frame(late))
        assert not any(worker.engine.positions.values())
        assert worker.rebalancer.last_decision_ms is None


def test_failed_composite_flatten_restores_mode_on_restart(tmp_path: Path, monkeypatch) -> None:
    from quant_core.rebalancer import engine

    sid = _register_opposite_def3m(tmp_path).strategy_id
    store = ManifestStore(tmp_path)
    store.set_allocations({sid: "0.5"})
    cutoff = _seed_feature_and_s2_cache(tmp_path)
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    worker = ExecutionWorker(cfg, now=lambda: cutoff, initial_cash=Decimal("10000"))
    worker.now = lambda: cutoff + HOUR_MS
    worker.run_portfolio_cycle(_single_bar_frame(worker.now()))
    assert any(worker.engine.positions.values())
    prior = worker.rebalancer.state.state_sha256
    original = engine.plan_rebalance_cycle

    def failing_plan(*args, **kwargs):
        plan = original(*args, **kwargs)
        plan.faults.append({"severity": "CRITICAL", "code": "TEST_FAULT"})
        return plan

    monkeypatch.setattr(engine, "plan_rebalance_cycle", failing_plan)
    answer = worker.execute_command(
        command_id="fault", idempotency_key="fault", command_type="STRATEGY_SET_MODE",
        payload={"strategy_id": sid, "target_mode": "FLATTEN_AND_PAUSE", "confirm": True},
    )
    assert answer["status"] == "FLATTEN_FAULT" and not answer["accepted"]
    assert store.load().entry_by_id(sid).mode == "ACTIVE"
    restored = ExecutionWorker(cfg, now=worker.now, initial_cash=Decimal("10000"))
    assert restored.rebalancer.state.state_sha256 == prior
    assert restored.rebalancer.plugin.get_child_modes(restored.rebalancer.state)[sid] == "ACTIVE"
    assert restored.engine.positions == worker.engine.positions


def _register_static_stub(root: Path, sid: str, weights: dict[str, str]) -> None:
    from quant_core.manifest_loader import compute_file_sha256

    d = root / "manifests" / sid
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.py"
    p.write_text(
        f"""
from decimal import Decimal
from quant_core.portfolio_v2 import PORTFOLIO_STATE_SYMBOL, CandidateManifestV2, PortfolioTargetDecisionV2
from quant_core.strategy_v2 import StrategyStateV2

class StubPlugin:
    def __init__(self, manifest: CandidateManifestV2) -> None:
        self._m = manifest

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._m

    def initial_state(self, cycle_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            self._m.strategy_id, self._m.strategy_version, self._m.spec_sha256,
            PORTFOLIO_STATE_SYMBOL, 1, cycle_ms, {{"bar_count": 0}},
        )

    def evaluate_portfolio_v2(self, frame, *, state=None, positions=None, equity_usdt=None, filter_specs=None):
        st = state or self.initial_state(0)
        ns = st.with_payload({{"bar_count": int(st.payload.get("bar_count", 0)) + 1}}, updated_ms=frame.cycle_ms)
        return PortfolioTargetDecisionV2(
            strategy_id=self._m.strategy_id,
            strategy_version=self._m.strategy_version,
            spec_sha256=self._m.spec_sha256,
            decision_ms=frame.cycle_ms,
            target_weights={{k: Decimal(v) for k, v in {weights!r}.items()}},
            catastrophe_stops={{}},
            next_state=ns,
        )
""",
        encoding="utf-8",
    )
    manifest = CandidateManifestV2.build(
        strategy_id=sid,
        strategy_version="1.0.0",
        plugin_module=f"{sid}.py",
        plugin_class="StubPlugin",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        warmup_bars={"1h": 1},
        required_s2_series=(),
        parameters={},
        governance_ceiling="ELIGIBLE_ALLOWED",
        artifact_sha256=compute_file_sha256(p),
    )
    (d / "candidate_manifest.json").write_text(manifest.to_json() + "\n", encoding="utf-8")
    ManifestStore(root).register_strategy(
        StrategyCatalogEntry(
            strategy_id=sid,
            strategy_version="1.0.0",
            qualification="QUALIFIED",
            mode="INACTIVE",
            allocation=Decimal("0"),
            manifest_path=f"{sid}/candidate_manifest.json",
            spec_sha256=manifest.spec_sha256,
            artifact_sha256=manifest.artifact_sha256,
            governance_ceiling="ELIGIBLE_ALLOWED",
        )
    )


def _static_frame(ts_ms: int) -> CrossAssetFrameV2:
    bars = {}
    for sym, px in (
        ("BTCUSDT", Decimal("80000")),
        ("ETHUSDT", Decimal("3000")),
        ("SOLUSDT", Decimal("100")),
    ):
        bar = HourlyFeatureBarV2(
            open_ms=ts_ms - HOUR_MS,
            end_ms=ts_ms,
            open=px,
            high=px,
            low=px,
            close=px,
            volume=Decimal("100"),
            quote_volume=px * Decimal("100"),
            taker_buy_volume=Decimal("50"),
            taker_sell_volume=Decimal("50"),
            tradable=True,
        )
        bars[sym] = {"1h": (bar,)}
    return CrossAssetFrameV2(
        generation_id="0" * 64,
        cycle_ms=ts_ms,
        bar_cutoff_ms=ts_ms,
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        evidence_lane="SYNTHETIC",
        source_origin="test",
        source_publication_sha256="0" * 64,
        bars=bars,
        availability_mask={s: {"1h": True} for s in bars},
        context={},
    )


def test_composite_flatten_500_tier_allows_benign_sibling_stay_flat_and_rejects_hold_existing(
    tmp_path: Path,
) -> None:
    """$500 composite FLATTEN_AND_PAUSE succeeds despite sibling STAY_FLAT, fails on child HOLD_EXISTING."""
    # Case 1: strat_b has benign sub-min_qty BTC target (STAY_FLAT); strat_a holds SOL -> flattens cleanly.
    root_ok = tmp_path / "ok"
    _register_static_stub(root_ok, "strat_a", {"BTCUSDT": "0", "ETHUSDT": "0", "SOLUSDT": "0.50"})
    _register_static_stub(root_ok, "strat_b", {"BTCUSDT": "0.20", "ETHUSDT": "0.60", "SOLUSDT": "0"})
    ManifestStore(root_ok).set_allocations({"strat_a": "0.5", "strat_b": "0.5"})
    now = [BASE_MS + HOUR_MS]
    worker = ExecutionWorker(Config(root_ok, trade_mode="SIMULATION"), now=lambda: now[0], initial_cash=Decimal("500"))
    r0 = worker.run_portfolio_cycle(_static_frame(now[0]))
    assert r0.positions_after["SOLUSDT"] > Decimal("0")
    assert r0.positions_after["ETHUSDT"] > Decimal("0")
    assert r0.positions_after.get("BTCUSDT", Decimal("0")) == Decimal("0")

    now[0] += 60_000
    res = worker.execute_command(
        command_id="flat-500-ok",
        idempotency_key="flat-500-ok",
        command_type="STRATEGY_SET_MODE",
        payload={"strategy_id": "strat_a", "target_mode": "FLATTEN_AND_PAUSE", "confirm": True},
    )
    assert res["accepted"] is True and res["status"] == "FLATTENED_AND_PAUSED"
    assert worker.engine.positions.get("SOLUSDT", Decimal("0")) == Decimal("0")
    assert worker.engine.positions["ETHUSDT"] > Decimal("0")
    assert ManifestStore(root_ok).load().entry_by_id("strat_a").mode == "PAUSE_NEW_ENTRIES"

    now[0] = BASE_MS + 2 * HOUR_MS
    r1 = worker.run_portfolio_cycle(_static_frame(now[0]))
    assert r1.positions_after.get("SOLUSDT", Decimal("0")) == Decimal("0")
    assert r1.positions_after["ETHUSDT"] > Decimal("0")

    # Case 2: strat_a (+0.50 -> 0.25) + strat_b (+0.02 -> 0.01, $5 < $20.4 min_notional) on ETH -> HOLD_EXISTING!
    # Flattening strat_a leaves strat_a's ETH position unreduced, so FLATTEN_AND_PAUSE MUST still fail closed.
    root_hold = tmp_path / "hold"
    _register_static_stub(root_hold, "strat_a", {"BTCUSDT": "0", "ETHUSDT": "0.50", "SOLUSDT": "0"})
    _register_static_stub(root_hold, "strat_b", {"BTCUSDT": "0", "ETHUSDT": "0.02", "SOLUSDT": "0"})
    ManifestStore(root_hold).set_allocations({"strat_a": "0.5", "strat_b": "0.5"})
    now2 = [BASE_MS + HOUR_MS]
    worker2 = ExecutionWorker(Config(root_hold, trade_mode="SIMULATION"), now=lambda: now2[0], initial_cash=Decimal("500"))
    worker2.run_portfolio_cycle(_static_frame(now2[0]))
    eth_before = worker2.engine.positions["ETHUSDT"]
    assert eth_before > Decimal("0")
    now2[0] += 60_000
    res2 = worker2.execute_command(
        command_id="flat-500-hold",
        idempotency_key="flat-500-hold",
        command_type="STRATEGY_SET_MODE",
        payload={"strategy_id": "strat_a", "target_mode": "FLATTEN_AND_PAUSE", "confirm": True},
    )
    assert res2["accepted"] is False and res2["status"] == "FLATTEN_FAULT"
    assert worker2.engine.positions["ETHUSDT"] == eth_before
    assert ManifestStore(root_hold).load().entry_by_id("strat_a").mode == "ACTIVE"


def test_disabled_mode_shadow_toggle_ignores_stale_simulation_checkpoint(tmp_path: Path) -> None:
    """In TRADE_MODE=DISABLED, a leftover SIMULATION checkpoint must not block SHADOW toggles or mask ops."""
    _register_static_stub(tmp_path, "strat_a", {"BTCUSDT": "0", "ETHUSDT": "0", "SOLUSDT": "0.50"})
    store = ManifestStore(tmp_path)
    store.set_allocations({"strat_a": "1"})
    now = [BASE_MS + HOUR_MS]
    worker = ExecutionWorker(Config(tmp_path, trade_mode="SIMULATION"), now=lambda: now[0], initial_cash=Decimal("1000"))
    worker.run_portfolio_cycle(_static_frame(now[0]))
    # Clear allocations in catalog (reload_required=True, strat_a -> INACTIVE), then run API in DISABLED mode.
    store.set_allocations({})
    cfg_dis = Config(tmp_path, trade_mode="DISABLED", require_auth=True, api_token=API_TOKEN)
    app = create_app(cfg_dis, now=lambda: now[0], push_adapter=OfflineNoopPushAdapter())
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {API_TOKEN}"}

    ops_doc = client.get("/v1/ops", headers=hdr).json()
    assert ops_doc["strategy_states"]["strat_a"] == "INACTIVE"

    tog = client.post(
        "/v1/commands",
        json={
            "idempotency_key": "dis-sh-1",
            "command_type": "STRATEGY_SET_MODE",
            "strategy_id": "strat_a",
            "target_mode": "SHADOW",
        },
        headers=hdr,
    )
    assert tog.status_code == 200 and tog.json()["result"]["mode"] == "SHADOW"
    assert store.load().entry_by_id("strat_a").mode == "SHADOW"
