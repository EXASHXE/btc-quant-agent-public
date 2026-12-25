"""Step 4.2 PACK-1 V2 witnesses: zero-I/O scope/wall denial, schema binding, resampling, parity, FundingLedgerV2."""

from __future__ import annotations

import builtins
import datetime as dt
import mmap
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

_PKG_SRC = str(Path(__file__).resolve().parents[2] / "packages" / "quant_research" / "src")
if _PKG_SRC not in sys.path:
    sys.path.insert(0, _PKG_SRC)

from quant_research.step4 import (
    CANONICAL_NORMALIZED_ROOT,
    CANONICAL_SCHEMA_BINDINGS,
    DEFAULT_MANIFEST_PATH,
    DEV_CUTOFF_MS,
    DISCOVERY_END_MS,
    DISCOVERY_START_MS,
    AuthorizedCacheGate,
    CacheAuthorizationError,
    ConsumedDevScope,
    HoldoutBoundaryError,
    SchemaBindingError,
    ScopeAuthorizationError,
    TierAccessError,
    authorize_scoped_dev_file,
    build_dev_file_manifest,
    build_pit_venue_and_feature_status_v2,
    canonical_schema_registry_digest,
    compute_panel_cache_key,
    list_scoped_dev_partitions,
    load_dev_dataset,
    load_dev_parquet,
    load_scoped_dev_dataset,
    resolve_canonical_bindings,
    verify_dataframe_schema,
)
from quant_research.step4.lanes.common import (
    ASOF_MARK_PROXY_LABEL,
    FIVE_MIN_MS,
    HOUR_MS,
    FundingCoverageSpec,
    FundingLedgerV2,
    build_causal_bars_v2,
    build_funding_ledger_v2,
    build_multiclock_asof_panel,
    causal_asof_join_v2,
    resolve_asof_versions,
)

BASE_MS = int(dt.datetime(2024, 1, 1, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)


def _write_pq(path: Path, data: dict[str, list[object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(data), path)
    return path


def _install_target_io_spies(
    monkeypatch: pytest.MonkeyPatch, target_substrings: tuple[str, ...]
) -> list[tuple[str, str]]:
    """Record ANY fs/parquet/mmap/open call whose path matches target_substrings."""
    hits: list[tuple[str, str]] = []

    def _matches(p: object) -> str | None:
        s = str(p)
        for sub in target_substrings:
            if sub in s:
                return s
        return None

    orig_path_stat = Path.stat
    orig_path_lstat = Path.lstat
    orig_path_exists = Path.exists
    orig_path_is_file = Path.is_file
    orig_path_resolve = Path.resolve
    orig_path_iterdir = Path.iterdir
    orig_os_stat = os.stat
    orig_os_lstat = os.lstat
    orig_os_listdir = os.listdir
    orig_os_scandir = os.scandir
    orig_os_realpath = os.path.realpath
    orig_open = builtins.open
    orig_mmap = mmap.mmap
    orig_pq_read = pq.read_table
    orig_pq_pf = pq.ParquetFile
    orig_pq_meta = pq.read_metadata

    def _wrap_method(name: str, orig: object):
        def _inner(self: Path, *args: object, **kwargs: object) -> object:
            m = _matches(self)
            if m is not None:
                hits.append((name, m))
            return orig(self, *args, **kwargs)  # type: ignore[operator]

        return _inner

    def _wrap_func(name: str, orig: object):
        def _inner(first: object = "", *args: object, **kwargs: object) -> object:
            m = _matches(first)
            if m is not None:
                hits.append((name, m))
            return orig(first, *args, **kwargs)  # type: ignore[operator]

        return _inner

    monkeypatch.setattr(Path, "stat", _wrap_method("Path.stat", orig_path_stat))
    monkeypatch.setattr(Path, "lstat", _wrap_method("Path.lstat", orig_path_lstat))
    monkeypatch.setattr(Path, "exists", _wrap_method("Path.exists", orig_path_exists))
    monkeypatch.setattr(Path, "is_file", _wrap_method("Path.is_file", orig_path_is_file))
    monkeypatch.setattr(Path, "resolve", _wrap_method("Path.resolve", orig_path_resolve))
    monkeypatch.setattr(Path, "iterdir", _wrap_method("Path.iterdir", orig_path_iterdir))
    monkeypatch.setattr(os, "stat", _wrap_func("os.stat", orig_os_stat))
    monkeypatch.setattr(os, "lstat", _wrap_func("os.lstat", orig_os_lstat))
    monkeypatch.setattr(os, "listdir", _wrap_func("os.listdir", orig_os_listdir))
    monkeypatch.setattr(os, "scandir", _wrap_func("os.scandir", orig_os_scandir))
    monkeypatch.setattr(os.path, "realpath", _wrap_func("os.path.realpath", orig_os_realpath))
    monkeypatch.setattr(builtins, "open", _wrap_func("builtins.open", orig_open))
    monkeypatch.setattr(mmap, "mmap", _wrap_func("mmap.mmap", orig_mmap))
    monkeypatch.setattr(pq, "read_table", _wrap_func("pq.read_table", orig_pq_read))
    monkeypatch.setattr(pq, "ParquetFile", _wrap_func("pq.ParquetFile", orig_pq_pf))
    monkeypatch.setattr(pq, "read_metadata", _wrap_func("pq.read_metadata", orig_pq_meta))
    return hits


def _make_5m_klines(
    start_ms: int,
    n: int,
    *,
    base_px: float = 100.0,
    vol: float = 1000.0,
    delay_by_idx: dict[int, int] | None = None,
) -> pd.DataFrame:
    delays = delay_by_idx or {}
    rows = []
    for i in range(n):
        oms = start_ms + i * FIVE_MIN_MS
        cms = oms + FIVE_MIN_MS
        ams = cms + int(delays.get(i, 0))
        op = base_px + 0.1 * i
        cl = op + 0.05
        hi = max(op, cl) + 0.25
        lo = min(op, cl) - 0.20
        rows.append(
            {
                "open_ms": oms,
                "close_ms": cms,
                "available_ms": ams,
                "open": op,
                "high": hi,
                "low": lo,
                "close": cl,
                "volume": vol,
                "quote_volume": vol * cl,
                "trade_count": 50,
                "taker_buy_volume": vol * 0.6,
                "taker_buy_quote_volume": vol * 0.6 * cl,
                "taker_sell_volume": vol * 0.4,
                "taker_sell_quote_volume": vol * 0.4 * cl,
            }
        )
    return pd.DataFrame(rows)


def test_zero_io_denial_forbidden_mixed_escape_hype_tier_and_cache_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare synthetic partitions and manifest BEFORE activating spies.
    good_disc = _write_pq(
        tmp_path / "norm/market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2024-01/part-000.parquet",
        {"open_ms": [BASE_MS], "close_ms": [BASE_MS + FIVE_MIN_MS], "available_ms": [BASE_MS + FIVE_MIN_MS], "close": [100.0]},
    )
    sel_file = _write_pq(
        tmp_path / "norm/market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2025-06/part-000.parquet",
        {"open_ms": [DISCOVERY_END_MS + FIVE_MIN_MS], "close": [100.0]},
    )
    mixed_wall = _write_pq(
        tmp_path / "norm/market_type=perp/symbol=ETHUSDT/dataset=klines/frame=5m/period=2024-06/part-000.parquet",
        {"open_ms": [BASE_MS, DEV_CUTOFF_MS], "close": [10.0, 11.0]},
    )
    wall_only = _write_pq(
        tmp_path / "norm/market_type=perp/symbol=SOLUSDT/dataset=klines/frame=5m/period=2026-04/wall_only.parquet",
        {"open_ms": [DEV_CUTOFF_MS - FIVE_MIN_MS], "available_ms": [DEV_CUTOFF_MS], "close": [50.0]},
    )
    hype_file = _write_pq(
        tmp_path / "norm/market_type=perp/symbol=HYPEUSDT/dataset=klines/frame=5m/period=2025-06/hype.parquet",
        {"open_ms": [DISCOVERY_END_MS + FIVE_MIN_MS], "close": [20.0]},
    )
    unlisted = _write_pq(
        tmp_path / "norm/unlisted_spy_target.parquet",
        {"open_ms": [BASE_MS], "close": [1.0]},
    )

    mf_path = tmp_path / "dev_manifest.json"
    build_dev_file_manifest(
        [
            {"path": good_disc, "root_id": "normalized", "dataset": "klines", "symbol": "BTCUSDT", "period": "2024-01", "market_type": "perp", "frame": "5m"},
            {"path": sel_file, "root_id": "normalized", "dataset": "klines", "symbol": "BTCUSDT", "period": "2025-06", "market_type": "perp", "frame": "5m"},
            {"path": mixed_wall, "root_id": "normalized", "dataset": "klines", "symbol": "ETHUSDT", "period": "2024-06", "market_type": "perp", "frame": "5m"},
            {"path": wall_only, "root_id": "normalized", "dataset": "klines", "symbol": "SOLUSDT", "period": "2026-04", "market_type": "perp", "frame": "5m"},
            {"path": hype_file, "root_id": "normalized", "dataset": "klines", "symbol": "HYPEUSDT", "period": "2025-06", "market_type": "perp", "frame": "5m"},
        ],
        output_path=mf_path,
        strict=False,
    )

    cache_root = tmp_path / "panel_cache"
    cache_root.mkdir()
    scope_disc = ConsumedDevScope(
        start_ms=DISCOVERY_START_MS,
        end_ms=DISCOVERY_END_MS,
        tiers=("discovery",),
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    )
    gate = AuthorizedCacheGate(
        cache_root,
        manifest_sha256="a" * 64,
        schema_digest=canonical_schema_registry_digest(),
        rules_digest="b" * 64,
        code_digest="c" * 64,
    )
    valid_key = compute_panel_cache_key(
        scope_disc,
        manifest_sha256="a" * 64,
        schema_digest=canonical_schema_registry_digest(),
        rules_digest="b" * 64,
        code_digest="c" * 64,
        clocks=("5m", "1h"),
    )
    cache_bypass_target = cache_root / "bypass_spy_cache.json"
    cache_escape_target = cache_root / ".." / "escape_spy_cache.json"

    # Activate spies covering EVERY forbidden/denied path!
    spy_targets = (
        "s3_holdout",
        "period=2026-05",
        "prospective",
        "unlisted_spy_target",
        "period=2024-06",
        "wall_only.parquet",
        "hype.parquet",
        "period=2025-06",
        "bypass_spy_cache",
        "escape_spy_cache",
    )
    hits = _install_target_io_spies(monkeypatch, spy_targets)

    # 1. Forbidden sealed/marker paths
    for bad in (
        "/synthetic/s3_holdout_sealed/part.parquet",
        str(tmp_path / "norm/period=2026-05/part-000.parquet"),
        str(tmp_path / "prospective/a.parquet"),
        str(tmp_path / "norm/../s3_holdout/x.parquet"),
    ):
        with pytest.raises(HoldoutBoundaryError):
            load_dev_parquet(bad, manifest_path=mf_path)

    # 2. Unknown / unlisted file
    with pytest.raises(HoldoutBoundaryError):
        load_dev_parquet(unlisted, manifest_path=mf_path)

    # 3. Mixed-wall file
    with pytest.raises(HoldoutBoundaryError):
        load_dev_parquet(mixed_wall, manifest_path=mf_path)

    # 4. Wall-only availability file (single 23:55 April 30 bar available at W)
    with pytest.raises(HoldoutBoundaryError):
        load_dev_parquet(wall_only, tier="internal_audit", allow_frozen_internal_audit=True, manifest_path=mf_path)

    # 5. HYPEUSDT excluded at scope & loader level
    with pytest.raises(ScopeAuthorizationError):
        ConsumedDevScope(
            start_ms=DISCOVERY_START_MS,
            end_ms=DISCOVERY_END_MS,
            tiers=("discovery",),
            symbols=("BTCUSDT", "HYPEUSDT"),
        )
    with pytest.raises(ScopeAuthorizationError):
        load_dev_dataset("HYPEUSDT", "klines", tier="selection", allow_selection=True, manifest_path=mf_path)
    with pytest.raises(ScopeAuthorizationError):
        load_dev_parquet(hype_file, tier="selection", allow_selection=True, manifest_path=mf_path)

    # 6. Tier mismatch (selection partition under discovery scope)
    with pytest.raises(TierAccessError):
        authorize_scoped_dev_file(sel_file, scope=scope_disc, manifest_path=mf_path)
    with pytest.raises(TierAccessError):
        load_dev_parquet(sel_file, tier="discovery", manifest_path=mf_path)

    # 7. Cache bypass: missing scope, wrong key, wrong filename, escaping path
    with pytest.raises(CacheAuthorizationError):
        gate.read_json(cache_bypass_target, scope=None, expected_key=valid_key, clocks=("5m", "1h"))
    with pytest.raises(CacheAuthorizationError):
        gate.read_json(cache_bypass_target, scope=scope_disc, expected_key="wrong_key", clocks=("5m", "1h"))
    with pytest.raises(CacheAuthorizationError):
        gate.read_json(cache_bypass_target, scope=scope_disc, expected_key=valid_key, clocks=("5m", "1h"))
    with pytest.raises(HoldoutBoundaryError):
        gate.read_json(cache_escape_target, scope=scope_disc, expected_key=valid_key, clocks=("5m", "1h"))

    # CRITICAL INVARIANT: literally ZERO I/O calls occurred on ANY denied target!
    assert hits == [], f"Unexpected I/O on denied targets: {hits}"

    # Sanity: valid cache write & read succeeds with checksum verification.
    good_cache = cache_root / f"panel_{valid_key}.json"
    gate.write_json(good_cache, {"rows": 1}, scope=scope_disc, expected_key=valid_key, clocks=("5m", "1h"))
    assert gate.read_json(good_cache, scope=scope_disc, expected_key=valid_key, clocks=("5m", "1h")) == {"rows": 1}


def test_wall_equality_rejected_across_loader_resampler_pit_and_funding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import json

    # Pre-wall 2026-04-30 23:50 (available 23:55 < W) and 23:55 (available W = 1777593600000).
    t_2350 = DEV_CUTOFF_MS - 2 * FIVE_MIN_MS
    t_2355 = DEV_CUTOFF_MS - FIVE_MIN_MS

    # 1. Clean strictly pre-wall partition (all source and availability strictly < W) is authorized.
    p_clean = _write_pq(
        tmp_path / "norm/market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2026-04/clean_prewall.parquet",
        {
            "open_ms": [t_2350],
            "close_ms": [t_2355],
            "available_ms": [t_2355],
            "open": [100.0],
            "high": [102.0],
            "low": [99.0],
            "close": [101.0],
            "volume": [50.0],
        },
    )
    # 2. Mixed-availability partition: max_ts_ms < W, max_available_ms == W.
    p_mixed_disk = _write_pq(
        tmp_path / "norm/market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2026-04/mixed_on_disk.parquet",
        {
            "open_ms": [t_2350, t_2355],
            "close_ms": [t_2355, DEV_CUTOFF_MS],
            "available_ms": [t_2355, DEV_CUTOFF_MS],
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [50.0, 60.0],
        },
    )
    # build_dev_file_manifest MUST fail closed on mixed-availability partition regardless of optional flags!
    mixed_spec = {
        "path": p_mixed_disk,
        "root_id": "normalized",
        "dataset": "klines",
        "symbol": "BTCUSDT",
        "period": "2026-04",
        "market_type": "perp",
        "frame": "5m",
    }
    with pytest.raises(HoldoutBoundaryError):
        build_dev_file_manifest([mixed_spec], strict=True, strict_available_lt_wall=False)
    mf_mixed_built = build_dev_file_manifest([mixed_spec], strict=False, strict_available_lt_wall=False)
    assert mf_mixed_built["rejected_count"] == 1
    assert mf_mixed_built["authorized_count"] == 0

    # Synthetic manifest marking a fictitious mixed-availability partition as "authorized":
    # ALL entrypoints MUST deny it pre-open with ZERO target I/O (incl. os.path.realpath),
    # regardless of strict_partition_avail_lt_wall=True OR False!
    fictitious_mixed = tmp_path / "fictitious_mixed_wall_target.parquet"
    mf_fict = tmp_path / "mf_fict_mixed.json"
    mf_fict.write_text(
        json.dumps(
            {
                "files": {
                    str(fictitious_mixed): {
                        "root_id": "normalized",
                        "dataset": "klines",
                        "symbol": "BTCUSDT",
                        "period": "2026-04",
                        "market_type": "perp",
                        "frame": "5m",
                        "ts_col": "open_ms",
                        "has_avail": True,
                        "min_ts_ms": t_2350,
                        "max_ts_ms": t_2355,
                        "min_available_ms": t_2355,
                        "max_available_ms": DEV_CUTOFF_MS,
                        "size_bytes": 128,
                        "status": "authorized",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    mf_clean = tmp_path / "mf_clean.json"
    build_dev_file_manifest(
        [
            {
                "path": p_clean,
                "root_id": "normalized",
                "dataset": "klines",
                "symbol": "BTCUSDT",
                "period": "2026-04",
                "market_type": "perp",
                "frame": "5m",
            }
        ],
        output_path=mf_clean,
    )

    cache_root = tmp_path / "wall_cache"
    cache_root.mkdir()
    gate = AuthorizedCacheGate(
        cache_root,
        manifest_sha256="a" * 64,
        schema_digest=canonical_schema_registry_digest(),
        rules_digest="b" * 64,
        code_digest="c" * 64,
    )
    permissive_scope = ConsumedDevScope.default_full_consumed_dev(
        symbols=("BTCUSDT",), strict_partition_avail_lt_wall=False
    )
    default_scope = ConsumedDevScope.default_full_consumed_dev(symbols=("BTCUSDT",))
    assert default_scope.strict_partition_avail_lt_wall is True

    perm_key = compute_panel_cache_key(
        permissive_scope,
        manifest_sha256="a" * 64,
        schema_digest=canonical_schema_registry_digest(),
        rules_digest="b" * 64,
        code_digest="c" * 64,
        clocks=("5m",),
    )
    strict_key = compute_panel_cache_key(
        default_scope,
        manifest_sha256="a" * 64,
        schema_digest=canonical_schema_registry_digest(),
        rules_digest="b" * 64,
        code_digest="c" * 64,
        clocks=("5m",),
    )
    wall_cache_target = cache_root / f"mixed_cache_spy_{strict_key}.json"
    perm_cache_target = cache_root / f"perm_cache_spy_{perm_key}.json"

    hits = _install_target_io_spies(
        monkeypatch,
        ("fictitious_mixed_wall_target.parquet", "mixed_cache_spy_", "perm_cache_spy_"),
    )

    # Every loader entrypoint denies mixed-availability partition pre-open regardless of flag!
    for sc in (default_scope, permissive_scope):
        with pytest.raises(HoldoutBoundaryError):
            authorize_scoped_dev_file(fictitious_mixed, scope=sc, manifest_path=mf_fict)
        with pytest.raises(HoldoutBoundaryError):
            list_scoped_dev_partitions(sc, "BTCUSDT", "klines", manifest_path=mf_fict)
        with pytest.raises(HoldoutBoundaryError):
            load_scoped_dev_dataset(sc, "BTCUSDT", "klines", manifest_path=mf_fict, verify_schema=False)
    for flag in (True, False):
        with pytest.raises(HoldoutBoundaryError):
            load_dev_parquet(
                fictitious_mixed,
                tier="internal_audit",
                allow_frozen_internal_audit=True,
                manifest_path=mf_fict,
                strict_partition_avail_lt_wall=flag,
            )
        with pytest.raises(HoldoutBoundaryError):
            load_dev_dataset(
                "BTCUSDT",
                "klines",
                tier="internal_audit",
                allow_frozen_internal_audit=True,
                manifest_path=mf_fict,
                strict_partition_avail_lt_wall=flag,
            )

    # Cache gate denies permissive scope, non-strict policy, and wall-touching metadata pre-open!
    with pytest.raises(CacheAuthorizationError):
        gate.read_json(perm_cache_target, scope=permissive_scope, expected_key=perm_key, clocks=("5m",))
    with pytest.raises(CacheAuthorizationError):
        gate.read_json(
            wall_cache_target,
            scope=default_scope,
            expected_key=strict_key,
            clocks=("5m",),
            availability_policy="permissive_read_then_filter",
        )
    with pytest.raises(HoldoutBoundaryError):
        gate.read_json(
            wall_cache_target,
            scope=default_scope,
            expected_key=strict_key,
            clocks=("5m",),
            extra={"max_available_ms": DEV_CUTOFF_MS},
        )
    assert hits == [], f"Forbidden target I/O detected on mixed-wall/cache targets: {hits}"

    # decision_ms == W MUST raise HoldoutBoundaryError pre-open even on clean pre-wall partition.
    with pytest.raises(HoldoutBoundaryError):
        load_dev_parquet(
            p_clean,
            tier="internal_audit",
            allow_frozen_internal_audit=True,
            decision_ms=DEV_CUTOFF_MS,
            manifest_path=mf_clean,
        )

    # Clean strictly pre-wall partition loads cleanly and verifies < W.
    df_loaded = load_scoped_dev_dataset(
        default_scope, "BTCUSDT", "klines", manifest_path=mf_clean, verify_schema=False
    )
    assert df_loaded["open_ms"].tolist() == [t_2350]
    assert df_loaded["available_ms"].tolist() == [t_2355]
    assert int(df_loaded["available_ms"].max()) < DEV_CUTOFF_MS

    # Conflicting duplicate raw funding rows MUST NOT be silently dropped before integrity checks (Finding C).
    t_dup = BASE_MS + 2 * FIVE_MIN_MS
    p_dup_fund = _write_pq(
        tmp_path / "norm/dup_funding.parquet",
        {
            "funding_time_ms": [t_dup, t_dup],
            "available_ms": [t_dup, t_dup],
            "interval_hours": [8, 8],
            "funding_rate": [0.001, -0.001],
            "mark_price": [None, None],
        },
    )
    mf_dup = tmp_path / "mf_dup_fund.json"
    mf_dup.write_text(
        json.dumps(
            {
                "files": {
                    str(p_dup_fund): {
                        "status": "authorized",
                        "symbol": "BTCUSDT",
                        "dataset": "funding",
                        "market_type": "perp",
                        "frame": "settlement",
                        "period": "2024-01",
                        "root_id": "normalized",
                        "has_avail": True,
                        "min_ts_ms": t_dup,
                        "max_ts_ms": t_dup,
                        "min_available_ms": t_dup,
                        "max_available_ms": t_dup,
                        "size_bytes": p_dup_fund.stat().st_size,
                        "sha256": hashlib.sha256(p_dup_fund.read_bytes()).hexdigest(),
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    scope_dup = ConsumedDevScope(BASE_MS, BASE_MS + 9 * FIVE_MIN_MS, ("discovery",), ("BTCUSDT",))
    df_dup = load_scoped_dev_dataset(
        scope_dup, "BTCUSDT", "funding", frame="settlement", manifest_path=mf_dup, verify_schema=False
    )
    assert len(df_dup) == 2
    assert sorted(df_dup["funding_rate"].tolist()) == [-0.001, 0.001]
    led_dup = build_funding_ledger_v2(
        df_dup,
        _make_5m_klines(BASE_MS, 9),
        symbol="BTCUSDT",
        coverage_spec=FundingCoverageSpec("BTCUSDT", BASE_MS, BASE_MS + 9 * FIVE_MIN_MS, "EVIDENCED_COMPLETE"),
    )
    ok_dup, dup_reasons = led_dup.validate_exposure_interval(BASE_MS, t_dup)
    assert not ok_dup
    assert led_dup.audit.conflicting_duplicate_times == (t_dup,)
    assert any("conflicting_duplicate_funding_event" in r for r in dup_reasons)

    # Passing a row with available_ms == W directly into resampler, PIT v2, or funding raises!
    raw_at_wall = pd.DataFrame(
        {
            "open_ms": [t_2355],
            "close_ms": [DEV_CUTOFF_MS],
            "available_ms": [DEV_CUTOFF_MS],
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.5],
            "volume": [10.0],
        }
    )
    with pytest.raises(HoldoutBoundaryError):
        build_causal_bars_v2(raw_at_wall, target_frame="5m")
    with pytest.raises(HoldoutBoundaryError):
        build_pit_venue_and_feature_status_v2("BTCUSDT", raw_at_wall)
    with pytest.raises(HoldoutBoundaryError):
        build_funding_ledger_v2(
            pd.DataFrame({"funding_time_ms": [t_2355], "funding_rate": [0.001], "interval_hours": [8], "available_ms": [DEV_CUTOFF_MS]}),
            raw_at_wall,
            symbol="BTCUSDT",
        )


def test_resampling_gaps_duplicates_delayed_spot_multiclock_and_prefix_parity() -> None:
    # Build 24 hours of 5m bars (288 bars = 1 full 1d bar + 6 4h bars + 24 1h bars).
    raw = _make_5m_klines(BASE_MS, 288, base_px=100.0, vol=10.0, delay_by_idx={11: 476})

    # 1. Clean 1h, 15m, 4h, 1d resampling + SOL-like +476ms delayed 00:55 bar availability!
    b1h = build_causal_bars_v2(raw, target_frame="1h")
    assert len(b1h) == 24
    assert b1h["bar_valid"].all()
    assert int(b1h.iloc[0]["available_ms"]) == BASE_MS + HOUR_MS + 476
    assert int(b1h.iloc[1]["available_ms"]) == BASE_MS + 2 * HOUR_MS
    assert b1h.iloc[0]["volume"] == pytest.approx(120.0)
    assert b1h.iloc[0]["open"] == pytest.approx(raw.iloc[0]["open"])
    assert b1h.iloc[0]["close"] == pytest.approx(raw.iloc[11]["close"])
    assert b1h.iloc[0]["high"] == pytest.approx(raw.iloc[:12]["high"].max())
    assert b1h.iloc[0]["low"] == pytest.approx(raw.iloc[:12]["low"].min())

    # Delayed bar MUST NOT be valid/available at exact hour close (before +476ms)!
    b1h_at_close = build_causal_bars_v2(raw, target_frame="1h", decision_ms=BASE_MS + HOUR_MS)
    assert not b1h_at_close["bar_valid"].any()
    b1h_after_delay = build_causal_bars_v2(raw, target_frame="1h", decision_ms=BASE_MS + HOUR_MS + 476)
    assert len(b1h_after_delay.loc[b1h_after_delay["bar_valid"]]) == 1

    b15m = build_causal_bars_v2(raw, target_frame="15m")
    b4h = build_causal_bars_v2(raw, target_frame="4h")
    b1d = build_causal_bars_v2(raw, target_frame="1d")
    assert len(b15m) == 96 and b15m["bar_valid"].all()
    assert len(b4h) == 6 and b4h["bar_valid"].all()
    assert len(b1d) == 1 and b1d["bar_valid"].all()

    # 2. Missing 5m bar -> flagged gap, invalid bar, NaN OHLC (no fabrication!).
    raw_gap = raw.drop(index=[15]).reset_index(drop=True)  # drops 01:15 in hour 1
    b1h_gap = build_causal_bars_v2(raw_gap, target_frame="1h")
    assert bool(b1h_gap.iloc[0]["bar_valid"])
    assert not bool(b1h_gap.iloc[1]["bar_valid"])
    assert bool(b1h_gap.iloc[1]["has_gap"])
    assert int(b1h_gap.iloc[1]["missing_constituents"]) == 1
    assert np.isnan(b1h_gap.iloc[1]["close"])

    # 3. Duplicate 5m bar -> flagged duplicate, invalid bar!
    raw_dup = pd.concat([raw, raw.iloc[[25]]], ignore_index=True)
    b1h_dup = build_causal_bars_v2(raw_dup, target_frame="1h")
    assert not bool(b1h_dup.iloc[2]["bar_valid"])
    assert bool(b1h_dup.iloc[2]["has_duplicate"])
    assert np.isnan(b1h_dup.iloc[2]["open"])

    # 4. Invalid OHLC (high < close) -> flagged invalid OHLC!
    raw_bad = raw.copy()
    raw_bad.loc[30, "high"] = raw_bad.loc[30, "low"] - 1.0
    b1h_bad = build_causal_bars_v2(raw_bad, target_frame="1h")
    assert not bool(b1h_bad.iloc[2]["bar_valid"])
    assert bool(b1h_bad.iloc[2]["has_invalid_ohlc"])

    # 5. Multi-clock aligned warmups & strict prefix parity under future perturbation!
    cutoff_t = BASE_MS + 12 * HOUR_MS
    grid = [BASE_MS + k * HOUR_MS for k in range(1, 25)]
    panel_full = build_multiclock_asof_panel(
        raw,
        grid,
        clocks=("5m", "15m", "1h", "4h"),
        warmup_bars_by_clock={"5m": 12, "15m": 4, "1h": 2, "4h": 1},
    )
    # Perturb EVERY future row with available_ms > cutoff_t wildly!
    raw_pert = raw.copy()
    fut = raw_pert["available_ms"] > cutoff_t
    raw_pert.loc[fut, ["open", "high", "low", "close"]] *= 9.5
    raw_pert.loc[fut, "volume"] = 0.0
    panel_pert = build_multiclock_asof_panel(
        raw_pert,
        grid,
        clocks=("5m", "15m", "1h", "4h"),
        warmup_bars_by_clock={"5m": 12, "15m": 4, "1h": 2, "4h": 1},
    )
    pre_full = panel_full.loc[panel_full["decision_ms"] <= cutoff_t].reset_index(drop=True)
    pre_pert = panel_pert.loc[panel_pert["decision_ms"] <= cutoff_t].reset_index(drop=True)
    pd.testing.assert_frame_equal(pre_full, pre_pert, check_exact=True)
    # Warmup readiness: 4h bar completes only at BASE_MS + 4h!
    assert not bool(pre_full.loc[pre_full["decision_ms"] == BASE_MS + 3 * HOUR_MS, "all_clocks_ready"].iloc[0])
    assert bool(pre_full.loc[pre_full["decision_ms"] == BASE_MS + 4 * HOUR_MS, "all_clocks_ready"].iloc[0])

    # 6. Versioned as-of revision resolution (future revision NEVER leaks to earlier decision!).
    revs = pd.DataFrame(
        {
            "obs_ms": [BASE_MS, BASE_MS, BASE_MS + HOUR_MS],
            "available_ms": [BASE_MS + 1000, BASE_MS + 2 * HOUR_MS, BASE_MS + HOUR_MS + 1000],
            "version": [1, 2, 1],
            "val": [10.0, 99.0, 20.0],
        }
    )
    snap_early = resolve_asof_versions(revs, decision_ms=BASE_MS + 300_000, obs_time_col="obs_ms", version_col="version")
    assert snap_early["val"].tolist() == [10.0]
    decs = pd.DataFrame({"decision_ms": [BASE_MS + 300_000, BASE_MS + 3 * HOUR_MS]})
    joined_rev = causal_asof_join_v2(
        decs, revs, obs_time_col="obs_ms", version_col="version", feature_cols=["obs_ms", "val"]
    )
    assert joined_rev["val"].tolist() == [10.0, 20.0]

    # 7. Late feature (available_ms > decision_ms) and feature at wall W both rejected!
    late_feat = pd.DataFrame({"available_ms": [BASE_MS + HOUR_MS], "x": [1.0]})
    early_dec = pd.DataFrame({"decision_ms": [BASE_MS]})
    j_late = causal_asof_join_v2(early_dec, late_feat, feature_cols=["x"], allow_null_feature=True)
    assert pd.isna(j_late["x"].iloc[0])
    with pytest.raises(AssertionError):
        causal_asof_join_v2(early_dec, late_feat, feature_cols=["x"], allow_null_feature=False)
    wall_feat = pd.DataFrame({"available_ms": [DEV_CUTOFF_MS], "x": [1.0]})
    with pytest.raises(HoldoutBoundaryError):
        causal_asof_join_v2(early_dec, wall_feat, feature_cols=["x"])


def test_funding_ledger_v2_sol_cadence_jitter_gaps_duplicates_stale_marks_and_feature_gate() -> None:
    # SOL-style cadence shifts: 8h -> 4h -> 2h -> 8h with +18ms jitter and 100% null funding.mark_price.
    t0 = BASE_MS
    t1 = t0 + 8 * HOUR_MS + 18
    t2 = t1 + 4 * HOUR_MS - 12
    t3 = t2 + 2 * HOUR_MS + 5
    t4 = t3 + 2 * HOUR_MS
    f_df = pd.DataFrame(
        {
            "funding_time_ms": [t0, t1, t2, t3, t4],
            "available_ms": [t0, t1, t2, t3, t4],
            "funding_rate": [0.001, 0.002, -0.0005, 0.001, 0.0005],
            "interval_hours": [8, 4, 2, 2, 8],
            "mark_price": [np.nan] * 5,
        }
    )
    # Build completed 5m mark bars ending strictly <= each settlement with age <= 300_000ms.
    m_rows = []
    for t_ev, px in [(t0, 100.0), (t1, 110.0), (t2, 105.0), (t3, 102.0), (t4, 108.0)]:
        b_end = (t_ev // FIVE_MIN_MS) * FIVE_MIN_MS
        m_rows.append(
            {
                "open_ms": b_end - FIVE_MIN_MS,
                "close_ms": b_end,
                "available_ms": b_end,
                "open": px - 1.0,
                "high": px + 2.0,
                "low": px - 2.0,
                "close": px,
            }
        )
    m_df = pd.DataFrame(m_rows)
    cov = FundingCoverageSpec(
        symbol="SOLUSDT",
        coverage_start_ms=t0 - HOUR_MS,
        coverage_end_ms=t4 + 8 * HOUR_MS,
        coverage_status="EVIDENCED_COMPLETE",
    )
    led = build_funding_ledger_v2(f_df, m_df, symbol="SOLUSDT", coverage_spec=cov)
    assert led.audit.mark_price_status == ASOF_MARK_PROXY_LABEL
    assert led.audit.observed_cadence_hours == (2, 4, 8)
    assert led.audit.cadence_gap_intervals == ()
    assert led.audit.conflicting_duplicate_times == ()
    assert led.audit.stale_or_missing_mark_times == ()
    ok, reasons = led.validate_exposure_interval(t0, t4)
    assert ok and reasons == ()

    # Feature publication unverified by default -> funding features disabled independently of accounting!
    assert not led.audit.feature_release_verified
    assert led.visible_funding_features(t4).empty

    # Hand oracle cashflow signs at t0: q=+2, m=1, M=100, rate=+0.001 => -0.20 USDT.
    ev0 = led.settlements_in(t0 - 1, t0)[0]
    assert FundingLedgerV2.cashflow_for_event(ev0, signed_pre_fill_units=2.0, multiplier=1.0) == pytest.approx(-0.20)
    assert FundingLedgerV2.cashflow_for_event(ev0, signed_pre_fill_units=-2.0, multiplier=1.0) == pytest.approx(0.20)
    ev2 = led.settlements_in(t2 - 1, t2)[0]  # rate = -0.0005, M = 105
    assert FundingLedgerV2.cashflow_for_event(ev2, signed_pre_fill_units=2.0, multiplier=1.0) == pytest.approx(0.105)
    assert FundingLedgerV2.cashflow_for_event(ev2, signed_pre_fill_units=-2.0, multiplier=1.0) == pytest.approx(-0.105)

    # +-100ms boundary sensitivity on entry at exact hour (t1 - 18ms):
    # t1 is +18ms after entry -> 0ms and +100ms include t1; -100ms shifts t1 to -82ms (excludes t1).
    entry_exact = t1 - 18
    sens = led.boundary_sensitivity_report(signed_units=2.0, entry_ms=entry_exact, exit_ms=t1 + HOUR_MS)
    assert sens["by_shift"]["-100ms"]["n_events"] == 0
    assert sens["by_shift"]["+0ms"]["n_events"] == 1
    assert sens["by_shift"]["+100ms"]["n_events"] == 1

    # Conflicting duplicate fails closed!
    f_dup = pd.concat(
        [f_df, pd.DataFrame({"funding_time_ms": [t1], "available_ms": [t1], "funding_rate": [0.009], "interval_hours": [4], "mark_price": [np.nan]})],
        ignore_index=True,
    )
    led_dup = build_funding_ledger_v2(f_dup, m_df, symbol="SOLUSDT", coverage_spec=cov)
    ok_d, r_d = led_dup.validate_exposure_interval(t0, t2)
    assert not ok_d and any("conflicting_duplicate" in x for x in r_d)

    # Missing required settlement event fails closed (drop t2)!
    led_gap = build_funding_ledger_v2(f_df.drop(index=[2]), m_df, symbol="SOLUSDT", coverage_spec=cov)
    ok_g, r_g = led_gap.validate_exposure_interval(t1, t3)
    assert not ok_g and any("missing_funding_cadence_gap" in x for x in r_g)

    # Unknown coverage fails closed (never silently zeroed)!
    led_unk = build_funding_ledger_v2(f_df.iloc[:0], m_df, symbol="SOLUSDT", coverage_spec=None)
    ok_u, r_u = led_unk.validate_exposure_interval(t0, t1)
    assert not ok_u and "unknown_funding_coverage" in r_u

    # Evidenced empty coverage passes cleanly!
    cov_empty = FundingCoverageSpec(
        symbol="SOLUSDT", coverage_start_ms=t0, coverage_end_ms=t1, coverage_status="EVIDENCED_EMPTY"
    )
    led_empty = build_funding_ledger_v2(f_df.iloc[:0], m_df, symbol="SOLUSDT", coverage_spec=cov_empty)
    ok_e, r_e = led_empty.validate_exposure_interval(t0, t1)
    assert ok_e and r_e == ()

    # Stale mark (>300_000ms) and future mark (mark_end_ms > e) both fail closed!
    m_stale = pd.DataFrame(
        {
            "open_ms": [t0 - 2 * FIVE_MIN_MS - 1],
            "close_ms": [t0 - FIVE_MIN_MS - 1],  # age = 300_001 ms > 300_000 ms!
            "available_ms": [t0 - FIVE_MIN_MS - 1],
            "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.0],
        }
    )
    led_stale = build_funding_ledger_v2(f_df.iloc[:1], m_stale, symbol="SOLUSDT", coverage_spec=cov)
    ok_s, r_s = led_stale.validate_exposure_interval(t0 - 1, t0)
    assert not ok_s and any("stale_or_missing_funding_mark" in x for x in r_s)

    m_future = pd.DataFrame(
        {
            "open_ms": [t0],
            "close_ms": [t0 + FIVE_MIN_MS],  # future relative to t0!
            "available_ms": [t0 + FIVE_MIN_MS],
            "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.0],
        }
    )
    led_fut = build_funding_ledger_v2(f_df.iloc[:1], m_future, symbol="SOLUSDT", coverage_spec=cov)
    ok_f, r_f = led_fut.validate_exposure_interval(t0 - 1, t0)
    assert not ok_f and any("stale_or_missing_funding_mark" in x for x in r_f)

    # Schema binding rejects alias guessing (wrong physical column name)!
    bad_alias = pd.DataFrame({"timestamp_ms": [t0], "rate": [0.001]})
    with pytest.raises(SchemaBindingError):
        build_funding_ledger_v2(bad_alias, m_df, symbol="SOLUSDT", coverage_spec=cov)


def test_real_canonical_schema_bindings_sol_nov2022_only() -> None:
    """Verify real canonical bindings and strictly pre-wall SOL Nov 2022 (ZERO mixed-wall/April reads)."""
    if not CANONICAL_NORMALIZED_ROOT.is_dir() or not DEFAULT_MANIFEST_PATH.is_file():
        pytest.skip("Canonical DEV dataset or manifest not mounted in this environment")
    bindings = resolve_canonical_bindings()
    assert bindings["manifest_excluded_hype_files"] > 0
    assert bindings["dev_cutoff_ms"] == DEV_CUTOFF_MS

    # Strictly pre-wall November 2022 window for SOLUSDT only (never touches 2026-04 or sealed partitions).
    nov_start = int(dt.datetime(2022, 11, 1, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)
    nov_end = int(dt.datetime(2022, 12, 1, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)
    sol_start = int(dt.datetime(2022, 11, 8, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)
    sol_end = int(dt.datetime(2022, 11, 13, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)
    scope_sol = ConsumedDevScope(
        start_ms=nov_start,
        end_ms=nov_end,
        tiers=("discovery",),
        symbols=("SOLUSDT",),
        strict_partition_avail_lt_wall=True,
    )
    f_sol = load_scoped_dev_dataset(scope_sol, "SOLUSDT", "funding", frame="settlement")
    f_sol = f_sol.loc[(f_sol["funding_time_ms"] >= sol_start) & (f_sol["funding_time_ms"] < sol_end)]
    m_sol = load_scoped_dev_dataset(scope_sol, "SOLUSDT", "mark_klines", frame="5m")
    m_sol = m_sol.loc[(m_sol["open_ms"] >= sol_start - HOUR_MS) & (m_sol["open_ms"] < sol_end)]
    verify_dataframe_schema(f_sol, CANONICAL_SCHEMA_BINDINGS["perp_funding_settlement"])
    verify_dataframe_schema(m_sol, CANONICAL_SCHEMA_BINDINGS["perp_mark_klines_5m"])
    led = build_funding_ledger_v2(
        f_sol,
        m_sol,
        symbol="SOLUSDT",
        coverage_spec=FundingCoverageSpec(
            symbol="SOLUSDT",
            coverage_start_ms=sol_start,
            coverage_end_ms=sol_end,
            coverage_status="EVIDENCED_COMPLETE",
        ),
    )
    assert set(led.audit.observed_cadence_hours) == {2, 4, 8}
    assert led.audit.cadence_gap_intervals == ()
    assert led.audit.stale_or_missing_mark_times == ()
    assert led.visible_funding_features(sol_end).empty
