"""Offline unit tests for Step 4 P0 compute gate and thin read-only DEV loader."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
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
    env = os.environ.copy()
    pkg_root = str(Path(__file__).resolve().parents[2] / "packages" / "quant_research" / "src")
    env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(code), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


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
                lock_dir=tmp_path,
                timeout_s=0.15,
                poll_interval_s=0.01,
                mem_available_mib=8192,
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
            t_out = time.monotonic()
            print(json.dumps({"slot": g.slot, "in": t_in, "out": t_out}), flush=True)
    """
    t2_code = """
        import json, sys, time
        from quant_research.step4 import tier2_heavy_exclusive
        lock_dir = sys.argv[1]
        with tier2_heavy_exclusive(lock_dir=lock_dir, mem_available_mib=6144, timeout_s=5.0) as g:
            print(json.dumps({"workers": g.max_workers, "in": time.monotonic()}), flush=True)
    """
    r0, r1 = tmp_path / "r0", tmp_path / "r1"
    p0 = _spawn_gate_worker(t1_code, str(tmp_path), str(r0), "0.35")
    p1 = _spawn_gate_worker(t1_code, str(tmp_path), str(r1), "0.35")
    try:
        import time
        deadline = time.monotonic() + 5.0
        while not (r0.exists() and r1.exists()):
            assert time.monotonic() < deadline, "Tier 1 workers failed to acquire slots"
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
        lock_dir, ready_file = sys.argv[1], sys.argv[2]
        with tier2_heavy_exclusive(lock_dir=lock_dir, mem_available_mib=6144, timeout_s=5.0) as g:
            Path(ready_file).write_text("held")
            time.sleep(0.35)
            t_out = time.monotonic()
            print(json.dumps({"out": t_out, "workers": g.max_workers}), flush=True)
    """
    ready = tmp_path / "t2_ready"
    p2 = _spawn_gate_worker(t2_code, str(tmp_path), str(ready))
    try:
        import time
        deadline = time.monotonic() + 5.0
        while not ready.exists():
            assert time.monotonic() < deadline, "Tier 2 failed to acquire LOCK_EX"
            time.sleep(0.01)
        with pytest.raises(ComputeGateTimeoutError), tier1_light_slot(
            lock_dir=tmp_path,
            timeout_s=0.10,
            poll_interval_s=0.01,
            mem_available_mib=8192,
        ):
            pass  # pragma: no cover
        with tier1_light_slot(
            lock_dir=tmp_path,
            timeout_s=3.0,
            poll_interval_s=0.01,
            mem_available_mib=8192,
        ):
            t1_in = time.monotonic()
        out2, err2 = p2.communicate(timeout=5)
        assert p2.returncode == 0, err2
        assert t1_in >= json.loads(out2)["out"] - 0.01
    finally:
        if p2.poll() is None:
            p2.kill()


def test_memory_floor_and_deferred_error(tmp_path: Path) -> None:
    with pytest.raises(ComputeDeferredError):
        compute_tier2_max_workers(3071)
    assert compute_tier2_max_workers(3072) == 1
    assert compute_tier2_max_workers(20000) == 8

    with pytest.raises(ComputeDeferredError), tier2_heavy_exclusive(
        lock_dir=tmp_path, mem_available_mib=2500
    ):
        pass  # pragma: no cover

    with pytest.raises(ComputeDeferredError), tier1_light_slot(
        lock_dir=tmp_path, mem_available_mib=2559
    ):
        pass  # pragma: no cover
    # Lock must have been released after ComputeDeferredError
    with tier1_light_slot(lock_dir=tmp_path, timeout_s=0.5, mem_available_mib=4096) as grant:
        assert grant.slot == 0

    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       12247228 kB\nMemAvailable:    5242880 kB\n")
    assert read_mem_available_mib(meminfo) == 5120


def test_dev_loader_tier_guards_and_holdout_wall(tmp_path: Path) -> None:
    assert resolve_tier_bounds("discovery") == (0, DISCOVERY_END_MS)
    with pytest.raises(TierAccessError):
        resolve_tier_bounds("discovery", end_ms=DISCOVERY_END_MS + 1)
    with pytest.raises(TierAccessError):
        resolve_tier_bounds("selection")
    assert resolve_tier_bounds("selection", allow_selection=True) == (
        DISCOVERY_END_MS,
        SELECTION_END_MS,
    )
    with pytest.raises(TierAccessError):
        resolve_tier_bounds("internal_audit")
    assert resolve_tier_bounds("internal_audit", allow_frozen_internal_audit=True) == (
        SELECTION_END_MS,
        DEV_CUTOFF_MS,
    )
    with pytest.raises(HoldoutBoundaryError):
        resolve_tier_bounds(
            "internal_audit",
            end_ms=DEV_CUTOFF_MS + 1,
            allow_frozen_internal_audit=True,
        )
    with pytest.raises(HoldoutBoundaryError):
        resolve_tier_bounds(
            "internal_audit",
            start_ms=DEV_CUTOFF_MS,
            allow_frozen_internal_audit=True,
        )

    for bad in (
        "/root/workspace/quant/data/s3_holdout_sealed_20261221/a.parquet",
        "/root/workspace/quant/data/active/crypto-data/prospective/a.parquet",
        "/root/workspace/quant/data/active/Quant-agent-data/forward/a.parquet",
        "/root/workspace/quant/data/active/hybrid_ml/v1/raw/holdout_staging/a.parquet",
        "/root/workspace/quant/data/active/crypto-data/historical/binance-usdm-2026q2/a.parquet",
        "/root/workspace/quant/data/active/crypto-data/historical/okx-swap-expansion/a.parquet",
        "/tmp/x/period=2026-05/part-000.parquet",
    ):
        with pytest.raises(HoldoutBoundaryError):
            assert_safe_dev_path(bad)
        with pytest.raises(HoldoutBoundaryError):
            load_dev_parquet(bad)


def test_lexical_first_blocking_never_calls_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(self: Path, strict: bool = False) -> Path:  # pragma: no cover
        raise AssertionError("Path.resolve must not be called on lexically blocked paths")

    monkeypatch.setattr(Path, "resolve", _boom)
    for bad in (
        "/x/2026q2/file.parquet",
        "/x/okx-swap-expansion/file.parquet",
        "/x/period=2026-05/file.parquet",
        "/x/prospective/file.parquet",
    ):
        with pytest.raises(HoldoutBoundaryError):
            assert_safe_dev_path(bad)


def test_allowlist_and_footer_cutoff_pre_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unallowlisted path fails before read
    good_file = tmp_path / "flat.parquet"
    pq.write_table(pa.table({"open_ms": [1704067200000], "close": [1.0]}), good_file)
    with pytest.raises(HoldoutBoundaryError, match="allowlisted"):
        load_dev_parquet(good_file)

    # Non-period parquet with max >= DEV_CUTOFF_MS fails on footer before read_table
    bad_file = tmp_path / "post_cutoff.parquet"
    pq.write_table(pa.table({"open_ms": [DEV_CUTOFF_MS - 300_000, DEV_CUTOFF_MS], "close": [1.0, 2.0]}), bad_file)

    def _no_read(*_args: object, **_kwargs: object) -> None:  # pragma: no cover
        raise AssertionError("pq.read_table must not run when footer exceeds cutoff")

    monkeypatch.setattr(pq, "read_table", _no_read)
    with pytest.raises(HoldoutBoundaryError, match="Footer max"):
        load_dev_parquet(bad_file, allowed_roots=[tmp_path])

    # Non-period parquet without statistics fails closed
    no_stats = tmp_path / "no_stats.parquet"
    pq.write_table(
        pa.table({"open_ms": [1704067200000], "close": [1.0]}),
        no_stats,
        write_statistics=False,
    )
    with pytest.raises(HoldoutBoundaryError, match="Missing min/max footer stats"):
        load_dev_parquet(no_stats, allowed_roots=[tmp_path])


def test_list_dev_partitions_skips_post_cutoff_without_iterdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    norm = tmp_path / "norm"
    base = norm / "market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m"
    (base / "period=2024-12").mkdir(parents=True)
    (base / "period=2026-05").mkdir(parents=True)
    pq.write_table(pa.table({"open_ms": [DISCOVERY_END_MS - 300_000], "close": [1.0]}), base / "period=2024-12/part-000.parquet")
    pq.write_table(pa.table({"open_ms": [DEV_CUTOFF_MS], "close": [2.0]}), base / "period=2026-05/part-000.parquet")

    def _no_iterdir(self: Path) -> None:  # pragma: no cover
        raise AssertionError("list_dev_partitions must not call iterdir()")

    monkeypatch.setattr(Path, "iterdir", _no_iterdir)
    parts = list_dev_partitions(
        "BTCUSDT", "klines", tier="internal_audit", allow_frozen_internal_audit=True,
        normalized_root=norm, repairs_root=None,
    )
    assert parts == []
    disc = list_dev_partitions("BTCUSDT", "klines", tier="discovery", normalized_root=norm, repairs_root=None)
    assert disc == [base / "period=2024-12/part-000.parquet"]


def test_causal_available_ms_and_decision_ms_clipping(tmp_path: Path) -> None:
    norm = tmp_path / "norm"
    t0 = 1704067200000  # 2024-01-01T00:00:00Z
    for ds, frame, ts_col, expected_avail in (
        ("klines", "5m", "open_ms", t0 + 300_000),
        ("oi_metrics", "5m", "create_time_ms", t0 + 300_000),
        ("funding", "settlement", "funding_time_ms", t0),
    ):
        pdir = norm / f"market_type=perp/symbol=BTCUSDT/dataset={ds}/frame={frame}/period=2024-01"
        pdir.mkdir(parents=True)
        pq.write_table(pa.table({ts_col: [t0], "val": [1.0]}), pdir / "part-000.parquet")

    df_k = load_ohlcv("BTCUSDT", normalized_root=norm, repairs_root=None, decision_ms=t0 + 299_999)
    assert df_k.empty
    df_k_ok = load_ohlcv("BTCUSDT", normalized_root=norm, repairs_root=None, decision_ms=t0 + 300_000)
    assert df_k_ok["available_ms"].tolist() == [t0 + 300_000]

    df_oi = load_open_interest("BTCUSDT", normalized_root=norm, repairs_root=None, decision_ms=t0 + 299_999)
    assert df_oi.empty
    df_oi_ok = load_open_interest("BTCUSDT", normalized_root=norm, repairs_root=None, decision_ms=t0 + 300_000)
    assert df_oi_ok["available_ms"].tolist() == [t0 + 300_000]

    df_f = load_funding("BTCUSDT", normalized_root=norm, repairs_root=None, decision_ms=t0)
    assert df_f["available_ms"].tolist() == [t0]


def test_unified_r5_lock_and_build_pinned_env(tmp_path: Path) -> None:
    import fcntl

    assert GATE_LOCK_NAME == "quant_r5_heavy.lock"
    env_before = os.environ.get("OPENBLAS_NUM_THREADS")
    pinned = build_pinned_env(1)
    for var in THREAD_ENV_VARS:
        assert pinned[var] == "1"
    assert os.environ.get("OPENBLAS_NUM_THREADS") == env_before

    # Legacy flock -x holder on quant_r5_heavy.lock blocks Step 4 Tier 1 and Tier 2
    lock_file = tmp_path / GATE_LOCK_NAME
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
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


def test_dev_loader_clips_rows_and_prefers_repairs(tmp_path: Path) -> None:
    norm = tmp_path / "norm"
    rep = tmp_path / "rep"
    rel = Path("market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2024-12")
    (norm / rel).mkdir(parents=True)
    (rep / rel).mkdir(parents=True)
    rows_norm = pa.table(
        {
            "open_ms": [DISCOVERY_END_MS - 300_000, DISCOVERY_END_MS, DEV_CUTOFF_MS],
            "close": [1.0, 2.0, 3.0],
        }
    )
    rows_rep = pa.table(
        {
            "open_ms": [DISCOVERY_END_MS - 300_000, DISCOVERY_END_MS, DEV_CUTOFF_MS],
            "close": [99.0, 2.0, 3.0],
        }
    )
    pq.write_table(rows_norm, norm / rel / "part-000.parquet")
    pq.write_table(rows_rep, rep / rel / "part-000.parquet")

    parts = list_dev_partitions(
        "BTCUSDT", "klines", normalized_root=norm, repairs_root=rep, prefer_repairs=True
    )
    assert parts == [rep / rel / "part-000.parquet"]
    df = load_dev_dataset(
        "BTCUSDT", "klines", normalized_root=norm, repairs_root=rep, tier="discovery"
    )
    assert isinstance(df, pd.DataFrame)
    assert df["open_ms"].tolist() == [DISCOVERY_END_MS - 300_000]
    assert df["close"].tolist() == [99.0]

    # Single-file clip check on internal_audit tier strictly drops DEV_CUTOFF_MS row
    df_audit = load_dev_parquet(
        norm / rel / "part-000.parquet",
        tier="internal_audit",
        allow_frozen_internal_audit=True,
        allowed_roots=[tmp_path],
    )
    assert df_audit["open_ms"].tolist() == []


def test_real_discovery_partition_smoke_load() -> None:
    if not CANONICAL_NORMALIZED_ROOT.is_dir():
        pytest.skip("Canonical DEV dataset root not mounted in this environment")
    start_ms = 1704067200000  # 2024-01-01T00:00:00Z
    end_ms = 1706745600000  # 2024-02-01T00:00:00Z
    df = load_ohlcv(
        "BTCUSDT",
        frame="5m",
        market_type="perp",
        tier="discovery",
        start_ms=start_ms,
        end_ms=end_ms,
        columns=["open_ms", "open", "high", "low", "close", "volume"],
    )
    assert len(df) == 8928
    assert int(df["open_ms"].min()) == start_ms
    assert int(df["open_ms"].max()) < end_ms < DISCOVERY_END_MS < DEV_CUTOFF_MS
