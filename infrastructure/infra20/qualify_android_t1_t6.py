#!/usr/bin/env python3
"""Pure-stdlib read-only auditor for Android T1-T6 qualification evidence in terminal_app.sqlite.

Opens ``terminal_app.sqlite`` STRICTLY read-only (``mode=ro`` URI + ``PRAGMA query_only=ON``).
Enforces:
  - T1 (Foreground CRITICAL): ATTEMPTED -> PROVIDER_ACK -> DEVICE_RECEIPT -> HUMAN_ACTION
  - T2 (Doze / Standby): ATTEMPTED -> PROVIDER_ACK -> DEVICE_RECEIPT
  - T3 (Force-Stopped + Deep Link): ATTEMPTED -> PROVIDER_ACK -> DEVICE_RECEIPT
  - T4 (Post-Reboot Persistence): ATTEMPTED -> PROVIDER_ACK -> DEVICE_RECEIPT
  - T5 (Wi-Fi <-> Cellular Roaming): ATTEMPTED -> PROVIDER_ACK -> DEVICE_RECEIPT
  - T6 (Airplane Mode Negative Control): ATTEMPTED -> PROVIDER_ACK and ZERO DEVICE_RECEIPT
    (fails closed if any fabricated DEVICE_RECEIPT exists on T6).

Outputs:
  - ``<output-dir>/T1_T6_QUALIFICATION_RECEIPT.json``
  - ``<output-dir>/SHA256SUMS``

Exit codes:
  0: PASS (all T1-T6 checks passed)
  1: FAIL (one or more qualification checks failed)
  2: CONFIG_ERROR (invalid manifest, missing database, or schema error)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

SCHEMA_VERSION = "ANDROID_T1_T6_QUALIFICATION_V1"
RECEIPT_FILENAME = "T1_T6_QUALIFICATION_RECEIPT.json"
SHA256SUMS_FILENAME = "SHA256SUMS"

TEST_CASES: tuple[str, ...] = ("T1", "T2", "T3", "T4", "T5", "T6")
ALLOWED_SEVERITIES: frozenset[str] = frozenset({"CRITICAL", "OPPORTUNITY", "INFO"})

CASE_SPECS: dict[str, dict[str, Any]] = {
    "T1": {
        "title": "Foreground CRITICAL + HUMAN_ACTION",
        "required_states": ("ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT", "HUMAN_ACTION"),
        "forbid_device_receipt": False,
    },
    "T2": {
        "title": "Android Doze / Standby",
        "required_states": ("ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT"),
        "forbid_device_receipt": False,
    },
    "T3": {
        "title": "App Force-Stopped + Deep Link",
        "required_states": ("ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT"),
        "forbid_device_receipt": False,
    },
    "T4": {
        "title": "Post-Reboot Persistence",
        "required_states": ("ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT"),
        "forbid_device_receipt": False,
    },
    "T5": {
        "title": "Wi-Fi <-> Cellular Roaming",
        "required_states": ("ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT"),
        "forbid_device_receipt": False,
    },
    "T6": {
        "title": "Airplane Mode (Negative Control)",
        "required_states": ("ATTEMPTED", "PROVIDER_ACK"),
        "forbid_device_receipt": True,
    },
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _open_strict_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve(strict=True)
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.execute("PRAGMA query_only=ON")
    row = conn.execute("PRAGMA query_only").fetchone()
    if row is None or int(row[0]) != 1:
        conn.close()
        raise RuntimeError("FAILED_TO_ENABLE_PRAGMA_QUERY_ONLY")
    return conn


def _normalize_case_entries(case_id: str, raw_case: Any) -> list[dict[str, Any]]:
    if isinstance(raw_case, Mapping) and "notifications" in raw_case:
        raw_list = raw_case["notifications"]
        if not isinstance(raw_list, list) or not raw_list:
            raise ValueError(f"{case_id}.notifications must be a non-empty list")
    elif isinstance(raw_case, Mapping):
        raw_list = [raw_case]
    elif isinstance(raw_case, list) and raw_case:
        raw_list = raw_case
    else:
        raise ValueError(f"Manifest entry for {case_id} must be a mapping or non-empty list")

    entries: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            raise TypeError(f"Manifest notification entry for {case_id} must be a mapping")
        dedupe_key = item.get("dedupe_key")
        revision = item.get("revision")
        if type(dedupe_key) is not str or not dedupe_key.strip():
            raise ValueError(f"{case_id} missing valid dedupe_key")
        if type(revision) is not int or revision < 1:
            raise ValueError(f"{case_id} missing valid positive int revision")
        expected_sev = item.get("expected_severity")
        if expected_sev is not None and expected_sev not in ALLOWED_SEVERITIES:
            raise ValueError(f"{case_id} invalid expected_severity: {expected_sev!r}")
        entries.append(
            {
                "dedupe_key": dedupe_key.strip(),
                "revision": revision,
                "expected_severity": expected_sev,
            }
        )
    return entries


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _audit_notification_entry(
    conn: sqlite3.Connection,
    case_id: str,
    entry: Mapping[str, Any],
    *,
    has_outbox: bool,
) -> dict[str, Any]:
    spec = CASE_SPECS[case_id]
    dedupe_key = str(entry["dedupe_key"])
    revision = int(entry["revision"])
    expected_sev = entry.get("expected_severity")

    errors: list[str] = []
    notif_row = conn.execute(
        "SELECT severity, expiry_ms FROM notifications WHERE dedupe_key=? AND revision=?",
        (dedupe_key, revision),
    ).fetchone()
    if notif_row is None:
        return {
            "dedupe_key": dedupe_key,
            "revision": revision,
            "passed": False,
            "errors": ["NOTIFICATION_NOT_FOUND"],
            "receipts": {},
            "outbox_status": None,
        }

    actual_sev, expiry_ms = str(notif_row[0]), int(notif_row[1])
    if expected_sev is not None and actual_sev != expected_sev:
        errors.append(f"SEVERITY_MISMATCH:expected={expected_sev}:actual={actual_sev}")

    receipt_rows = conn.execute(
        """SELECT state, observed_ms, evidence_id FROM receipts
           WHERE dedupe_key=? AND revision=?""",
        (dedupe_key, revision),
    ).fetchall()
    receipts_by_state: dict[str, dict[str, Any]] = {}
    for state, observed_ms, evidence_id in receipt_rows:
        receipts_by_state[str(state)] = {
            "observed_ms": int(observed_ms),
            "evidence_id": evidence_id,
        }

    required_states: tuple[str, ...] = spec["required_states"]
    for req_state in required_states:
        if req_state not in receipts_by_state:
            errors.append(f"MISSING_RECEIPT_STATE:{req_state}")
        elif req_state != "ATTEMPTED":
            ev = receipts_by_state[req_state]["evidence_id"]
            if type(ev) is not str or not ev.strip():
                errors.append(f"MISSING_EVIDENCE_ID:{req_state}")

    # Monotonic timestamp ordering across required states.
    prev_ms: int | None = None
    prev_state: str | None = None
    for req_state in required_states:
        rec = receipts_by_state.get(req_state)
        if rec is None:
            continue
        cur_ms = rec["observed_ms"]
        if prev_ms is not None and cur_ms < prev_ms:
            errors.append(f"NON_MONOTONIC_TIMESTAMPS:{prev_state}({prev_ms})>{req_state}({cur_ms})")
        prev_ms = cur_ms
        prev_state = req_state

    # T6 negative control: ZERO fabricated DEVICE_RECEIPT allowed.
    if spec["forbid_device_receipt"] and "DEVICE_RECEIPT" in receipts_by_state:
        errors.append("FABRICATED_DEVICE_RECEIPT_ON_T6")

    outbox_status: str | None = None
    if has_outbox:
        out_row = conn.execute(
            "SELECT status FROM pilot1_notification_outbox WHERE dedupe_key=? AND revision=?",
            (dedupe_key, revision),
        ).fetchone()
        if out_row is not None:
            outbox_status = str(out_row[0])

    return {
        "dedupe_key": dedupe_key,
        "revision": revision,
        "severity": actual_sev,
        "expiry_ms": expiry_ms,
        "passed": not errors,
        "errors": errors,
        "receipts": receipts_by_state,
        "outbox_status": outbox_status,
    }


def qualify_android_t1_t6(
    db_path: Path,
    manifest: Mapping[str, Any],
    *,
    manifest_sha256: str = "",
) -> dict[str, Any]:
    if not isinstance(manifest, Mapping):
        raise TypeError("Manifest must be a JSON object")
    cases_raw = manifest.get("cases", manifest)
    if not isinstance(cases_raw, Mapping):
        raise TypeError("Manifest 'cases' must be a JSON object")

    missing_cases = [cid for cid in TEST_CASES if cid not in cases_raw]
    if missing_cases:
        raise ValueError(f"Manifest missing required cases: {missing_cases}")

    normalized_cases = {
        cid: _normalize_case_entries(cid, cases_raw[cid]) for cid in TEST_CASES
    }
    db_sha256 = _sha256_file(db_path)

    conn = _open_strict_readonly_sqlite(db_path)
    try:
        for req_table in ("notifications", "receipts"):
            if not _has_table(conn, req_table):
                raise ValueError(f"SQLite database missing required table: {req_table}")
        has_outbox = _has_table(conn, "pilot1_notification_outbox")

        case_results: dict[str, dict[str, Any]] = {}
        all_passed = True
        for cid in TEST_CASES:
            entry_results = [
                _audit_notification_entry(conn, cid, entry, has_outbox=has_outbox)
                for entry in normalized_cases[cid]
            ]
            case_passed = all(r["passed"] for r in entry_results)
            if not case_passed:
                all_passed = False
            case_results[cid] = {
                "title": CASE_SPECS[cid]["title"],
                "required_states": list(CASE_SPECS[cid]["required_states"]),
                "forbid_device_receipt": CASE_SPECS[cid]["forbid_device_receipt"],
                "passed": case_passed,
                "notifications": entry_results,
            }
    finally:
        conn.close()

    return {
        "schema_version": SCHEMA_VERSION,
        "overall_status": "PASS" if all_passed else "FAIL",
        "all_passed": all_passed,
        "sqlite_readonly_verified": True,
        "db_path": db_path.name,
        "db_sha256": db_sha256,
        "manifest_sha256": manifest_sha256,
        "cases": case_results,
    }


def write_qualification_outputs(receipt: Mapping[str, Any], output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = output_dir / RECEIPT_FILENAME
    sums_path = output_dir / SHA256SUMS_FILENAME
    encoded = (
        json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    receipt_path.write_bytes(encoded)
    digest = hashlib.sha256(encoded).hexdigest()
    sums_path.write_text(f"{digest}  {RECEIPT_FILENAME}\n", encoding="utf-8")
    return receipt_path, sums_path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python infrastructure/infra20/qualify_android_t1_t6.py",
        description="Read-only SQLite auditor for Android T1-T6 qualification evidence.",
    )
    parser.add_argument("--db", type=Path, required=True, help="Path to terminal_app.sqlite.")
    parser.add_argument(
        "--manifest",
        type=Path,
        required=True,
        help="Path to JSON manifest mapping T1..T6 to (dedupe_key, revision) rows.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Output directory for T1_T6_QUALIFICATION_RECEIPT.json and SHA256SUMS.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        manifest_sha = _sha256_file(args.manifest)
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        receipt = qualify_android_t1_t6(args.db, manifest, manifest_sha256=manifest_sha)
    except (OSError, TypeError, ValueError, RuntimeError, sqlite3.Error) as exc:
        sys.stderr.write(json.dumps({"error": str(exc)}, sort_keys=True) + "\n")
        return 2

    receipt_path, sums_path = write_qualification_outputs(receipt, args.output_dir)
    sys.stdout.write(
        json.dumps(
            {
                "overall_status": receipt["overall_status"],
                "all_passed": receipt["all_passed"],
                "receipt_path": str(receipt_path),
                "sha256sums_path": str(sums_path),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return 0 if receipt["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
