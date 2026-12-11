"""CLI entry point for ML-02B frozen empirical pilot (with fail-closed ledger gate)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .contracts import (
    DEFAULT_CANDIDATE_MANIFEST_PATH,
    DEFAULT_DATA03_INVENTORY_PATH,
    DEFAULT_FEATURE_STORE_ROOT,
    DEFAULT_HEAVY_LOCK_PATH,
    DEFAULT_PREREG_FROZEN_PATH,
    DEFAULT_PRIOR_LEDGER_PATH,
    ML02B_OWNER_AUTH_REF,
)
from .runner import run_empirical_pilot_with_ledger_gate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run frozen ML-PILOT-01 empirical pilot (ML-02B).")
    parser.add_argument("--code-commit", required=True, help="Exact committed Git SHA (pre-outcome pin).")
    parser.add_argument("--evidence-dir", required=True, type=Path, help="New evidence directory path.")
    parser.add_argument("--prior-ledger", type=Path, default=DEFAULT_PRIOR_LEDGER_PATH)
    parser.add_argument("--feature-store-root", type=Path, default=DEFAULT_FEATURE_STORE_ROOT)
    parser.add_argument("--data03-inventory", type=Path, default=DEFAULT_DATA03_INVENTORY_PATH)
    parser.add_argument("--prereg-frozen", type=Path, default=DEFAULT_PREREG_FROZEN_PATH)
    parser.add_argument("--candidate-manifest", type=Path, default=DEFAULT_CANDIDATE_MANIFEST_PATH)
    parser.add_argument("--heavy-lock", type=Path, default=DEFAULT_HEAVY_LOCK_PATH)
    parser.add_argument("--owner-auth-ref", default=ML02B_OWNER_AUTH_REF)
    args = parser.parse_args(argv)

    result = run_empirical_pilot_with_ledger_gate(
        code_commit_sha=args.code_commit,
        evidence_dir=args.evidence_dir,
        prior_ledger_path=args.prior_ledger,
        feature_store_root=args.feature_store_root,
        data03_inventory_path=args.data03_inventory,
        prereg_frozen_path=args.prereg_frozen,
        candidate_manifest_path=args.candidate_manifest,
        heavy_lock_path=args.heavy_lock,
        owner_auth_ref=args.owner_auth_ref,
    )
    print(json.dumps({"status": result["status"], "evidence_dir": str(args.evidence_dir)}, indent=2))
    return 0 if result["status"] in ("COMPLETE_PENDING_SOL_QA", "HOLD_BEFORE_OUTCOME") else 1


if __name__ == "__main__":
    sys.exit(main())
