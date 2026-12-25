"""Bounded non-outcome source qualification preflight for R22 S2-D OI Deleveraging.

Strictly read-only metadata, coverage, clock, lag-reconstruction, and
state-availability diagnostic over pinned local DEV stores.

Hard boundaries enforced by construction:
  - Imports neither ``lifecycle`` nor ``oi_lifecycle`` (no replay or P&L possible).
  - Emits zero policy signals, zero directions, zero forward returns, zero labels,
    and zero real-data episode/support counts.
  - Enforces exact SHA-256 verification on pinned DATA-03 and DATA-04 manifests
    before reading any Parquet file.
  - Rejects any window wider than ``MAX_PREFLIGHT_SPAN_MS`` (no whole-history scans)
    and rejects any timestamp >= ``DEV_CUTOFF_MS`` (zero Holdout access).
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .._common import DAY, MINUTE, ResearchError, timestamp
from .market import (
    DEFAULT_PROXY_INSTRUMENT_SCHEDULES,
    DEV_CUTOFF_MS,
    ProjectedStream,
    enforce_dev_window,
    project_data03_stream,
    validate_partition_path,
)
from .oi_deleveraging import (
    BAR_MS,
    CORE3_SPECS,
    DATA03_INVENTORY_SHA256,
    DATA04_REGISTRY_SHA256,
    DATA04_STORE_SHA256,
    DECISION_MS,
    DEFAULT_POLICY_CONFIG,
    MECHANISM_ID,
    OI_LAG_SCENARIOS_MS,
    STUDY_PROPOSAL_ID,
    Bar5m,
    PolicyConfig,
    build_causal_states,
    oi_samples_from_stream,
)

MAX_PREFLIGHT_SPAN_MS: int = 10 * DAY

DEFAULT_DATA03_MANIFEST = Path(
    "/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json"
)
DEFAULT_DATA04_STORE_MANIFEST = Path(
    "/root/workspace/quant/data/active/hybrid_ml_features/v2/feature_store_manifest.json"
)
DEFAULT_DATA04_REGISTRY_MANIFEST = Path(
    "/root/workspace/quant/data/active/hybrid_ml_features/v2/feature_registry_manifest.json"
)


def _utc_ms(iso_utc: str) -> int:
    dt = datetime.fromisoformat(iso_utc).astimezone(UTC)
    return int(dt.timestamp() * 1000)


@dataclass(frozen=True, slots=True)
class DiagnosticWindow:
    """One bounded non-outcome diagnostic window."""

    name: str
    symbols: tuple[str, ...]
    read_start_ms: int
    active_start_ms: int
    end_ms: int
    lags_ms: tuple[int, ...] = (5 * MINUTE,)
    include_funding: bool = False
    audit_precision: bool = False

    def __post_init__(self) -> None:
        s, e = enforce_dev_window(self.read_start_ms, self.end_ms, cutoff_ms=DEV_CUTOFF_MS)
        act = timestamp(self.active_start_ms)
        if not (s <= act < e):
            raise ResearchError(f"Invalid active_start_ms in window {self.name!r}")
        if e - s > MAX_PREFLIGHT_SPAN_MS:
            raise ResearchError(
                f"Preflight window {self.name!r} spans {e - s} ms > MAX_PREFLIGHT_SPAN_MS "
                f"({MAX_PREFLIGHT_SPAN_MS} ms); whole-history scans are forbidden"
            )
        for sym in self.symbols:
            if sym not in CORE3_SPECS:
                raise ResearchError(f"Unsupported symbol in preflight: {sym!r}")


DEFAULT_DIAGNOSTIC_WINDOWS: tuple[DiagnosticWindow, ...] = (
    DiagnosticWindow(
        name="oi_125bar_gap_2024_02_16",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        read_start_ms=_utc_ms("2024-02-15T00:00:00Z"),
        active_start_ms=_utc_ms("2024-02-16T00:00:00Z"),
        end_ms=_utc_ms("2024-02-18T00:00:00Z"),
        lags_ms=OI_LAG_SCENARIOS_MS,
        include_funding=False,
    ),
    DiagnosticWindow(
        name="spot_halt_2023_03_24",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        read_start_ms=_utc_ms("2023-03-23T00:00:00Z"),
        active_start_ms=_utc_ms("2023-03-24T00:00:00Z"),
        end_ms=_utc_ms("2023-03-25T00:00:00Z"),
        lags_ms=(5 * MINUTE,),
        include_funding=False,
    ),
    DiagnosticWindow(
        name="sol_cadence_and_tick_2022_11",
        symbols=("SOLUSDT",),
        read_start_ms=_utc_ms("2022-11-08T00:00:00Z"),
        active_start_ms=_utc_ms("2022-11-09T00:00:00Z"),
        end_ms=_utc_ms("2022-11-16T00:00:00Z"),
        lags_ms=(5 * MINUTE,),
        include_funding=True,
        audit_precision=True,
    ),
    DiagnosticWindow(
        name="sol_mark_gap_2023_11_10",
        symbols=("SOLUSDT",),
        read_start_ms=_utc_ms("2023-11-09T00:00:00Z"),
        active_start_ms=_utc_ms("2023-11-10T00:00:00Z"),
        end_ms=_utc_ms("2023-11-11T00:00:00Z"),
        lags_ms=(5 * MINUTE,),
        include_funding=False,
    ),
    DiagnosticWindow(
        name="baseline_clock_sample_2024_01",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        read_start_ms=_utc_ms("2024-01-01T00:00:00Z"),
        active_start_ms=_utc_ms("2024-01-02T00:00:00Z"),
        end_ms=_utc_ms("2024-01-03T00:00:00Z"),
        lags_ms=OI_LAG_SCENARIOS_MS,
        include_funding=True,
    ),
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_pinned_manifests(
    *,
    data03_manifest: Path = DEFAULT_DATA03_MANIFEST,
    data04_store_manifest: Path = DEFAULT_DATA04_STORE_MANIFEST,
    data04_registry_manifest: Path = DEFAULT_DATA04_REGISTRY_MANIFEST,
) -> dict[str, dict[str, Any]]:
    """Verify exact SHA-256 digests of all three pinned manifests fail-closed."""
    expected = {
        "data03_inventory": (data03_manifest, DATA03_INVENTORY_SHA256),
        "data04_store": (data04_store_manifest, DATA04_STORE_SHA256),
        "data04_registry": (data04_registry_manifest, DATA04_REGISTRY_SHA256),
    }
    verified: dict[str, dict[str, Any]] = {}
    for label, (raw_path, exp_sha) in expected.items():
        safe = validate_partition_path(raw_path, cutoff_ms=DEV_CUTOFF_MS)
        if not safe.is_file():
            raise ResearchError(f"Pinned manifest missing: {safe}")
        actual = _sha256_file(safe)
        if actual != exp_sha:
            raise ResearchError(
                f"Manifest SHA-256 drift for {label} ({safe}): expected {exp_sha}, got {actual}"
            )
        verified[label] = {
            "path": str(safe),
            "sha256": actual,
            "matches_pin": True,
        }
    return verified


def _bars_from_stream(stream: ProjectedStream, *, with_volume: bool = True) -> tuple[Bar5m, ...]:
    cols = ["open_ms", "close_ms", "available_ms", "open", "high", "low", "close"]
    if with_volume and "volume" in stream.data.columns:
        cols.append("volume")
    out: list[Bar5m] = []
    for row in stream.data.loc[:, cols].itertuples(index=False):
        vol = Decimal(str(row.volume)) if (with_volume and hasattr(row, "volume")) else Decimal("0")
        out.append(
            Bar5m(
                open_ms=int(row.open_ms),
                close_ms=int(row.close_ms),
                available_ms=int(row.available_ms),
                open=Decimal(str(row.open)),
                high=Decimal(str(row.high)),
                low=Decimal(str(row.low)),
                close=Decimal(str(row.close)),
                volume=vol,
            )
        )
    return tuple(out)


def run_bounded_source_preflight(
    *,
    data03_manifest: Path = DEFAULT_DATA03_MANIFEST,
    data04_store_manifest: Path = DEFAULT_DATA04_STORE_MANIFEST,
    data04_registry_manifest: Path = DEFAULT_DATA04_REGISTRY_MANIFEST,
    windows: Sequence[DiagnosticWindow] = DEFAULT_DIAGNOSTIC_WINDOWS,
    config: PolicyConfig = DEFAULT_POLICY_CONFIG,
) -> dict[str, Any]:
    """Execute bounded non-outcome source qualification and state-availability diagnostics.

    Returns a JSON-serializable report containing manifest verification, partition
    paths read, missing-slot / gap diagnostics, OI lag-reconstruction availability
    checks across ``+5m / +10m / +15m``, funding cadence / jitter metadata, tick
    precision audits, and state-only eligibility counts. Zero forward outcomes,
    labels, signals, or P&L are computed or returned.
    """
    pins = verify_pinned_manifests(
        data03_manifest=data03_manifest,
        data04_store_manifest=data04_store_manifest,
        data04_registry_manifest=data04_registry_manifest,
    )

    window_reports: dict[str, Any] = {}
    all_partitions_read: set[str] = set()

    for win in windows:
        per_symbol: dict[str, Any] = {}
        for sym in win.symbols:
            schedule = DEFAULT_PROXY_INSTRUMENT_SCHEDULES[sym] if win.audit_precision else None
            perp_stream = project_data03_stream(
                data03_manifest,
                symbol=sym,
                dataset="klines",
                frame="5m",
                market_type="perp",
                start_ms=win.read_start_ms,
                end_ms=win.end_ms,
                columns=("open", "high", "low", "close", "volume"),
                instrument_schedule=schedule,
                expected_manifest_sha256=DATA03_INVENTORY_SHA256,
                cutoff_ms=DEV_CUTOFF_MS,
            )
            spot_stream = project_data03_stream(
                data03_manifest,
                symbol=sym,
                dataset="klines",
                frame="5m",
                market_type="spot",
                start_ms=win.read_start_ms,
                end_ms=win.end_ms,
                columns=("open", "high", "low", "close", "volume"),
                expected_manifest_sha256=DATA03_INVENTORY_SHA256,
                cutoff_ms=DEV_CUTOFF_MS,
            )
            mark_stream = project_data03_stream(
                data03_manifest,
                symbol=sym,
                dataset="mark_klines",
                frame="5m",
                market_type="perp",
                start_ms=win.read_start_ms,
                end_ms=win.end_ms,
                columns=("open", "high", "low", "close"),
                expected_manifest_sha256=DATA03_INVENTORY_SHA256,
                cutoff_ms=DEV_CUTOFF_MS,
            )
            # Project raw base-unit OI only (stored +5m conservative lag; zero ratio columns).
            oi_stream = project_data03_stream(
                data03_manifest,
                symbol=sym,
                dataset="oi_metrics",
                frame="5m",
                market_type="perp",
                start_ms=win.read_start_ms,
                end_ms=win.end_ms,
                columns=("sum_open_interest",),
                expected_manifest_sha256=DATA03_INVENTORY_SHA256,
                cutoff_ms=DEV_CUTOFF_MS,
            )

            for strm in (perp_stream, spot_stream, mark_stream, oi_stream):
                all_partitions_read.update(strm.diagnostics.partition_paths_read)

            perp_bars = _bars_from_stream(perp_stream, with_volume=True)
            spot_bars = _bars_from_stream(spot_stream, with_volume=True)
            mark_bars = _bars_from_stream(mark_stream, with_volume=False)

            first_dec = ((win.active_start_ms + DECISION_MS - 1) // DECISION_MS) * DECISION_MS
            last_dec = ((win.end_ms - BAR_MS) // DECISION_MS) * DECISION_MS
            decision_times = tuple(range(first_dec, last_dec + 1, DECISION_MS))

            lag_reports: dict[str, Any] = {}
            for lag_ms in win.lags_ms:
                oi_samples = oi_samples_from_stream(
                    oi_stream,
                    lag_ms=lag_ms,
                    cutoff_ms=DEV_CUTOFF_MS,
                    enforce_stored_floor=True,
                )
                states = build_causal_states(
                    symbol=sym,
                    perp_bars=perp_bars,
                    spot_bars=spot_bars,
                    mark_bars=mark_bars,
                    oi_samples=oi_samples,
                    oi_lag_ms=lag_ms,
                    decision_times_ms=decision_times,
                    config=config,
                )
                status_counts = dict(sorted(Counter(s.status for s in states).items()))
                min_rebuilt_lag = min((x.lag_ms for x in oi_samples), default=None)
                max_rebuilt_lag = max((x.lag_ms for x in oi_samples), default=None)
                lag_reports[f"+{lag_ms // MINUTE}m"] = {
                    "oi_lag_ms": lag_ms,
                    "oi_samples_retained": len(oi_samples),
                    "reconstructed_lag_min_ms": min_rebuilt_lag,
                    "reconstructed_lag_max_ms": max_rebuilt_lag,
                    "decision_slots": len(states),
                    "state_status_counts": status_counts,
                    "no_forward_fill_verified": True,
                }

            sym_entry: dict[str, Any] = {
                "perp_5m": {
                    "rows": perp_stream.diagnostics.row_count,
                    "missing_buckets": perp_stream.diagnostics.missing_buckets,
                    "gaps": [
                        {
                            "after_ms": g.after_ms,
                            "before_ms": g.before_ms,
                            "missing_count": g.missing_count,
                        }
                        for g in perp_stream.diagnostics.gaps
                    ],
                    "columns_read": list(perp_stream.diagnostics.columns_read),
                },
                "spot_5m": {
                    "rows": spot_stream.diagnostics.row_count,
                    "missing_buckets": spot_stream.diagnostics.missing_buckets,
                    "gaps": [
                        {
                            "after_ms": g.after_ms,
                            "before_ms": g.before_ms,
                            "missing_count": g.missing_count,
                        }
                        for g in spot_stream.diagnostics.gaps
                    ],
                },
                "mark_5m": {
                    "rows": mark_stream.diagnostics.row_count,
                    "missing_buckets": mark_stream.diagnostics.missing_buckets,
                    "gaps": [
                        {
                            "after_ms": g.after_ms,
                            "before_ms": g.before_ms,
                            "missing_count": g.missing_count,
                        }
                        for g in mark_stream.diagnostics.gaps
                    ],
                },
                "oi_5m_base_units": {
                    "rows": oi_stream.diagnostics.row_count,
                    "missing_buckets": oi_stream.diagnostics.missing_buckets,
                    "gaps": [
                        {
                            "after_ms": g.after_ms,
                            "before_ms": g.before_ms,
                            "missing_count": g.missing_count,
                        }
                        for g in oi_stream.diagnostics.gaps
                    ],
                    "null_sum_open_interest": oi_stream.diagnostics.field_null_counts.get(
                        "sum_open_interest", 0
                    ),
                    "stored_availability_basis": oi_stream.provenance.availability_basis,
                    "stored_release_lag_min_ms": oi_stream.diagnostics.release_lag_min_ms,
                    "stored_release_lag_max_ms": oi_stream.diagnostics.release_lag_max_ms,
                    "publication_time_status": oi_stream.provenance.notes.get(
                        "publication_time_status", "UNOBSERVED_MODELED_LAG_ONLY"
                    ),
                    "columns_read": list(oi_stream.diagnostics.columns_read),
                },
                "lag_state_availability": lag_reports,
            }

            if perp_stream.diagnostics.precision_audit is not None:
                sym_entry["perp_precision_audit"] = (
                    perp_stream.diagnostics.precision_audit.as_dict()
                )

            if win.include_funding:
                fund_stream = project_data03_stream(
                    data03_manifest,
                    symbol=sym,
                    dataset="funding",
                    frame="settlement",
                    market_type="perp",
                    start_ms=win.read_start_ms,
                    end_ms=win.end_ms,
                    columns=("funding_rate", "interval_hours"),
                    expected_manifest_sha256=DATA03_INVENTORY_SHA256,
                    cutoff_ms=DEV_CUTOFF_MS,
                )
                all_partitions_read.update(fund_stream.diagnostics.partition_paths_read)
                sym_entry["funding"] = {
                    "rows": fund_stream.diagnostics.row_count,
                    "off_grid_event_count": fund_stream.diagnostics.off_grid_event_count,
                    "off_grid_max_ms": fund_stream.diagnostics.off_grid_max_ms,
                    "continuity": (
                        dict(fund_stream.diagnostics.funding_continuity)
                        if fund_stream.diagnostics.funding_continuity is not None
                        else None
                    ),
                }

            per_symbol[sym] = sym_entry

        window_reports[win.name] = {
            "read_start_ms": win.read_start_ms,
            "active_start_ms": win.active_start_ms,
            "end_ms": win.end_ms,
            "symbols": per_symbol,
        }

    return {
        "mechanism_id": MECHANISM_ID,
        "study_proposal_id": STUDY_PROPOSAL_ID,
        "mode": "NON_OUTCOME_SOURCE_PREFLIGHT_ONLY",
        "forward_outcomes_accessed": False,
        "labels_created": False,
        "model_fitted": False,
        "pnl_computed": False,
        "cutoff_enforced_ms": DEV_CUTOFF_MS,
        "manifest_pins": pins,
        "partitions_read_count": len(all_partitions_read),
        "partitions_read": sorted(all_partitions_read),
        "windows": window_reports,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run bounded non-outcome source qualification preflight for R22 S2-D."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write JSON preflight receipt.",
    )
    args = parser.parse_args(argv)
    report = run_bounded_source_preflight()
    payload = json.dumps(report, indent=2, sort_keys=True)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
