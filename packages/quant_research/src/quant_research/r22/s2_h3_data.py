"""Offline ETH DATA-03 contract. Read only the named manifest and S1-B evidence."""

import json
import re
from hashlib import sha256
from pathlib import Path

from .._common import ResearchError, digest, jsonable
from .market import CANONICAL_COLUMNS, DEV_CUTOFF_MS, DEV_START_MS
from .replay_adapter import DEFAULT_R22_ORDER_FILTER_SCHEDULES

INVENTORY = "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe"
EVIDENCE = {
    "probe_pins_and_metadata.json": "e5e798635964608e5675a8d58fea4d982cf14324c7bca0f618f7e1255ae0c999",
    "probe_bars_and_alignment.json": "e618d6cb59da36f3f8868abfc105dee1bc44c449c0534bf590034b5bf01e1279",
    "probe_funding_and_clocks.json": "c7be7f8bb3eb0a5fd342b04904fbfb41c41ac3e068658404ec37bbfad87d5621",
    "probe_precision_filters.json": "dd153152884aba3a4257a7542d57ff1be540b5a170a5cf0742c3649ac46d2145",
    "DATA_QUALIFICATION_REPORT.md": "8652877024a5d8cebd2f2a3d64ac5fa93c67029bedaa2b47097d1f6f0c0566bc",
}
GAPS = {
    "perp/klines/5m": 0,
    "spot/klines/5m": 16,
    "perp/mark_klines/5m": 1,
    "perp/funding/settlement": 0,
}
MONTHS = [f"{i // 12}-{i % 12 + 1:02}" for i in range(2021 * 12 + 11, 2026 * 12 + 4)]


def _read(path, expected):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected:
        raise ResearchError(f"Pin mismatch for {path.name}")
    return json.loads(raw) if path.suffix == ".json" else raw.decode()


def _families(manifest):
    if (
        manifest["schema_version"] != "QUANT_ML_DATA_INVENTORY_V1"
        or manifest["holdout_cutoff_date"] != "2026-05-01"
    ):
        raise ResearchError("Invalid DATA-03 schema or boundary")
    families = {}
    for entry in manifest["entries"]:
        p = entry["partition"]
        key = "/".join(p[k] for k in ("market_type", "dataset", "frame"))
        if p["symbol"] != "ETHUSDT" or key not in GAPS:
            continue
        meta = entry["metadata"]
        funding = p["dataset"] == "funding"
        basis = "ARCHIVE_SETTLEMENT_EVENT" if funding else "ARCHIVE_FINAL_BAR"
        grid = 4836 if funding else 464256
        hashes = meta["locator_sha256s"]
        locators = entry["locator"]
        periods = [Path(x).parent.name for x in locators]
        if (
            key in families
            or p["venue"] != "binance"
            or entry["time_unit"] != "ms"
            or entry["backend"] != "parquet"
            or entry["availability_basis"] != basis
            or entry["conservative_lag_ms"] is not None
            or meta["holdout_cutoff_date"] != manifest["holdout_cutoff_date"]
            or meta["pit_certified_window"] != "2021-12..2026-04"
            or meta["partition_version"] != manifest["inventory_version"]
            or int(meta["partition_count"]) != len(MONTHS)
            or periods != ["period=" + m for m in MONTHS]
            or set(locators) != hashes.keys()
            or any(not re.fullmatch("[0-9a-f]{64}", h) for h in hashes.values())
            or int(meta["expected_grid_points"]) != grid
            or int(meta["missing_grid_points"]) != GAPS[key]
            or int(meta["total_rows"]) != grid - GAPS[key]
        ):
            raise ResearchError(f"Invalid DATA-03 family {key}")
        families[key] = {
            "columns": CANONICAL_COLUMNS[p["dataset"]],
            "availability_basis": basis,
            "event_ms": "funding_time_ms" if funding else "close_ms",
            "inventory_rows": int(meta["total_rows"]),
            "missing": GAPS[key],
            "repaired": int(meta["r2_repaired_partitions"]),
            "entry_digest": digest(entry),
            "declared_partition_sha256": {
                m: hashes[x] for m, x in zip(MONTHS, locators, strict=True)
            },
        }
    if families.keys() != GAPS.keys():
        raise ResearchError("Incomplete ETH inventory")
    return families


def verify_metadata(manifest_dir: Path, evidence_dir: Path):
    manifest = _read(manifest_dir / "inventory_v1.json", INVENTORY)
    files = {name: _read(evidence_dir / name, pin) for name, pin in EVIDENCE.items()}
    pins = files["probe_pins_and_metadata.json"]["pins"]
    inv = pins["data03_inventory_v1.json"]
    checks = files["probe_bars_and_alignment.json"]["checks"]
    end = checks["cutoff_boundary_2026_04_30"]["ETHUSDT/5m"]
    halt = checks["spot_halt_2023_03_24"]["ETHUSDT/5m"]
    gap = checks["intraday_gap_probes"]["ETHUSDT/mark_klines/5m/2022-07-12"]
    funding = files["probe_funding_and_clocks.json"]["funding_by_symbol"]["ETHUSDT"]
    precision = files["probe_precision_filters.json"]["precision_audits"]["ETHUSDT/5m"]
    schedule = DEFAULT_R22_ORDER_FILTER_SCHEDULES["ETHUSDT"]
    terms = schedule.resolve(DEV_START_MS)
    if not (
        inv["sha256"] == INVENTORY
        and inv["matches_expected"]
        and inv["matches_sealed"]
        and end["strictly_below_cutoff"]
        and end["max_close_ms"] == DEV_CUTOFF_MS - 300_000
        and end["rows"] == 11
        and halt["aligned_unmatched"] == halt["spot_missing"] == 16
        and gap["missing"] == 1
        and funding["settlement_count"] == 4836
        and funding["off_grid_count"] == funding["off_grid_late_ms_count"] == 2060
        and funding["mark_price_null_rate"] == 1
        and not funding["missing_settlements"]
        and precision["rows_checked"] == 464255
        and not precision["off_tick_rows"]
        and not precision["uncovered_rows"]
        and terms == schedule.resolve(DEV_CUTOFF_MS - 1)
        and terms.term_basis == "PROXY_ASSUMPTION"
    ):
        raise ResearchError("ETH S1-B contract mismatch")
    return {
        "status": "METADATA_PINS_VERIFIED_ONLY",
        "symbol": "ETHUSDT",
        "manifest_sha256": INVENTORY,
        "s1b_sha256": EVIDENCE,
        "inventory_version": manifest["inventory_version"],
        "lineage": manifest["r2_summary"],
        "families": _families(manifest),
        "utc_ms_half_open": [DEV_START_MS, DEV_CUTOFF_MS],
        "final_hour": end,
        "clocks": "UTC ms. Event <= available_ms <= decision_ms < cutoff. Archive bases do not establish receipt time.",
        "bar_span_ms": {
            "h12_accepts": [299999, 300000],
            "s1b_boundary_example": 300000,
            "projection_distribution": None,
        },
        "spot_halt_20230324_1240_1359_utc": halt,
        "mark_gap_20220712_1315_utc": gap,
        "alignment": "Exact close joins. Missing spot stays missing. Preserve mark gaps and censor exposure.",
        "settlements": funding,
        "funding_join": "Use actual settlement ms and latest closed mark <= event. Left edge unpriceable. No snapping. Run both priorities for unknown collisions.",
        "precision": precision,
        "order_filter": jsonable(terms),
        "projection_pin": None,
        "UNRESOLVED_FOR_STAGE_B": [
            "Verify partition bytes against declared hashes and pin the exact filtered projection before outcomes. No Parquet opened here.",
            "Check all three bar span distributions and availability lags. Confirm mark availability at use, actual settlement ordering and archived funding mark proxy.",
            "Verify full joins, source gaps, left-edge exclusion and terminal cutoff on the projection. Preserve unsupported labels.",
            "Historical effective tick, lot, minimums, fee and margin tiers and receipt clocks remain proxy assumptions.",
        ],
    }
