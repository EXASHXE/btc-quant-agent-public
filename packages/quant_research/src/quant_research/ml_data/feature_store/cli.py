"""CLI entry point for building and inspecting the QUANT Hybrid ML causal feature store."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..features import feature_store_registry
from ..readers import DataCatalog
from .derivation import SUPPORTED_STORE_FRAMES
from .reader import run_duckdb_f05_smoke
from .runtime import verify_source_manifest_integrity
from .writer import (
    FeatureStoreBuilder,
    FeatureStoreConfig,
    _json_safe,
    build_readiness_matrix,
    enumerate_month_periods,
    export_feature_registry_manifest,
)


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(tok.strip() for tok in raw.split(",") if tok.strip())


def _parse_symbol_period_spans(raw_spans: Sequence[str]) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    for item in raw_spans:
        if "=" not in item:
            raise ValueError(f"--symbol-period-span must use SYMBOL=YYYY-MM..YYYY-MM, got {item!r}")
        sym, spec = item.split("=", 1)
        sym = sym.strip().upper()
        spec = spec.strip()
        if ".." in spec:
            start_p, end_p = spec.split("..", 1)
            out[sym] = enumerate_month_periods(start_p.strip(), end_p.strip())
        else:
            out[sym] = _split_csv(spec)
    return out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quant_research.ml_data.feature_store.cli",
        description="Build and inspect offline causal Hybrid ML feature-store partitions.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. build
    p_build = sub.add_parser("build", help="Materialize monthly Parquet feature partitions.")
    p_build.add_argument("--manifest", required=True, help="Path to DATA01 or DATA03 inventory manifest JSON.")
    p_build.add_argument("--output-root", required=True, help="Output directory for feature store partitions and manifests.")
    p_build.add_argument("--venue", default="binance", help="Venue identifier (default: binance).")
    p_build.add_argument("--market-type", default="perp", help="Market type: perp or spot (default: perp).")
    p_build.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT", help="Comma-separated symbol list.")
    p_build.add_argument(
        "--frames",
        default=",".join(SUPPORTED_STORE_FRAMES),
        help="Comma-separated frame list (default: 5m,15m,1h,4h,1d).",
    )
    p_build.add_argument("--periods", default="", help="Comma-separated YYYY-MM periods.")
    p_build.add_argument("--start-period", default="", help="Inclusive start YYYY-MM (paired with --end-period).")
    p_build.add_argument("--end-period", default="", help="Inclusive end YYYY-MM (paired with --start-period).")
    p_build.add_argument("--warmup-bars", type=int, default=300, help="Pre-boundary warm-up bars per partition (default: 300).")
    p_build.add_argument(
        "--funding-warmup-events",
        type=int,
        default=45,
        help="Pre-boundary funding event lookback count (default: 45).",
    )
    p_build.add_argument("--derive-only", action="store_true", help="Force causal derivation instead of native higher frames.")
    p_build.add_argument("--no-derived", action="store_true", help="Disable causal derivation when native frame is missing.")
    p_build.add_argument("--source-frame", default=None, help="Optional explicit finer source frame for derivation (e.g. 1m or 5m).")
    p_build.add_argument("--benchmark-symbol", default="BTCUSDT", help="Cross-asset benchmark symbol (default: BTCUSDT).")
    p_build.add_argument(
        "--delayed-policy",
        default="latest_event",
        choices=("latest_event", "arrival_order", "reject"),
        help="R2 delayed availability join policy (default: latest_event).",
    )
    p_build.add_argument(
        "--on-conflict",
        default="raise",
        choices=("raise", "quarantine", "keep_last"),
        help="R2 duplicate conflict policy (default: raise).",
    )
    p_build.add_argument(
        "--data03-status",
        default="pending_data03_full_materialization",
        help="Explicit DATA03 materialization status tag recorded in manifest.",
    )
    p_build.add_argument(
        "--sealed-manifest",
        default="",
        help="Optional sealed copy of source manifest to verify SHA-256 parity before consumption.",
    )
    p_build.add_argument(
        "--expected-manifest-sha256",
        default="",
        help="Optional pinned SHA-256 hex digest required for the source manifest.",
    )
    p_build.add_argument(
        "--verify-source-checksums",
        action="store_true",
        help="Stream-verify all locator_sha256s source file checksums before consuming data.",
    )
    p_build.add_argument(
        "--use-staging",
        action="store_true",
        help="Persist per-partition staging sidecars for idempotent resume.",
    )
    p_build.add_argument(
        "--resume",
        action="store_true",
        help="Reuse already verified staged partitions matching registry/source/config fingerprints.",
    )
    p_build.add_argument(
        "--no-publish-manifest",
        action="store_true",
        help="Stage partitions without publishing final feature_store_manifest.json yet.",
    )
    p_build.add_argument(
        "--heavy-lock",
        default="",
        help="Optional path to shared R5 flock lockfile (e.g. /tmp/quant-wave-d-heavy.lock).",
    )
    p_build.add_argument(
        "--r5-admission",
        action="store_true",
        help="Enforce R5 Ordinary live memory/swap/pressure admission before each partition batch.",
    )
    p_build.add_argument(
        "--symbol-period-span",
        action="append",
        default=[],
        help="Optional per-symbol period span override (repeatable), e.g. HYPEUSDT=2025-05..2026-04.",
    )

    # 2. readiness
    p_ready = sub.add_parser("readiness", help="Emit symbol/frame/category readiness matrix for a catalog.")
    p_ready.add_argument("--manifest", required=True, help="Path to DATA01 or DATA03 inventory manifest JSON.")
    p_ready.add_argument("--venue", default="binance")
    p_ready.add_argument("--market-type", default="perp")
    p_ready.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT,LINKUSDT,HYPEUSDT")
    p_ready.add_argument("--frames", default=",".join(SUPPORTED_STORE_FRAMES))
    p_ready.add_argument("--output", default="", help="Optional output JSON path.")

    # 3. registry
    p_reg = sub.add_parser("registry", help="Export deterministic feature registry manifest JSON.")
    p_reg.add_argument("--output", default="", help="Optional output JSON path.")

    # 4. smoke-read (F05)
    p_smoke = sub.add_parser("smoke-read", help="Run F05 DuckDB smoke / PyArrow fallback verification.")
    p_smoke.add_argument("--store-root", required=True, help="Path to materialized feature store root.")
    p_smoke.add_argument("--output", default="", help="Optional output JSON path.")

    # 5. verify-source
    p_verify = sub.add_parser(
        "verify-source",
        help="Stream-verify source manifest(s) and all locator_sha256s file checksums.",
    )
    p_verify.add_argument("--manifest", required=True, help="Active source inventory manifest JSON.")
    p_verify.add_argument("--sealed-manifest", default="", help="Optional sealed manifest copy.")
    p_verify.add_argument("--expected-manifest-sha256", default="", help="Optional pinned SHA-256.")
    p_verify.add_argument("--output", default="", help="Optional output JSON path.")

    return parser


def _emit_json(payload: Any, output_path: str = "") -> None:
    text = json.dumps(_json_safe(payload), indent=2, sort_keys=True, allow_nan=False) + "\n"
    if output_path:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "registry":
        payload = export_feature_registry_manifest(feature_store_registry())
        _emit_json(payload, args.output)
        return 0

    if args.command == "readiness":
        catalog = DataCatalog.from_manifest(args.manifest, enforce_research_boundary=True)
        payload = build_readiness_matrix(
            catalog,
            feature_store_registry(),
            venue=args.venue,
            market_type=args.market_type,
            symbols=_split_csv(args.symbols),
            frames=_split_csv(args.frames),
        )
        _emit_json(payload, args.output)
        return 0

    if args.command == "smoke-read":
        payload = run_duckdb_f05_smoke(args.store_root, enforce_research_boundary=True)
        _emit_json(payload, args.output)
        return 0

    if args.command == "verify-source":
        receipt = verify_source_manifest_integrity(
            args.manifest,
            expected_manifest_sha256=args.expected_manifest_sha256 or None,
            sealed_manifest_path=args.sealed_manifest or None,
            verify_locator_checksums=True,
            enforce_research_boundary=True,
        )
        _emit_json(receipt.as_dict(), args.output)
        return 0

    if args.command == "build":
        if args.periods:
            periods = _split_csv(args.periods)
        elif args.start_period and args.end_period:
            periods = enumerate_month_periods(args.start_period, args.end_period)
        else:
            parser.error("Specify either --periods or both --start-period and --end-period")

        symbol_periods = (
            _parse_symbol_period_spans(args.symbol_period_span)
            if args.symbol_period_span
            else None
        )
        catalog = DataCatalog.from_manifest(args.manifest, enforce_research_boundary=True)
        cfg = FeatureStoreConfig(
            output_root=Path(args.output_root),
            venue=args.venue,
            market_type=args.market_type,
            symbols=_split_csv(args.symbols),
            frames=_split_csv(args.frames),
            periods=periods,
            warmup_bars=args.warmup_bars,
            funding_warmup_events=args.funding_warmup_events,
            prefer_native=not args.derive_only,
            allow_derived=not args.no_derived,
            source_frame=args.source_frame,
            benchmark_symbol=args.benchmark_symbol,
            delayed_policy=args.delayed_policy,
            on_conflict=args.on_conflict,
            enforce_research_boundary=True,
            data03_materialization_status=args.data03_status,
            source_manifest_path=Path(args.manifest),
            source_manifest_sha256=args.expected_manifest_sha256 or None,
            sealed_manifest_path=Path(args.sealed_manifest) if args.sealed_manifest else None,
            verify_source_checksums=bool(args.verify_source_checksums),
            use_staging=bool(args.use_staging),
            resume=bool(args.resume),
            publish_manifest=not bool(args.no_publish_manifest),
            heavy_lock_path=Path(args.heavy_lock) if args.heavy_lock else None,
            enforce_r5_admission=bool(args.r5_admission),
            symbol_periods=symbol_periods,
        )
        builder = FeatureStoreBuilder(catalog, cfg)
        manifest = builder.build_all()
        summary = {
            "schema_version": manifest["schema_version"],
            "registry_version": manifest["registry_version"],
            "registry_hash": manifest["registry_hash"],
            "reproducible_content_hash": manifest["reproducible_content_hash"],
            "data03_materialization_status": manifest["data03_materialization_status"],
            "output_root": str(cfg.output_root),
            "published_manifest": cfg.publish_manifest,
            "partition_count": manifest["partition_count"],
            "total_rows": manifest["total_rows"],
            "total_bytes": manifest["total_bytes"],
            "skipped_partitions": len(manifest["skipped_partitions"]),
            "source_manifest_sha256": manifest["source_manifest_pin"]["source_manifest_sha256"],
            "resource_telemetry": manifest["resource_telemetry"],
        }
        _emit_json(summary)
        return 0

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
