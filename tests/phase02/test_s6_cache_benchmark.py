"""Offline C06 deterministic seeded Decimal benchmark for RollingCache (QR3-F04)."""

from __future__ import annotations

import json
import math
import os
import platform
import random
import shutil
import socket
import sqlite3
import subprocess
import time
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from quant_core.rolling_cache import (
    APP_ID,
    FRAMES_MS,
    RETENTION_OPENS,
    USER_VERSION,
    RollingCache,
    WriteBar,
    plan_chunks,
)
from quant_transport.routes import SYMBOLS

D = Decimal
SEED = 20261127
GENERATOR_ID = "quant_s6_cache_c06_seeded_v1"
WARMUP_RUNS = 3
RECORDED_RUNS = 30
T0 = 1_735_689_600_000  # 2025-01-01 00:00:00 UTC


def _canonical_row_sha(arr: list[object]) -> str:
    return sha256(
        json.dumps(arr, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    ).hexdigest()


def _generate_seeded_fixtures() -> tuple[dict[tuple[str, str], tuple[WriteBar, ...]], str]:
    rng = random.Random(SEED)
    fixtures: dict[tuple[str, str], tuple[WriteBar, ...]] = {}
    hasher = sha256()
    base_prices = {"BTCUSDT": D("95000.00"), "ETHUSDT": D("3200.00"), "SOLUSDT": D("180.00")}

    for symbol in SYMBOLS:
        px = base_prices[symbol]
        for frame, cap in RETENTION_OPENS.items():
            width = FRAMES_MS[frame]
            # Generate cap + 35 bars so 30 single-bar shifts & pruning have clean distinct rows
            total_bars = cap + 35
            bars: list[WriteBar] = []
            for idx in range(total_bars):
                open_ms = T0 + idx * width
                close_ms = open_ms + width
                delta = D(rng.randint(-50, 50)) / D("100")
                o = px
                c = max(D("1.00"), o + delta)
                wick_up = D(rng.randint(1, 30)) / D("100")
                wick_dn = D(rng.randint(1, 30)) / D("100")
                h = max(o, c) + wick_up
                l = max(D("0.50"), min(o, c) - wick_dn)
                vol = D(rng.randint(100, 5000)) / D("10")
                tbv = (vol * D(rng.randint(20, 80)) / D("100")).quantize(D("0.001"))
                qv = (vol * c).quantize(D("0.001"))
                tbqv = (tbv * c).quantize(D("0.001"))
                tc = rng.randint(5, 500)
                px = c
                arr = [
                    format(o, "f"),
                    format(h, "f"),
                    format(l, "f"),
                    format(c, "f"),
                    format(vol, "f"),
                    format(qv, "f"),
                    tc,
                    format(tbv, "f"),
                    format(tbqv, "f"),
                ]
                rsha = _canonical_row_sha(arr)
                ssha = sha256(f"{symbol}:{frame}:{open_ms}:{rsha}".encode()).hexdigest()
                bar = WriteBar(
                    symbol=symbol,
                    frame=frame,
                    open_ms=open_ms,
                    close_ms=close_ms,
                    available_ms=close_ms,
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=vol,
                    quote_volume=qv,
                    trade_count=tc,
                    taker_buy_volume=tbv,
                    taker_buy_quote_volume=tbqv,
                    basis="SYNTHETIC",
                    receipt_ms=None,
                    source_sha=ssha,
                    row_sha=rsha,
                )
                bars.append(bar)
                hasher.update(
                    json.dumps([symbol, frame, open_ms, arr, rsha], separators=(",", ":")).encode("utf-8")
                )
            fixtures[(symbol, frame)] = tuple(bars)
    return fixtures, hasher.hexdigest()


def _stats_ns(samples: list[int]) -> dict[str, int]:
    ordered = sorted(samples)
    n = len(ordered)
    mid = ordered[n // 2] if n % 2 == 1 else (ordered[n // 2 - 1] + ordered[n // 2]) // 2
    p95_idx = math.ceil(0.95 * n) - 1
    return {"median_ns": mid, "p95_ns": ordered[p95_idx], "max_ns": ordered[-1]}


def _measure_scenario(
    fn, *, warmup: int = WARMUP_RUNS, runs: int = RECORDED_RUNS
) -> dict[str, object]:
    for idx in range(warmup):
        fn(f"warmup_{idx}")

    wall_samples: list[int] = []
    cpu_samples: list[int] = []
    digests: set[str] = set()
    last_meta: dict[str, object] = {}

    for idx in range(runs):
        w0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        digest_hex, meta = fn(f"run_{idx}")
        c1 = time.process_time_ns()
        w1 = time.perf_counter_ns()
        wall_samples.append(w1 - w0)
        cpu_samples.append(c1 - c0)
        digests.add(digest_hex)
        last_meta = meta

    assert len(digests) == 1, f"Non-deterministic parity digests: {digests}"
    return {
        "warmup_runs": warmup,
        "recorded_runs": runs,
        "wall": _stats_ns(wall_samples),
        "cpu": _stats_ns(cpu_samples),
        "parity_digest": next(iter(digests)),
        **last_meta,
    }


def _disk_type_best_effort(path: Path) -> str:
    try:
        out = subprocess.check_output(["df", "-T", str(path)], text=True, timeout=3)
        lines = out.strip().splitlines()
        if len(lines) >= 2:
            parts = lines[1].split()
            if len(parts) >= 2:
                return f"{parts[0]} ({parts[1]})"
    except (OSError, subprocess.SubprocessError):
        return "UNKNOWN"
    return "UNKNOWN"


def _cpu_model_best_effort() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.lower().startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "UNKNOWN"


def _git_revision_best_effort() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        ).strip()
        return out or "UNKNOWN"
    except (OSError, subprocess.SubprocessError):
        return "UNKNOWN"


def _observe_transient_journal_bytes(db_path: Path) -> int:
    """Measure transient rollback journal peak size in a separate pre-commit probe."""
    probe = db_path.parent / "probe_journal.sqlite"
    shutil.copy2(db_path, probe)
    probe.chmod(0o600)
    jpath = probe.with_name("probe_journal.sqlite-journal")
    max_bytes = 0
    conn = sqlite3.connect(probe, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE versions SET payload='[]' WHERE symbol='BTCUSDT' AND frame='5m'")
        if jpath.exists():
            max_bytes = jpath.stat().st_size
        conn.execute("ROLLBACK")
    finally:
        conn.close()
        probe.unlink(missing_ok=True)
        jpath.unlink(missing_ok=True)
    return max_bytes


def run_benchmark(work_root: Path, report_path: Path | None = None) -> dict[str, object]:
    """Execute C06 seeded offline cache benchmark and optionally write JSON report."""
    fixtures, fixture_sha = _generate_seeded_fixtures()
    bench_dir = work_root / "c06_bench"
    bench_dir.mkdir(mode=0o700, exist_ok=True)

    # Plan chunk counts / weights (offline only)
    def _plan_total(count_5m: int) -> tuple[int, int]:
        calls = 0
        weight = 0
        width = FRAMES_MS["5m"]
        for sym in SYMBOLS:
            cursor = T0
            end = T0 + count_5m * width
            while cursor < end:
                reqs = plan_chunks(sym, "5m", ((cursor, end),), max_requests=2, max_weight=10)
                calls += len(reqs)
                weight += sum(r.validate(1)[0] for r in reqs)
                cursor = int(reqs[-1].params["endTime"]) + width
        return calls, weight

    plan_2016_calls, plan_2016_weight = _plan_total(2016)
    plan_4032_calls, plan_4032_weight = _plan_total(4032)

    def _cold_fill_scenario(count_5m: int, planned_calls: int, planned_weight: int):
        def _run(tag: str) -> tuple[str, dict[str, object]]:
            root = bench_dir / f"cold_{count_5m}_{tag}"
            if root.exists():
                shutil.rmtree(root)
            root.mkdir(mode=0o700)
            cache = RollingCache(root, "RESEARCH_OFFLINE", create=True)
            total_rows = 0
            last_gen = 0
            for sym in SYMBOLS:
                batch = fixtures[(sym, "5m")][:count_5m]
                last_gen = cache.ingest(batch)
                total_rows += len(batch)
            end_ms = T0 + count_5m * FRAMES_MS["5m"]
            h = sha256()
            for sym in SYMBOLS:
                win = cache.window(sym, "5m", end_ms=end_ms, count=count_5m, as_of_ms=end_ms)
                assert win.status == "OK" and win.observed == count_5m
                h.update(f"{sym}:{win.generation}:{win.bars[-1].close}".encode())
            db_bytes = cache.path.stat().st_size
            shutil.rmtree(root)
            meta: dict[str, object] = {
                "rows": total_rows,
                "generation": last_gen,
                "planned_requests": planned_calls,
                "planned_weight": planned_weight,
                "db_bytes": db_bytes,
            }
            return h.hexdigest(), meta

        return _run

    def _measure_cold_journal_bytes(count_5m: int) -> int:
        root = bench_dir / f"jprobe_{count_5m}"
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(mode=0o700)
        cache = RollingCache(root, "RESEARCH_OFFLINE", create=True)
        for sym in SYMBOLS:
            cache.ingest(fixtures[(sym, "5m")][:count_5m])
        j_bytes = _observe_transient_journal_bytes(cache.path)
        shutil.rmtree(root)
        return j_bytes

    # Steady-state DB prefilled with all 3 symbols x all 5 frames at exact retention cap
    steady_root = bench_dir / "steady_base"
    steady_root.mkdir(mode=0o700, exist_ok=True)
    steady_cache = RollingCache(steady_root, "RESEARCH_OFFLINE", create=True)
    steady_rows = 0
    for sym in SYMBOLS:
        sym_batch = tuple(
            bar
            for frame, cap in RETENTION_OPENS.items()
            for bar in fixtures[(sym, frame)][:cap]
        )
        steady_cache.ingest(sym_batch)
        steady_rows += len(sym_batch)
    steady_db_bytes = steady_cache.path.stat().st_size
    steady_journal_bytes = _observe_transient_journal_bytes(steady_cache.path)
    steady_snapshot_bytes = steady_cache.path.read_bytes()

    def _reset_steady(tag: str) -> RollingCache:
        sub = bench_dir / f"steady_work_{tag}"
        if sub.exists():
            shutil.rmtree(sub)
        sub.mkdir(mode=0o700)
        lane_dir = sub / "radar-v2" / "research_offline"
        lane_dir.parent.mkdir(mode=0o700)
        lane_dir.mkdir(mode=0o700)
        db_file = lane_dir / "bars.sqlite"
        db_file.write_bytes(steady_snapshot_bytes)
        db_file.chmod(0o600)
        return RollingCache(sub, "RESEARCH_OFFLINE", create=False)

    def _run_shift_30(tag: str) -> tuple[str, dict[str, object]]:
        # Setup outside timer? Note _measure_scenario times the whole call; to isolate DB ops,
        # use an isolated copy per tag prepared beforehand.
        cache = prepped_shift[tag]
        cap_5m = RETENTION_OPENS["5m"]
        seq = fixtures[("BTCUSDT", "5m")]
        gen = 0
        for step in range(30):
            gen = cache.ingest((seq[cap_5m + step],))
        end_ms = T0 + (cap_5m + 30) * FRAMES_MS["5m"]
        win = cache.window("BTCUSDT", "5m", end_ms=end_ms, count=cap_5m, as_of_ms=end_ms)
        assert win.status == "OK" and win.observed == cap_5m
        digest_hex = sha256(f"{gen}:{win.bars[0].open_ms}:{win.bars[-1].close}".encode()).hexdigest()
        return digest_hex, {"rows_shifted": 30, "generation": gen, "db_bytes": cache.path.stat().st_size}

    prepped_shift: dict[str, RollingCache] = {}
    for idx in range(WARMUP_RUNS):
        tag = f"warmup_{idx}"
        prepped_shift[tag] = _reset_steady(f"shift_{tag}")
    for idx in range(RECORDED_RUNS):
        tag = f"run_{idx}"
        prepped_shift[tag] = _reset_steady(f"shift_{tag}")

    shift_res = _measure_scenario(_run_shift_30)
    for idx in range(WARMUP_RUNS):
        shutil.rmtree(bench_dir / f"steady_work_shift_warmup_{idx}", ignore_errors=True)
    for idx in range(RECORDED_RUNS):
        shutil.rmtree(bench_dir / f"steady_work_shift_run_{idx}", ignore_errors=True)

    # Idempotent repeat scenario
    idem_batch = fixtures[("BTCUSDT", "5m")][: RETENTION_OPENS["5m"]]

    def _run_idempotent(tag: str) -> tuple[str, dict[str, object]]:
        gen = steady_cache.ingest(idem_batch)
        return sha256(f"idem:{gen}".encode()).hexdigest(), {
            "rows_checked": len(idem_batch),
            "generation": gen,
            "db_bytes": steady_cache.path.stat().st_size,
        }

    idem_res = _measure_scenario(_run_idempotent)

    # Read snapshot across all 3 symbols x 5 retained frames
    def _run_read_snapshot(tag: str) -> tuple[str, dict[str, object]]:
        h = sha256()
        total_obs = 0
        with steady_cache.snapshot() as reader:
            for sym in SYMBOLS:
                for frame, cap in RETENTION_OPENS.items():
                    end_ms = T0 + cap * FRAMES_MS[frame]
                    win = reader.window(sym, frame, end_ms=end_ms, count=cap, as_of_ms=end_ms)
                    refs = reader.version_refs(sym, frame, end_ms=end_ms, count=cap, as_of_ms=end_ms)
                    assert win.status == "OK" and len(refs) == cap
                    total_obs += win.observed
                    h.update(f"{sym}:{frame}:{win.generation}:{win.bars[-1].close}".encode())
        return h.hexdigest(), {"rows_read": total_obs, "db_bytes": steady_db_bytes}

    read_res = _measure_scenario(_run_read_snapshot)

    # Interior conflict + resolution scenario
    prepped_conf: dict[str, RollingCache] = {}
    for idx in range(WARMUP_RUNS):
        prepped_conf[f"warmup_{idx}"] = _reset_steady(f"conf_warmup_{idx}")
    for idx in range(RECORDED_RUNS):
        prepped_conf[f"run_{idx}"] = _reset_steady(f"conf_run_{idx}")

    end_5m_ms = T0 + RETENTION_OPENS["5m"] * FRAMES_MS["5m"]
    interior_idx = 2000
    orig_bar = fixtures[("BTCUSDT", "5m")][interior_idx]
    alt_close = orig_bar.close + D("1.25")
    alt_arr = [
        format(orig_bar.open, "f"),
        format(max(orig_bar.high, alt_close), "f"),
        format(orig_bar.low, "f"),
        format(alt_close, "f"),
        format(orig_bar.volume, "f"),
        format(orig_bar.quote_volume, "f"),
        orig_bar.trade_count,
        format(orig_bar.taker_buy_volume, "f"),
        format(orig_bar.taker_buy_quote_volume, "f"),
    ]
    alt_rsha = _canonical_row_sha(alt_arr)
    conflict_bar = replace(
        orig_bar,
        high=max(orig_bar.high, alt_close),
        close=alt_close,
        available_ms=end_5m_ms + 5000,
        row_sha=alt_rsha,
        source_sha=sha256(f"conflict:{alt_rsha}".encode()).hexdigest(),
    )
    audit_sha = sha256(b"c06-interior-resolve").hexdigest()

    def _run_conflict_resolve(tag: str) -> tuple[str, dict[str, object]]:
        cache = prepped_conf[tag]
        g1 = cache.ingest((conflict_bar,))
        g2 = cache.resolve(
            "BTCUSDT",
            "5m",
            orig_bar.open_ms,
            expected_rev=2,
            choose_rev=1,
            audit_ms=end_5m_ms + 10_000,
            evidence_sha=audit_sha,
        )
        win = cache.window(
            "BTCUSDT", "5m", end_ms=end_5m_ms, count=RETENTION_OPENS["5m"], as_of_ms=end_5m_ms + 10_000
        )
        assert win.status == "OK" and win.bars[interior_idx].close == orig_bar.close
        return sha256(f"{g1}:{g2}:{win.bars[interior_idx].close}".encode()).hexdigest(), {
            "generation": g2,
            "db_bytes": cache.path.stat().st_size,
        }

    conflict_res = _measure_scenario(_run_conflict_resolve)
    for idx in range(WARMUP_RUNS):
        shutil.rmtree(bench_dir / f"steady_work_conf_warmup_{idx}", ignore_errors=True)
    for idx in range(RECORDED_RUNS):
        shutil.rmtree(bench_dir / f"steady_work_conf_run_{idx}", ignore_errors=True)

    # Separate hot-journal recovery benchmark (5 runs after 1 warmup to keep fork overhead bounded)
    hot_wall: list[int] = []
    hot_cpu: list[int] = []
    for idx in range(6):
        hroot = bench_dir / f"hot_rec_{idx}"
        hroot.mkdir(mode=0o700, exist_ok=True)
        hcache = RollingCache(hroot, "RESEARCH_OFFLINE", create=True)
        hcache.ingest(fixtures[("BTCUSDT", "5m")][:100])
        pid = os.fork()
        if pid == 0:
            conn = sqlite3.connect(hcache.path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA cache_size=1")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE versions SET payload='[]' WHERE symbol='BTCUSDT' AND frame='5m'")
            os._exit(91)
        os.waitpid(pid, 0)
        w0 = time.perf_counter_ns()
        c0 = time.process_time_ns()
        RollingCache(hroot, "RESEARCH_OFFLINE", create=True)
        c1 = time.process_time_ns()
        w1 = time.perf_counter_ns()
        if idx >= 1:
            hot_wall.append(w1 - w0)
            hot_cpu.append(c1 - c0)
        shutil.rmtree(hroot)

    cold_2016_res = _measure_scenario(_cold_fill_scenario(2016, plan_2016_calls, plan_2016_weight))
    cold_2016_res["observed_transient_journal_bytes"] = _measure_cold_journal_bytes(2016)
    cold_4032_res = _measure_scenario(_cold_fill_scenario(4032, plan_4032_calls, plan_4032_weight))
    cold_4032_res["observed_transient_journal_bytes"] = _measure_cold_journal_bytes(4032)

    report: dict[str, object] = {
        "task_id": "TASK-S6-CACHE-20261127",
        "scenario_id": "C06",
        "base_revision": "cd8cef634df6075c0bc02ba67240e782e03eb39d",
        "git_revision": _git_revision_best_effort(),
        "generator": GENERATOR_ID,
        "seed": SEED,
        "fixture_sha256": fixture_sha,
        "environment": {
            "python_version": platform.python_version(),
            "sqlite_version": sqlite3.sqlite_version,
            "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "cpu": _cpu_model_best_effort(),
            "disk_type": _disk_type_best_effort(bench_dir),
            "os_cache_condition": "PROCESS_COLD_FILES_OS_PAGE_CACHE_UNCONTROLLED_UNKNOWN",
        },
        "pragmas": {
            "application_id": APP_ID,
            "user_version": USER_VERSION,
            "trusted_schema": "OFF",
            "foreign_keys": "ON",
            "busy_timeout": 3000,
            "temp_store": "MEMORY",
            "writer_journal_mode": "DELETE",
            "writer_synchronous": "FULL",
            "reader_query_only": "ON",
        },
        "steady_state_footprint": {
            "symbols": list(SYMBOLS),
            "frames": dict(RETENTION_OPENS),
            "total_rows": steady_rows,
            "db_bytes": steady_db_bytes,
            "observed_transient_journal_bytes": steady_journal_bytes,
        },
        "scenarios": {
            "cold_fill_2016_x3": cold_2016_res,
            "cold_fill_4032_x3": cold_4032_res,
            "single_bar_shift_30": shift_res,
            "idempotent_repeat": idem_res,
            "read_snapshot_all_frames": read_res,
            "interior_conflict_and_resolve": conflict_res,
            "hot_journal_recovery_separate": {
                "warmup_runs": 1,
                "recorded_runs": 5,
                "wall": _stats_ns(hot_wall),
                "cpu": _stats_ns(hot_cpu),
            },
        },
        "wire_sends": 0,
        "failures": 0,
        "limitations": [
            "OS page cache was not purged between runs; results reflect uncontrolled OS-cache conditions.",
            "VP full stateless recompute and RollingVpAccumulator rebuild are owned by S6-FACTOR/S6-INTEGRATE and are not part of S6-CACHE.",
            "No throughput, disk size, or live rate-limit numerical guarantees are claimed.",
        ],
    }

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def test_s6_cache_c06_benchmark_seeded_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_net(*args: object, **kwargs: object) -> object:
        raise AssertionError("OFFLINE_BENCHMARK_FORBIDS_SOCKET")

    monkeypatch.setattr(socket, "socket", _no_net)
    monkeypatch.setattr(socket, "getaddrinfo", _no_net)

    env_out = os.environ.get("QUANT_S6_BENCHMARK_OUT")
    out_path = Path(env_out) if env_out else (tmp_path / "benchmark_report.json")
    report = run_benchmark(tmp_path, report_path=out_path)

    assert report["wire_sends"] == 0
    assert report["failures"] == 0
    assert out_path.exists()
    scenarios = report["scenarios"]
    assert isinstance(scenarios, dict)
    assert scenarios["cold_fill_2016_x3"]["planned_requests"] == 15
    assert scenarios["cold_fill_2016_x3"]["planned_weight"] == 27
    assert scenarios["cold_fill_4032_x3"]["planned_requests"] == 27
    assert scenarios["cold_fill_4032_x3"]["planned_weight"] == 51
    assert report["steady_state_footprint"]["total_rows"] == 3 * sum(RETENTION_OPENS.values())
