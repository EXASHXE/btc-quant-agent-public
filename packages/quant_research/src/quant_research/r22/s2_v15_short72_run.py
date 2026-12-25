"""Sharded CLI entrypoint for PKG-R22-V15-SHORT-EXT-72H.

Run each asset shard in its own single-worker Python process under R5 WSL host protection:
    flock -x -w 180 /tmp/quant-wave-d-heavy.lock python -m quant_research.r22.s2_v15_short72_run --stage asset --asset ETHUSDT
    flock -x -w 180 /tmp/quant-wave-d-heavy.lock python -m quant_research.r22.s2_v15_short72_run --stage asset --asset BTCUSDT
    flock -x -w 180 /tmp/quant-wave-d-heavy.lock python -m quant_research.r22.s2_v15_short72_run --stage asset --asset SOLUSDT
    flock -x -w 180 /tmp/quant-wave-d-heavy.lock python -m quant_research.r22.s2_v15_short72_run --stage publish
"""

from __future__ import annotations

import argparse
from pathlib import Path

from .s2_v15_risk_reval_contracts import write_json_strict
from .s2_v15_short72_contracts import ASSETS, SHORT72_EVIDENCE_DIR, SHORT72_SHARDS_DIR
from .s2_v15_short72_eval import evaluate_short72_asset
from .s2_v15_short72_report import publish_short72_bundle


def run_asset_shard(
    asset: str,
    *,
    shards_dir: Path = SHORT72_SHARDS_DIR,
    parity_samples_per_exit: int = 12,
) -> Path:
    report = evaluate_short72_asset(asset, parity_samples_per_exit=parity_samples_per_exit)
    out_path = shards_dir / f"{asset}_short72.json"
    write_json_strict(out_path, report)
    print(f"[SHORT72:SHARD] Saved {out_path}", flush=True)
    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="PKG-R22-V15-SHORT-EXT-72H sharded DEV study runner (2.5% NAV / 5x)"
    )
    parser.add_argument(
        "--stage",
        choices=("asset", "publish", "all"),
        required=True,
        help="Run one asset shard, publish final evidence bundle, or run all sequentially.",
    )
    parser.add_argument(
        "--asset",
        choices=ASSETS,
        help="Asset symbol (required when --stage asset).",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=SHORT72_EVIDENCE_DIR,
        help="Isolated evidence output directory.",
    )
    parser.add_argument(
        "--parity-samples",
        type=int,
        default=12,
        help="Minimum uniform parity sample count per exit family per asset.",
    )
    args = parser.parse_args(argv)
    shards_dir = args.evidence_dir / "shards"

    if args.stage == "asset":
        if not args.asset:
            parser.error("--asset is required when --stage asset")
        run_asset_shard(
            args.asset,
            shards_dir=shards_dir,
            parity_samples_per_exit=args.parity_samples,
        )
    elif args.stage == "publish":
        publish_short72_bundle(evidence_dir=args.evidence_dir, shards_dir=shards_dir)
    else:
        for asset in ASSETS:
            run_asset_shard(
                asset,
                shards_dir=shards_dir,
                parity_samples_per_exit=args.parity_samples,
            )
        publish_short72_bundle(evidence_dir=args.evidence_dir, shards_dir=shards_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
