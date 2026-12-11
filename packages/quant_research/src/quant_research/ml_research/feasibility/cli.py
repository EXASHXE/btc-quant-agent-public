"""CLI entrypoint for reproducible ML-02A outcome-blind feasibility scans."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from .contracts import PRIMARY_SYMBOLS
from .runner import run_blind_feasibility_scan, write_feasibility_evidence_bundle


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run outcome-blind ML-02A feasibility scan on read-only DATA04 v2 feature store."
    )
    parser.add_argument(
        "--store-root",
        required=True,
        help="Read-only DATA04 v2 feature store root directory.",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Evidence directory for feature-only manifest, counts, coverage, and admission freeze.",
    )
    parser.add_argument(
        "--precount-json",
        required=True,
        help="Path to pre-count sealed preregistration JSON.",
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=list(PRIMARY_SYMBOLS),
        help="Primary symbols to scan (default: BTCUSDT ETHUSDT SOLUSDT).",
    )
    parser.add_argument(
        "--no-verify-partition-sha256",
        action="store_true",
        help="Skip streaming SHA-256 verification of consumed Parquet files (testing only).",
    )
    parser.add_argument(
        "--no-r5-admission",
        action="store_true",
        help="Skip R5 resource admission check (testing only).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = run_blind_feasibility_scan(
        args.store_root,
        symbols=tuple(args.symbols),
        verify_partition_sha256=not args.no_verify_partition_sha256,
        enforce_r5_admission=not args.no_r5_admission,
    )
    written = write_feasibility_evidence_bundle(
        result,
        output_dir=args.output_dir,
        precount_json_path=args.precount_json,
    )
    summary = {
        "verdict": result.capacity_and_verdict["verdict"],
        "selected_model_tier": result.capacity_and_verdict["selected_model_tier"],
        "primary_arm_id": result.capacity_and_verdict["primary_arm_id"],
        "candidate_manifest_hash": result.candidate_manifest_hash,
        "limiting_numbers": result.capacity_and_verdict["limiting_numbers"],
        "a3b_admitted": result.coverage_and_admission["a3b_ratio_admission_summary"]["admitted_fields"],
        "a3b_excluded": result.coverage_and_admission["a3b_ratio_admission_summary"]["excluded_fields"],
        "written_files": written,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
