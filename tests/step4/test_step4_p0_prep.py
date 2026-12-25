"""Offline unit tests for Step 4 P0 compute gate and manifest-gated DEV loader."""

from __future__ import annotations

import fcntl
import inspect
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

_PKG_SRC = str(Path(__file__).resolve().parents[2] / "packages" / "quant_research" / "src")
if _PKG_SRC not in sys.path:
    sys.path.insert(0, _PKG_SRC)

from quant_research.step4 import (
    CANONICAL_NORMALIZED_ROOT,
    DEFAULT_MANIFEST_PATH,
    DEV_CUTOFF_MS,
    DISCOVERY_END_MS,
    GATE_LOCK_NAME,
    SELECTION_END_MS,
    THREAD_ENV_VARS,
    ComputeDeferredError,
    ComputeGateTimeoutError,
    HoldoutBoundaryError,
    TierAccessError,
    assert_safe_dev_path,
    build_dev_file_manifest,
    build_pinned_env,
    compute_tier2_max_workers,
    list_dev_partitions,
    load_dev_dataset,
    load_dev_parquet,
    load_funding,
    load_ohlcv,
    load_open_interest,
    read_mem_available_mib,
    resolve_tier_bounds,
    tier1_light_slot,
    tier2_heavy_exclusive,
)


def _spawn_gate_worker(code: str, *args: str) -> subprocess.Popen[str]:
    env = build_pinned_env(1)
    env["PYTHONPATH"] = _PKG_SRC + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(code), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _write_pq(path: Path, data: dict[str, list[object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(data), path)
    return path


def _count_pq_calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {"read_table": 0, "ParquetFile": 0}
    orig_read = pq.read_table
    orig_pf = pq.ParquetFile

    def _spy_read(*args: object, **kwargs: object) -> object:
        counts["read_table"] += 1
        return orig_read(*args, **kwargs)

    def _spy_pf(*args: object, **kwargs: object) -> object:
        counts["ParquetFile"] += 1
        return orig_pf(*args, **kwargs)

    monkeypatch.setattr(pq, "read_table", _spy_read)
    monkeypatch.setattr(pq, "ParquetFile", _spy_pf)
    return counts


def test_tier1_two_slots_concurrent_third_blocks_and_pins_env(tmp_path: Path) -> None:
    with tier1_light_slot(lock_dir=tmp_path, requested_workers=9, mem_available_mib=8192) as g0:
        assert g0.slot == 0
        assert g0.max_workers == 3
        for var in THREAD_ENV_VARS:
            assert os.environ[var] == "1"
        with tier1_light_slot(lock_dir=tmp_path, requested_workers=2, mem_available_mib=8192) as g1:
            assert g1.slot == 1
            assert g1.max_workers == 2
            with pytest.raises(ComputeGateTimeoutError), tier1_light_slot(
                lock_dir=tmp_path, timeout_s=0.15, poll_interval_s=0.01, mem_available_mib=8192
            ):
                pass  # pragma: no cover
        with tier1_light_slot(lock_dir=tmp_path, timeout_s=0.5, mem_available_mib=8192) as g2:
            assert g2.slot == 1


def test_rw_lock_tier2_waits_for_active_tier1_subprocesses(tmp_path: Path) -> None:
    t1_code = """
        import json, sys, time
        from pathlib import Path
        from quant_research.step4 import tier1_light_slot
        lock_dir, ready_file, hold_s = sys.argv[1], sys.argv[2], float(sys.argv[3])
        with tier1_light_slot(lock_dir=lock_dir, mem_available_mib=8192, timeout_s=5.0) as g:
            Path(ready_file).write_text("ready")
            t_in = time.monotonic()
            time.sleep(hold_s)
            print(json.dumps({"slot": g.slot, "in": t_in, "out": time.monotonic()}), flush=True)
    """
    t2_code = """
        import json, sys, time
        from quant_research.step4 import tier2_heavy_exclusive
        with tier2_heavy_exclusive(lock_dir=sys.argv[1], mem_available_mib=6144, timeout_s=5.0) as g:
            print(json.dumps({"workers": g.max_workers, "in": time.monotonic()}), flush=True)
    """
    r0, r1 = tmp_path / "r0", tmp_path / "r1"
    p0 = _spawn_gate_worker(t1_code, str(tmp_path), str(r0), "0.35")
    p1 = _spawn_gate_worker(t1_code, str(tmp_path), str(r1), "0.35")
    try:
        deadline = time.monotonic() + 5.0
        while not (r0.exists() and r1.exists()):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        p2 = _spawn_gate_worker(t2_code, str(tmp_path))
        out0, err0 = p0.communicate(timeout=5)
        out1, err1 = p1.communicate(timeout=5)
        out2, err2 = p2.communicate(timeout=5)
        assert p0.returncode == 0, err0
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2
        d0, d1, d2 = json.loads(out0), json.loads(out1), json.loads(out2)
        assert {d0["slot"], d1["slot"]} == {0, 1}
        assert d2["in"] >= max(d0["out"], d1["out"]) - 0.01
        assert d2["workers"] == 4
    finally:
        for p in (p0, p1):
            if p.poll() is None:
                p.kill()


def test_rw_lock_tier2_blocks_new_tier1_while_held(tmp_path: Path) -> None:
    t2_code = """
        import json, sys, time
        from pathlib import Path
        from quant_research.step4 import tier2_heavy_exclusive
        with tier2_heavy_exclusive(lock_dir=sys.argv[1], mem_available_mib=6144, timeout_s=5.0) as g:
            Path(sys.argv[2]).write_text("held")
            time.sleep(0.35)
            print(json.dumps({"out": time.monotonic(), "workers": g.max_workers}), flush=True)
    """
    ready = tmp_path / "t2_ready"
    p2 = _spawn_gate_worker(t2_code, str(tmp_path), str(ready))
    try:
        deadline = time.monotonic() + 5.0
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        with pytest.raises(ComputeGateTimeoutError), tier1_light_slot(
            lock_dir=tmp_path, timeout_s=0.10, poll_interval_s=0.01, mem_available_mib=8192
        ):
            pass  # pragma: no cover
        with tier1_light_slot(lock_dir=tmp_path, timeout_s=3.0, poll_interval_s=0.01, mem_available_mib=8192):
            t1_in = time.monotonic()
        out2, err2 = p2.communicate(timeout=5)
        assert p2.returncode == 0, err2
        assert t1_in >= json.loads(out2)["out"] - 0.01
    finally:
        if p2.poll() is None:
            p2.kill()


def test_memory_floor_deferred_and_unified_r5_lock(tmp_path: Path) -> None:
    assert GATE_LOCK_NAME == "quant_r5_heavy.lock"
    with pytest.raises(ComputeDeferredError):
        compute_tier2_max_workers(3071)
    assert compute_tier2_max_workers(3072) == 1
    assert compute_tier2_max_workers(20000) == 8
    with pytest.raises(ComputeDeferredError), tier2_heavy_exclusive(lock_dir=tmp_path, mem_available_mib=2500):
        pass  # pragma: no cover
    with pytest.raises(ComputeDeferredError), tier1_light_slot(lock_dir=tmp_path, mem_available_mib=2559):
        pass  # pragma: no cover
    with tier1_light_slot(lock_dir=tmp_path, timeout_s=0.5, mem_available_mib=4096) as grant:
        assert grant.slot == 0
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       12247228 kB\nMemAvailable:    5242880 kB\n")
    assert read_mem_available_mib(meminfo) == 5120
    env_before = os.environ.get("OPENBLAS_NUM_THREADS")
    pinned = build_pinned_env(1)
    assert all(pinned[v] == "1" for v in THREAD_ENV_VARS)
    assert os.environ.get("OPENBLAS_NUM_THREADS") == env_before

    fd = os.open(tmp_path / GATE_LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(ComputeGateTimeoutError), tier1_light_slot(
            lock_dir=tmp_path, timeout_s=0.10, poll_interval_s=0.01, mem_available_mib=8192
        ):
            pass  # pragma: no cover
        with pytest.raises(ComputeGateTimeoutError), tier2_heavy_exclusive(
            lock_dir=tmp_path, timeout_s=0.10, poll_interval_s=0.01, mem_available_mib=8192
        ):
            pass  # pragma: no cover
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_lexical_first_blocking_and_no_allowed_roots_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "allowed_roots" not in inspect.signature(load_dev_parquet).parameters
    assert "allowed_roots" not in inspect.signature(load_dev_dataset).parameters

    def _boom(self: Path, strict: bool = False) -> Path:  # pragma: no cover
        raise AssertionError("Path.resolve must not run on lexically blocked paths")

    monkeypatch.setattr(Path, "resolve", _boom)
    for bad in (
        "/root/workspace/quant/data/s3_holdout_sealed_20261221/a.parquet",
        "/x/prospective/a.parquet",
        "/x/forward/a.parquet",
        "/x/holdout_staging/a.parquet",
        "/x/2026q2/a.parquet",
        "/x/okx-swap-expansion/a.parquet",
        "/x/period=2026-05/a.parquet",
    ):
        with pytest.raises(HoldoutBoundaryError):
            assert_safe_dev_path(bad)


def test_sol_probe1_mixed_cutoff_under_legal_dev_month(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel = Path("market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2024-06/part-000.parquet")
    mixed = _write_pq(
        tmp_path / "norm" / rel,
        {"open_ms": [1717200000000, DEV_CUTOFF_MS], "close": [1.0, 2.0]},
    )
    # 1a. build_dev_file_manifest fails closed on strict=True
    spec = {
        "path": mixed, "root_id": "normalized", "dataset": "klines",
        "symbol": "BTCUSDT", "period": "2024-06", "market_type": "perp", "frame": "5m",
    }
    with pytest.raises(HoldoutBoundaryError):
        build_dev_file_manifest([spec], strict=True)

    # 1b. strict=False marks status='rejected_cutoff'; both loaders reject with 0 pq calls
    mf_path = tmp_path / "mf.json"
    mf = build_dev_file_manifest([spec], output_path=mf_path, strict=False)
    assert mf["rejected_count"] == 1
    assert mf["authorized_count"] == 0

    counts = _count_pq_calls(monkeypatch)
    with pytest.raises(HoldoutBoundaryError):
        load_dev_parquet(mixed, manifest_path=mf_path)
    with pytest.raises(HoldoutBoundaryError):
        load_dev_dataset("BTCUSDT", "klines", manifest_path=mf_path)
    assert counts == {"read_table": 0, "ParquetFile": 0}

    # 1c. Unlisted file under legal DEV month rejected with 0 pq calls
    unlisted = _write_pq(
        tmp_path / "norm" / "market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2024-07/part-000.parquet",
        {"open_ms": [1719792000000, DEV_CUTOFF_MS], "close": [1.0, 2.0]},
    )
    with pytest.raises(HoldoutBoundaryError):
        load_dev_parquet(unlisted, manifest_path=mf_path)
    assert counts == {"read_table": 0, "ParquetFile": 0}


def test_sol_probe2_selection_and_multitier_blocked_from_discovery_pre_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sel = _write_pq(
        tmp_path / "norm/market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2025-06/part-000.parquet",
        {"open_ms": [DISCOVERY_END_MS + 300_000], "close": [10.0]},
    )
    multi = _write_pq(
        tmp_path / "norm/market_type=perp/symbol=ETHUSDT/dataset=klines/frame=5m/period=2024-12/part-000.parquet",
        {"open_ms": [DISCOVERY_END_MS - 300_000, DISCOVERY_END_MS], "close": [1.0, 2.0]},
    )
    mf_path = tmp_path / "mf.json"
    build_dev_file_manifest(
        [
            {"path": sel, "root_id": "normalized", "dataset": "klines", "symbol": "BTCUSDT", "period": "2025-06", "market_type": "perp", "frame": "5m"},
            {"path": multi, "root_id": "normalized", "dataset": "klines", "symbol": "ETHUSDT", "period": "2024-12", "market_type": "perp", "frame": "5m"},
        ],
        output_path=mf_path,
    )
    counts = _count_pq_calls(monkeypatch)
    # Selection file denied from Discovery (0 opens)
    with pytest.raises(TierAccessError):
        load_dev_parquet(sel, tier="discovery", manifest_path=mf_path)
    # Multi-tier file spanning into 2025 denied from Discovery via BOTH public entrypoints (0 opens)
    with pytest.raises(TierAccessError):
        load_dev_parquet(multi, tier="discovery", manifest_path=mf_path)
    with pytest.raises(TierAccessError):
        load_dev_dataset("ETHUSDT", "klines", tier="discovery", manifest_path=mf_path)
    assert counts == {"read_table": 0, "ParquetFile": 0}


def test_sol_probe3_unapproved_root_and_tamper_rejected_pre_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = _write_pq(tmp_path / "unapproved/foo.parquet", {"open_ms": [1704067200000], "close": [1.0]})
    mf_path = tmp_path / "empty_mf.json"
    build_dev_file_manifest([], output_path=mf_path)
    counts = _count_pq_calls(monkeypatch)
    with pytest.raises(HoldoutBoundaryError, match="not in trusted DEV manifest"):
        load_dev_parquet(custom, manifest_path=mf_path)
    assert counts == {"read_table": 0, "ParquetFile": 0}

    # Size-tamper check triggers HoldoutBoundaryError before read_table/ParquetFile
    valid = _write_pq(tmp_path / "ok/period=2024-01/part-000.parquet", {"open_ms": [1704067200000], "close": [1.0]})
    mf2 = tmp_path / "mf2.json"
    build_dev_file_manifest(
        [{"path": valid, "root_id": "normalized", "dataset": "klines", "symbol": "BTCUSDT", "period": "2024-01", "market_type": "perp", "frame": "5m"}],
        output_path=mf2,
    )
    _write_pq(valid, {"open_ms": [1704067200000, 1704067500000], "close": [1.0, 2.0]})
    counts["read_table"] = 0
    counts["ParquetFile"] = 0
    with pytest.raises(HoldoutBoundaryError, match="size mismatch"):
        load_dev_parquet(valid, manifest_path=mf2)
    assert counts == {"read_table": 0, "ParquetFile": 0}


def test_projection_always_retains_available_ms_and_repairs_preferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 1704067200000  # 2024-01-01T00:00:00Z
    rel = Path("market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2024-01/part-000.parquet")
    f_norm = _write_pq(tmp_path / "norm" / rel, {"open_ms": [t0, t0 + 300_000], "close": [1.0, 2.0]})
    f_rep = _write_pq(tmp_path / "rep" / rel, {"open_ms": [t0, t0 + 300_000], "close": [99.0, 100.0]})
    mf_path = tmp_path / "mf.json"
    build_dev_file_manifest(
        [
            {"path": f_norm, "root_id": "normalized", "dataset": "klines", "symbol": "BTCUSDT", "period": "2024-01", "market_type": "perp", "frame": "5m"},
            {"path": f_rep, "root_id": "r2_repairs", "dataset": "klines", "symbol": "BTCUSDT", "period": "2024-01", "market_type": "perp", "frame": "5m"},
        ],
        output_path=mf_path,
    )

    def _no_iterdir(self: Path) -> None:  # pragma: no cover
        raise AssertionError("list_dev_partitions must resolve strictly via manifest")

    monkeypatch.setattr(Path, "iterdir", _no_iterdir)
    assert list_dev_partitions("BTCUSDT", "klines", manifest_path=mf_path) == [f_rep.resolve()]

    df_pq = load_dev_parquet(
        f_rep, columns=["open_ms", "close"], decision_ms=t0 + 300_000, manifest_path=mf_path
    )
    df_ds = load_dev_dataset(
        "BTCUSDT", "klines", columns=["open_ms", "close"], decision_ms=t0 + 300_000, manifest_path=mf_path
    )
    for df in (df_pq, df_ds):
        assert isinstance(df, pd.DataFrame)
        assert "available_ms" in df.columns
        assert df["open_ms"].tolist() == [t0]
        assert df["close"].tolist() == [99.0]
        assert df["available_ms"].tolist() == [t0 + 300_000]


def test_causal_available_ms_and_tier_bounds_contract(tmp_path: Path) -> None:
    assert resolve_tier_bounds("discovery") == (0, DISCOVERY_END_MS)
    assert resolve_tier_bounds("selection", allow_selection=True) == (DISCOVERY_END_MS, SELECTION_END_MS)
    assert resolve_tier_bounds("internal_audit", allow_frozen_internal_audit=True) == (SELECTION_END_MS, DEV_CUTOFF_MS)
    with pytest.raises(TierAccessError):
        resolve_tier_bounds("selection")
    with pytest.raises(TierAccessError):
        resolve_tier_bounds("internal_audit")
    with pytest.raises(HoldoutBoundaryError):
        resolve_tier_bounds("internal_audit", end_ms=DEV_CUTOFF_MS + 1, allow_frozen_internal_audit=True)

    t0 = 1704067200000
    specs = []
    for ds, fr, tc in (
        ("klines", "5m", "open_ms"),
        ("oi_metrics", "5m", "create_time_ms"),
        ("funding", "settlement", "funding_time_ms"),
    ):
        p = _write_pq(tmp_path / f"{ds}/period=2024-01/part-000.parquet", {tc: [t0], "val": [1.0]})
        specs.append({"path": p, "root_id": "normalized", "dataset": ds, "symbol": "BTCUSDT", "period": "2024-01", "market_type": "perp", "frame": fr})
    mf_path = tmp_path / "mf.json"
    build_dev_file_manifest(specs, output_path=mf_path)

    assert load_ohlcv("BTCUSDT", decision_ms=t0 + 299_999, manifest_path=mf_path).empty
    assert load_ohlcv("BTCUSDT", columns=["open_ms"], decision_ms=t0 + 300_000, manifest_path=mf_path)["available_ms"].tolist() == [t0 + 300_000]
    assert load_open_interest("BTCUSDT", decision_ms=t0 + 299_999, manifest_path=mf_path).empty
    assert load_open_interest("BTCUSDT", columns=["create_time_ms"], decision_ms=t0 + 300_000, manifest_path=mf_path)["available_ms"].tolist() == [t0 + 300_000]
    assert load_funding("BTCUSDT", columns=["funding_time_ms"], decision_ms=t0, manifest_path=mf_path)["available_ms"].tolist() == [t0]


def test_real_discovery_partition_smoke_load() -> None:
    if not CANONICAL_NORMALIZED_ROOT.is_dir() or not DEFAULT_MANIFEST_PATH.is_file():
        pytest.skip("Canonical DEV dataset or manifest not mounted in this environment")
    start_ms, end_ms = 1704067200000, 1706745600000
    df = load_ohlcv(
        "BTCUSDT", frame="5m", market_type="perp", tier="discovery",
        start_ms=start_ms, end_ms=end_ms, columns=["open_ms", "open", "high", "low", "close", "volume"],
    )
    assert len(df) == 8928
    assert "available_ms" in df.columns
    assert int(df["open_ms"].min()) == start_ms
    assert int(df["open_ms"].max()) < end_ms < DISCOVERY_END_MS < DEV_CUTOFF_MS
