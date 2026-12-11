"""Tests for DATA04 R2 runtime controls, staging/resume, grid reconciliation, and DATA03 R2 smoke checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quant_research._common import DAY, HOUR, MINUTE, ResearchError
from quant_research.ml_data import (
    DataCatalog,
    InventoryEntry,
    PartitionKey,
    research_holdout_start_ms,
    to_utc_ms,
)
from quant_research.ml_data.feature_store import (
    FeatureStoreBuilder,
    FeatureStoreConfig,
    FeatureStoreReader,
    R5ResourcePolicy,
    ResourceAdmissionError,
    ResourceSnapshot,
    build_feature_panel,
    build_readiness_matrix,
    compute_time_grid_reconciliation,
    evaluate_r5_resource_admission,
    exclusive_heavy_lock,
    feature_store_registry,
    stream_file_sha256,
    verify_source_manifest_integrity,
)
from quant_research.ml_data.feature_store.cli import main as cli_main
from quant_research.ml_data.fixtures import (
    make_synthetic_funding_df,
    make_synthetic_klines_df,
    make_synthetic_oi_metrics_df,
)


def _write_synth_parquet(root: Path, part: PartitionKey, df: pd.DataFrame, period: str) -> InventoryEntry:
    out_dir = (
        root
        / f"venue={part.venue}"
        / f"market_type={part.market_type}"
        / f"symbol={part.symbol}"
        / f"dataset={part.dataset}"
        / f"frame={part.frame}"
        / f"period={period}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    fp = out_dir / "part-00000.parquet"
    df.to_parquet(fp, index=False)
    return InventoryEntry(partition=part, backend="parquet", locator=str(fp))


def _build_two_month_synthetic_catalog(
    root: Path,
    *,
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT"),
) -> DataCatalog:
    start_ms = to_utc_ms("2024-12-01T00:00:00Z")
    n_1h = 90 * 24
    base_prices = {"BTCUSDT": 60_000.0, "ETHUSDT": 3_200.0}
    entries: list[InventoryEntry] = []
    for idx, sym in enumerate(symbols):
        base_px = base_prices[sym]
        perp_1h = make_synthetic_klines_df(
            n_bars=n_1h, frame="1h", start_ms=start_ms, base_price=base_px, seed=100 + idx
        )
        entries.append(
            _write_synth_parquet(
                root, PartitionKey("binance", "perp", sym, "klines", "1h"), perp_1h, "2024-12..2025-02"
            )
        )
        fund = make_synthetic_funding_df(
            start_ms=start_ms, n_8h=90 * 3 + 2, n_4h=0, base_mark_price=base_px
        )
        entries.append(
            _write_synth_parquet(
                root, PartitionKey("binance", "perp", sym, "funding", "settlement"), fund, "2024-12..2025-02"
            )
        )
        oi = make_synthetic_oi_metrics_df(
            n_rows=n_1h, frame="1h", start_ms=start_ms, base_oi=100_000.0, base_price=base_px, seed=200 + idx
        )
        entries.append(
            _write_synth_parquet(
                root, PartitionKey("binance", "perp", sym, "oi_metrics", "1h"), oi, "2024-12..2025-02"
            )
        )
    return DataCatalog(entries, enforce_research_boundary=True)

DATA03_ACTIVE_MANIFEST = Path(
    "/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json"
)
DATA03_SEALED_MANIFEST = Path(
    "/root/workspace/quant/evidence/PKG-V15-ML-DATA03-BACKFILL-R2-20261208/inventory_v1.json"
)
DATA03_MANIFEST_SHA256 = "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe"
EXPECTED_REGISTRY_HASH = "645dca17ac1c1cd2618a1a4ab07770a1e92a6d225fec569fc061abeed1a0d80c"


# ---------------------------------------------------------------------------
# 1. Source Manifest & Streaming Locator SHA-256 Verification
# ---------------------------------------------------------------------------


def test_source_manifest_streaming_checksum_verification_and_fail_closed(tmp_path: Path) -> None:
    part_file = tmp_path / "normalized" / "period=2025-01" / "part-000.parquet"
    part_file.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"x": [1, 2, 3]}).to_parquet(part_file, index=False)
    part_sha, part_bytes = stream_file_sha256(part_file)

    manifest_payload: dict[str, Any] = {
        "schema_version": "QUANT_ML_DATA_INVENTORY_V1",
        "entries": [
            {
                "partition": {
                    "venue": "binance",
                    "market_type": "perp",
                    "symbol": "BTCUSDT",
                    "dataset": "klines",
                    "frame": "5m",
                },
                "backend": "parquet",
                "locator": [str(part_file)],
                "metadata": {"locator_sha256s": {str(part_file): part_sha}},
            }
        ],
    }
    active = tmp_path / "active_manifest.json"
    sealed = tmp_path / "sealed_manifest.json"
    text = json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n"
    active.write_text(text, encoding="utf-8")
    sealed.write_text(text, encoding="utf-8")
    man_sha, _ = stream_file_sha256(active)

    receipt = verify_source_manifest_integrity(
        active,
        expected_manifest_sha256=man_sha,
        sealed_manifest_path=sealed,
        verify_locator_checksums=True,
    )
    assert receipt.manifest_sha256 == man_sha
    assert receipt.sealed_manifest_sha256 == man_sha
    assert receipt.verified_file_count == 1
    assert receipt.verified_bytes == part_bytes
    assert receipt.checksum_mismatches == 0

    # CLI verify-source subcommand works end-to-end
    out_json = tmp_path / "verify_out.json"
    assert (
        cli_main(
            [
                "verify-source",
                "--manifest",
                str(active),
                "--sealed-manifest",
                str(sealed),
                "--expected-manifest-sha256",
                man_sha,
                "--output",
                str(out_json),
            ]
        )
        == 0
    )
    assert json.loads(out_json.read_text(encoding="utf-8"))["verified_file_count"] == 1

    # Divergent sealed manifest fails closed
    sealed.write_text(text + " ", encoding="utf-8")
    with pytest.raises(ResearchError, match="diverge"):
        verify_source_manifest_integrity(active, sealed_manifest_path=sealed)
    sealed.write_text(text, encoding="utf-8")

    # Wrong expected hash fails closed
    with pytest.raises(ResearchError, match="SHA-256 mismatch"):
        verify_source_manifest_integrity(active, expected_manifest_sha256="0" * 64)

    # Corrupted locator file fails closed
    part_file.write_bytes(part_file.read_bytes() + b"corrupt")
    with pytest.raises(ResearchError, match="Source file SHA-256 mismatch"):
        verify_source_manifest_integrity(active, verify_locator_checksums=True)

    # Raw or holdout locator paths fail closed
    bad_raw = tmp_path / "raw" / "period=2025-01" / "part.parquet"
    bad_raw.parent.mkdir(parents=True, exist_ok=True)
    bad_raw.write_bytes(b"abc")
    raw_sha, _ = stream_file_sha256(bad_raw)
    bad_manifest = tmp_path / "bad_raw.json"
    bad_manifest.write_text(
        json.dumps(
            {
                "schema_version": "QUANT_ML_DATA_INVENTORY_V1",
                "entries": [
                    {
                        "partition": {
                            "venue": "binance",
                            "market_type": "perp",
                            "symbol": "BTCUSDT",
                            "dataset": "klines",
                            "frame": "5m",
                        },
                        "backend": "parquet",
                        "locator": [str(bad_raw)],
                        "metadata": {"locator_sha256s": {str(bad_raw): raw_sha}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ResearchError, match="raw staging"):
        verify_source_manifest_integrity(bad_manifest, verify_locator_checksums=True)


# ---------------------------------------------------------------------------
# 2. R5 Resource Admission & Inode Exclusive Heavy Lock
# ---------------------------------------------------------------------------


def test_r5_resource_admission_and_inode_flock_lock(tmp_path: Path) -> None:
    policy = R5ResourcePolicy()

    # Healthy memory >= 1200 MiB passes even with low swap
    ok_high = ResourceSnapshot(
        mem_available_mib=2400.0,
        swap_free_mib=100.0,
        process_rss_mib=320.0,
        process_peak_rss_mib=350.0,
        psi_some_avg10=0.2,
        psi_full_avg10=0.0,
    )
    assert evaluate_r5_resource_admission(ok_high, policy) == ok_high

    # 640..1200 MiB with SwapFree >= 512 MiB and low PSI passes
    ok_mid = ResourceSnapshot(
        mem_available_mib=900.0,
        swap_free_mib=800.0,
        process_rss_mib=320.0,
        process_peak_rss_mib=350.0,
        psi_some_avg10=2.0,
        psi_full_avg10=0.5,
    )
    assert evaluate_r5_resource_admission(ok_mid, policy) == ok_mid

    # < 640 MiB blocks
    low_mem = ResourceSnapshot(
        mem_available_mib=600.0,
        swap_free_mib=2000.0,
        process_rss_mib=320.0,
        process_peak_rss_mib=350.0,
        psi_some_avg10=0.1,
        psi_full_avg10=0.0,
    )
    with pytest.raises(ResourceAdmissionError, match="MemAvailable"):
        evaluate_r5_resource_admission(low_mem, policy)

    # 640..1200 MiB with SwapFree < 512 MiB blocks
    low_swap = ResourceSnapshot(
        mem_available_mib=950.0,
        swap_free_mib=400.0,
        process_rss_mib=320.0,
        process_peak_rss_mib=350.0,
        psi_some_avg10=0.1,
        psi_full_avg10=0.0,
    )
    with pytest.raises(ResourceAdmissionError, match="SwapFree"):
        evaluate_r5_resource_admission(low_swap, policy)

    # 640..1200 MiB with sustained memory pressure blocks
    high_psi = ResourceSnapshot(
        mem_available_mib=950.0,
        swap_free_mib=1024.0,
        process_rss_mib=320.0,
        process_peak_rss_mib=350.0,
        psi_some_avg10=35.0,
        psi_full_avg10=0.5,
    )
    with pytest.raises(ResourceAdmissionError, match="memory pressure"):
        evaluate_r5_resource_admission(high_psi, policy)

    # Actual inode flock exclusion and safe release
    lock_file = tmp_path / "heavy.lock"
    with exclusive_heavy_lock(lock_file, blocking=False) as info1:
        assert info1.inode > 0
        assert info1.nlink == 1
        with (
            pytest.raises(ResearchError, match="currently held"),
            exclusive_heavy_lock(lock_file, blocking=False),
        ):
            pass
    # After release, lock file still exists with same inode and can be re-acquired immediately
    with exclusive_heavy_lock(lock_file, blocking=False) as info2:
        assert info2.inode == info1.inode


# ---------------------------------------------------------------------------
# 3. Resumable Staging, Interruption Safety & Time-Grid Reconciliation
# ---------------------------------------------------------------------------


def test_resumable_staging_and_atomic_publish(tmp_path: Path) -> None:
    cat = _build_two_month_synthetic_catalog(tmp_path / "cat", symbols=("BTCUSDT", "ETHUSDT"))
    store_root = tmp_path / "staged_store"
    lock_file = tmp_path / "test_heavy.lock"

    # Stage 2025-01 without publishing final manifest yet
    cfg_stage = FeatureStoreConfig(
        output_root=store_root,
        symbols=("ETHUSDT",),
        frames=("1h",),
        periods=("2025-01",),
        warmup_bars=120,
        use_staging=True,
        publish_manifest=False,
        heavy_lock_path=lock_file,
        enforce_r5_admission=True,
    )
    staged_res = FeatureStoreBuilder(cat, cfg_stage).build_all()
    assert staged_res["partition_count"] == 1
    assert not (store_root / "feature_store_manifest.json").exists()
    assert staged_res["resource_telemetry"]["heavy_lock"]["lock_path"] == str(lock_file)
    assert staged_res["resource_telemetry"]["partitions_computed"] == 1
    assert staged_res["resource_telemetry"]["partitions_resumed"] == 0

    # Resume with both months and publish final manifest atomically
    cfg_resume = FeatureStoreConfig(
        output_root=store_root,
        symbols=("ETHUSDT",),
        frames=("1h",),
        periods=("2025-01", "2025-02"),
        warmup_bars=120,
        use_staging=True,
        resume=True,
        publish_manifest=True,
        heavy_lock_path=lock_file,
        enforce_r5_admission=True,
    )
    final_res = FeatureStoreBuilder(cat, cfg_resume).build_all()
    assert (store_root / "feature_store_manifest.json").is_file()
    assert final_res["partition_count"] == 2
    assert final_res["resource_telemetry"]["partitions_resumed"] == 1
    assert final_res["resource_telemetry"]["partitions_computed"] == 1
    assert final_res["coverage_summary"]["time_grid_global"]["missing_listed_grid_rows"] == 0
    assert final_res["coverage_summary"]["time_grid_global"]["time_grid_coverage_rate"] == 1.0

    # Tamper a staged Parquet file and verify resume detects mismatch and recomputes
    p_jan = store_root / final_res["partitions"][0]["relative_path"]
    orig_sha = final_res["partitions"][0]["sha256"]
    p_jan.write_bytes(b"corrupted")
    repaired = FeatureStoreBuilder(cat, cfg_resume).build_all()
    assert repaired["resource_telemetry"]["partitions_resumed"] == 1
    assert repaired["resource_telemetry"]["partitions_computed"] == 1
    assert repaired["partitions"][0]["sha256"] == orig_sha

    # ResourceAdmissionError blocks before publishing final manifest and writes interrupted checkpoint
    blocked_root = tmp_path / "blocked_store"
    impossible_policy = R5ResourcePolicy(min_mem_available_mib=10_000_000.0)
    cfg_blocked = FeatureStoreConfig(
        output_root=blocked_root,
        symbols=("ETHUSDT",),
        frames=("1h",),
        periods=("2025-01",),
        warmup_bars=120,
        use_staging=True,
        publish_manifest=True,
        enforce_r5_admission=True,
        r5_policy=impossible_policy,
    )
    with pytest.raises(ResourceAdmissionError, match="MemAvailable"):
        FeatureStoreBuilder(cat, cfg_blocked).build_all()
    assert not (blocked_root / "feature_store_manifest.json").exists()
    ckpt = json.loads(
        (blocked_root / "_staging" / "interrupted_checkpoint.json").read_text(encoding="utf-8")
    )
    assert ckpt["status"] == "interrupted_r5_admission"
    assert ckpt["blocked_at"] == {"symbol": "ETHUSDT", "frame": "1h", "period": "2025-01"}


def test_time_grid_reconciliation_prelisting_and_gaps() -> None:
    # HYPE-like launch at 2025-05-30 10:30:00Z
    p_start = to_utc_ms("2025-05-01T00:00:00Z")
    p_end = to_utc_ms("2025-06-01T00:00:00Z")
    launch_ms = to_utc_ms("2025-05-30T10:30:00Z")

    # 1h: first complete bucket is 11:00..12:00 -> closes at 12:00 -> 36 bars in May
    expected_1h = np.arange(to_utc_ms("2025-05-30T12:00:00Z"), p_end, HOUR, dtype="int64")
    rec_1h = compute_time_grid_reconciliation(
        available_ms=expected_1h,
        period_start_ms=p_start,
        period_end_ms=p_end,
        bar_width_ms=HOUR,
        first_open_ms=launch_ms,
    )
    assert rec_1h["expected_listed_grid_rows"] == 36
    assert rec_1h["observed_on_grid_rows"] == 36
    assert rec_1h["missing_listed_grid_rows"] == 0
    assert rec_1h["prelisting_grid_rows"] == (31 * 24) - 36
    assert rec_1h["time_grid_coverage_rate"] == 1.0

    # Drop 2 bars -> missing_listed_grid_rows == 2 (never inferred complete from file presence!)
    rec_gap = compute_time_grid_reconciliation(
        available_ms=np.delete(expected_1h, [5, 10]),
        period_start_ms=p_start,
        period_end_ms=p_end,
        bar_width_ms=HOUR,
        first_open_ms=launch_ms,
    )
    assert rec_gap["missing_listed_grid_rows"] == 2
    assert rec_gap["time_grid_coverage_rate"] == pytest.approx(34 / 36, abs=1e-6)

    # 1d: 2025-05-30 is incomplete, 2025-05-31 closes at 2025-06-01 -> 0 expected closed bars in May
    rec_1d = compute_time_grid_reconciliation(
        available_ms=np.array([], dtype="int64"),
        period_start_ms=p_start,
        period_end_ms=p_end,
        bar_width_ms=DAY,
        first_open_ms=launch_ms,
    )
    assert rec_1d["expected_listed_grid_rows"] == 0
    assert rec_1d["prelisting_grid_rows"] == 31


# ---------------------------------------------------------------------------
# 4. Actual DATA03 R2 Bounded Smoke Checks (Repaired SOL/BTC/ETH, SOL Index Gap, HYPE, Boundary)
# ---------------------------------------------------------------------------


def test_actual_data03_r2_repaired_sol_index_gap_hype_and_boundary_determinism(
    tmp_path: Path,
) -> None:
    if not DATA03_ACTIVE_MANIFEST.is_file() or not DATA03_SEALED_MANIFEST.is_file():
        pytest.skip("DATA03 R2 immutable manifest not present on host")

    # 1. Registry hash pin unchanged
    reg = feature_store_registry()
    assert reg.registry_hash == EXPECTED_REGISTRY_HASH
    assert len(reg.names()) == 65

    # 2. Active & sealed manifest SHA-256 exact match
    receipt = verify_source_manifest_integrity(
        DATA03_ACTIVE_MANIFEST,
        expected_manifest_sha256=DATA03_MANIFEST_SHA256,
        sealed_manifest_path=DATA03_SEALED_MANIFEST,
        verify_locator_checksums=False,
    )
    assert receipt.manifest_sha256 == DATA03_MANIFEST_SHA256
    assert receipt.sealed_manifest_sha256 == DATA03_MANIFEST_SHA256

    catalog = DataCatalog.from_manifest(DATA03_ACTIVE_MANIFEST, enforce_research_boundary=True)

    # 3. Readiness matrix accurately reflects OI ratios ready on BTC/ETH/SOL/LINK and missing spot on HYPE
    readiness = build_readiness_matrix(catalog, reg)
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT"):
        assert readiness["readiness_by_symbol_frame"][sym]["5m"]["sources_cataloged"]["oi_ratios"] is True
        assert readiness["readiness_by_symbol_frame"][sym]["5m"]["category_status"]["derivatives"] == "READY"
    assert readiness["readiness_by_symbol_frame"]["HYPEUSDT"]["5m"]["sources_cataloged"]["spot"] is False
    assert (
        readiness["readiness_by_symbol_frame"]["HYPEUSDT"]["5m"]["category_status"]["derivatives"]
        == "PARTIAL_MISSING_AUX"
    )

    # 4. Repaired BTC/ETH index completeness vs remaining SOL index 4-row gap (2023-11-10)
    store_root = tmp_path / "data03_smoke"
    cfg = FeatureStoreConfig(
        output_root=store_root,
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        frames=("1h", "4h"),
        periods=("2023-11",),
        warmup_bars=300,
        source_manifest_path=DATA03_ACTIVE_MANIFEST,
        source_manifest_sha256=DATA03_MANIFEST_SHA256,
        sealed_manifest_path=DATA03_SEALED_MANIFEST,
        data03_materialization_status="completed_pre_holdout_materialization",
    )
    manifest = FeatureStoreBuilder(catalog, cfg).build_all()
    assert manifest["partition_count"] == 6
    reader = FeatureStoreReader(store_root)

    # BTC & ETH index complete in 2023-11; SOL has honest null on incomplete 1h/4h buckets around 2023-11-10 03:45..04:00
    btc_1h = reader.read(symbol="BTCUSDT", frame="1h")
    eth_1h = reader.read(symbol="ETHUSDT", frame="1h")
    sol_1h = reader.read(symbol="SOLUSDT", frame="1h")
    sol_4h = reader.read(symbol="SOLUSDT", frame="4h")
    assert btc_1h["mark_index_basis_bps"].notna().all()
    assert eth_1h["mark_index_basis_bps"].notna().all()
    assert int(sol_1h["mark_index_basis_bps"].isna().sum()) == 1
    assert int(sol_4h["mark_index_basis_bps"].isna().sum()) == 2
    # Stale joins must never exceed policy (1h for index)
    assert int(sol_1h["index_age_ms"].dropna().max()) <= HOUR
    assert int(sol_4h["index_age_ms"].dropna().max()) <= HOUR
    # OI ratio fields populated on actual DATA03 data
    assert sol_1h["top_trader_ls_log_ratio"].notna().mean() > 0.99

    # 5. Partition-boundary determinism vs bounded continuous calculation on actual DATA03 SOLUSDT/1h
    cont_bundle = build_feature_panel(
        catalog,
        venue="binance",
        market_type="perp",
        symbol="SOLUSDT",
        frame="1h",
        start_ms=to_utc_ms("2023-10-01T00:00:00Z"),
        end_ms=to_utc_ms("2023-12-01T00:00:00Z"),
        warmup_bars=0,
    )
    cont_feats = reg.compute(cont_bundle.panel.data, on_missing="nan").data
    cont_nov = cont_feats.loc[
        (cont_feats["available_ms"] >= to_utc_ms("2023-11-01T00:00:00Z"))
        & (cont_feats["available_ms"] < to_utc_ms("2023-12-01T00:00:00Z"))
    ].reset_index(drop=True)
    assert len(cont_nov) == len(sol_1h)
    for fname in reg.names():
        a = sol_1h[fname].to_numpy(dtype="float64")
        b = cont_nov[fname].to_numpy(dtype="float64")
        assert np.array_equal(np.isnan(a), np.isnan(b)), f"NaN mask mismatch for {fname}"
        valid = ~np.isnan(a)
        if valid.any():
            max_diff = float(np.max(np.abs(a[valid] - b[valid])))
            assert max_diff < 1e-7, f"Boundary mismatch for {fname}: max_diff={max_diff}"

    # 6. HYPEUSDT prelisting span + no fake rows + missing spot stays strictly null + pre-holdout cutoff
    hype_root = tmp_path / "hype_smoke"
    cfg_hype = FeatureStoreConfig(
        output_root=hype_root,
        symbols=("HYPEUSDT",),
        frames=("1h", "1d"),
        periods=("2025-04", "2025-05", "2025-06", "2026-04"),
        symbol_periods={"HYPEUSDT": ("2025-05", "2025-06", "2026-04")},
        warmup_bars=120,
    )
    hype_man = FeatureStoreBuilder(catalog, cfg_hype).build_all()
    skip_map = {(s["frame"], s["period"]): s["reason"] for s in hype_man["skipped_partitions"]}
    assert skip_map[("1h", "2025-04")] == "prelisting_outside_manifest_span"
    assert skip_map[("1d", "2025-04")] == "prelisting_outside_manifest_span"
    assert skip_map[("1d", "2025-05")] == "prelisting_or_incomplete_launch_bucket_in_period"

    hype_reader = FeatureStoreReader(hype_root)
    hype_1h = hype_reader.read(symbol="HYPEUSDT", frame="1h")
    assert hype_1h["perp_spot_basis_bps"].isna().all()
    assert hype_1h["perp_spot_basis_change_6_bps"].isna().all()
    assert hype_1h["funding_event_interval_hours"].dropna().eq(4.0).all()
    assert int(hype_1h["available_ms"].max()) < research_holdout_start_ms()
    assert (hype_1h["available_ms"] >= hype_1h["close_ms"]).all()
    # Confirm 5m 2026-04 boundary never emits >= 1777593600000
    assert research_holdout_start_ms() == 1777593600000
    assert int(hype_1h["available_ms"].max()) <= 1777593600000 - MINUTE
