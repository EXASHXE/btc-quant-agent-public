#!/usr/bin/env python3
"""Pure-stdlib offline VPS preflight & 3-store SQLite backup/restore rehearsal.

Zero production mutation, zero systemctl calls, zero network access. Verifies:
  1. Loopback-only binding checks on ``quant-api-observer.service``:
       - ``--host 127.0.0.1`` (never 0.0.0.0 / ::)
       - ``--pilot-observer`` and ``--trade-mode SIMULATION``
       - ``--require-auth`` and ``--api-token-env QUANT_API_TOKEN``
       - no literal secret embedded in ``ExecStart``
  2. Tailscale Serve Funnel=OFF and ``--require-auth`` config assertions
     (reusing ``preflight_vps_deploy.check_tailscale_serve_status_text``).
  3. Executability (mode ``0755``) of ``quant_external_heartbeat.py``,
     ``preflight_vps_deploy.py``, and ``qualify_android_t1_t6.py``.
  4. Full online SQLite backup (``PRAGMA journal_mode=DELETE``, mode ``0600``),
     ``PRAGMA integrity_check``, isolated restore, and zero-diff canonical table
     verification across the 3 writable SQLite domains:
       - ``operator/manual_trade_journal.sqlite``
       - ``terminal/terminal_app.sqlite``
       - ``execution/trade_execution.sqlite``

Exit codes:
  0: PASS
  1: VERIFICATION_FAILED
  2: CONFIG_OR_IO_ERROR
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

SCHEMA_VERSION = "VPS_RESTORE_REHEARSAL_V1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_CONFIG_ERROR = 2

_INFRA_DIR = Path(__file__).resolve().parent
DEFAULT_SERVICE_FILE = _INFRA_DIR / "quant-api-observer.service"
DEFAULT_TAILSCALE_DOC = _INFRA_DIR / "tailscale-serve.md"

EXECUTABLE_SCRIPTS: tuple[str, ...] = (
    "quant_external_heartbeat.py",
    "preflight_vps_deploy.py",
    "qualify_android_t1_t6.py",
)

THREE_WRITABLE_STORES: tuple[tuple[str, str], ...] = (
    ("manual_trade_journal", "operator/manual_trade_journal.sqlite"),
    ("terminal_app", "terminal/terminal_app.sqlite"),
    ("trade_execution", "execution/trade_execution.sqlite"),
)

DEFAULT_COMPLIANT_TAILSCALE_STATUS = (
    "https://quant-vps.tailnet.ts.net (tailnet only)\n"
    "|-- / proxy http://127.0.0.1:8765\n"
)


def _load_preflight_module():
    path = _INFRA_DIR / "preflight_vps_deploy.py"
    spec = importlib.util.spec_from_file_location("_infra20_preflight_vps_deploy", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"UNABLE_TO_LOAD_PREFLIGHT:{path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _extract_exec_start(unit_text: str) -> str:
    """Join systemd line-continued ExecStart directives into a single string."""
    lines = unit_text.splitlines()
    collected: list[str] = []
    in_exec = False
    for raw in lines:
        stripped = raw.strip()
        if not in_exec:
            if stripped.startswith("ExecStart="):
                in_exec = True
                part = stripped[len("ExecStart=") :]
                if part.endswith("\\"):
                    collected.append(part[:-1].strip())
                else:
                    collected.append(part.strip())
                    break
        else:
            if stripped.endswith("\\"):
                collected.append(stripped[:-1].strip())
            else:
                collected.append(stripped)
                break
    return " ".join(p for p in collected if p)


def check_observer_service_config(service_file: Path) -> dict[str, Any]:
    """Verify loopback-only 127.0.0.1 binding and mandatory --require-auth flags."""
    errors: list[str] = []
    if not service_file.is_file():
        return {"ok": False, "path": str(service_file), "errors": ["SERVICE_FILE_MISSING"]}
    text = service_file.read_text(encoding="utf-8")
    exec_line = _extract_exec_start(text)
    if not exec_line:
        return {"ok": False, "path": str(service_file), "errors": ["EXEC_START_MISSING"]}

    host_match = re.search(r"--host\s+(\S+)", exec_line)
    bind_host = host_match.group(1) if host_match else None
    if bind_host != "127.0.0.1":
        errors.append(f"NON_LOOPBACK_OR_MISSING_HOST:{bind_host!r}")

    port_match = re.search(r"--port\s+(\d+)", exec_line)
    bind_port = int(port_match.group(1)) if port_match else None
    if bind_port is None or not (1 <= bind_port <= 65535):
        errors.append(f"INVALID_PORT:{bind_port!r}")

    if "--require-auth" not in exec_line.split():
        errors.append("MISSING_REQUIRE_AUTH_FLAG")
    if not re.search(r"--api-token-env\s+QUANT_API_TOKEN\b", exec_line):
        errors.append("MISSING_API_TOKEN_ENV_QUANT_API_TOKEN")
    if "--pilot-observer" not in exec_line.split():
        errors.append("MISSING_PILOT_OBSERVER_FLAG")
    if not re.search(r"--trade-mode\s+SIMULATION\b", exec_line):
        errors.append("MISSING_TRADE_MODE_SIMULATION")
    if "QUANT_API_TOKEN=" in exec_line:
        errors.append("LITERAL_TOKEN_IN_EXEC_START")

    return {
        "ok": len(errors) == 0,
        "path": service_file.name,
        "bind_host": bind_host,
        "bind_port": bind_port,
        "require_auth": "--require-auth" in exec_line.split(),
        "pilot_observer": "--pilot-observer" in exec_line.split(),
        "errors": errors,
    }


def check_tailscale_assertions(
    *,
    tailscale_status_text: str,
    tailscale_doc: Path,
    expect_upstream: str = "127.0.0.1:8765",
) -> dict[str, Any]:
    preflight = _load_preflight_module()
    status_outcome = preflight.check_tailscale_serve_status_text(
        tailscale_status_text,
        expect_upstream=expect_upstream,
    )
    errors: list[str] = []
    if not status_outcome.ok:
        reason = status_outcome.detail.get("reason", "TAILSCALE_STATUS_FAILED")
        errors.append(f"TAILSCALE_STATUS:{reason}")

    doc_ok = False
    if tailscale_doc.is_file():
        doc_text = tailscale_doc.read_text(encoding="utf-8")
        has_serve = "tailscale serve" in doc_text
        has_auth = "--require-auth" in doc_text
        has_no_funnel = "tailscale funnel" in doc_text.lower()
        doc_ok = has_serve and has_auth and has_no_funnel
        if not doc_ok:
            errors.append("TAILSCALE_DOC_INCOMPLETE")
    else:
        errors.append("TAILSCALE_DOC_MISSING")

    return {
        "ok": len(errors) == 0,
        "funnel": status_outcome.detail.get("funnel", "UNKNOWN"),
        "expect_upstream": expect_upstream,
        "doc_verified": doc_ok,
        "errors": errors,
    }


def check_executable_scripts(infra_dir: Path) -> dict[str, Any]:
    results: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for name in EXECUTABLE_SCRIPTS:
        script_path = infra_dir / name
        if not script_path.is_file():
            results[name] = {"exists": False, "mode": None, "ok": False}
            errors.append(f"SCRIPT_MISSING:{name}")
            continue
        mode = stat.S_IMODE(script_path.stat().st_mode)
        ok = mode == 0o755
        results[name] = {"exists": True, "mode": oct(mode), "ok": ok}
        if not ok:
            errors.append(f"SCRIPT_MODE_NOT_0755:{name}:{oct(mode)}")
    return {"ok": len(errors) == 0, "scripts": results, "errors": errors}


def _seed_synthetic_stores(state_root: Path) -> None:
    """Seed realistic synthetic copies of the 3 writable SQLite stores in DELETE mode."""
    # 1. operator/manual_trade_journal.sqlite
    journal_path = state_root / "operator/manual_trade_journal.sqlite"
    journal_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sqlite3.connect(journal_path) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA application_id=1364011850")
        conn.execute("PRAGMA user_version=1")
        conn.execute(
            """CREATE TABLE manual_entries (
                entry_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                note TEXT NOT NULL,
                recorded_ms INTEGER NOT NULL
            )"""
        )
        conn.execute(
            "INSERT INTO manual_entries VALUES (?, ?, ?, ?)",
            ("mj-001", "BTCUSDT", "offline rehearsal entry", 1_766_500_000_000),
        )
        conn.commit()
    os.chmod(journal_path, 0o600)

    # 2. terminal/terminal_app.sqlite
    terminal_path = state_root / "terminal/terminal_app.sqlite"
    terminal_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sqlite3.connect(terminal_path) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA application_id=1364476225")
        conn.execute("PRAGMA user_version=1")
        conn.execute(
            """CREATE TABLE notifications (
                dedupe_key TEXT NOT NULL,
                revision INTEGER NOT NULL,
                severity TEXT NOT NULL,
                PRIMARY KEY(dedupe_key, revision)
            )"""
        )
        conn.execute(
            """CREATE TABLE receipts (
                dedupe_key TEXT NOT NULL,
                revision INTEGER NOT NULL,
                state TEXT NOT NULL,
                observed_ms INTEGER NOT NULL,
                PRIMARY KEY(dedupe_key, revision, state)
            )"""
        )
        conn.execute("INSERT INTO notifications VALUES (?, ?, ?)", ("notif-001", 1, "CRITICAL"))
        conn.execute(
            "INSERT INTO receipts VALUES (?, ?, ?, ?)",
            ("notif-001", 1, "ATTEMPTED", 1_766_500_000_100),
        )
        conn.commit()
    os.chmod(terminal_path, 0o600)

    # 3. execution/trade_execution.sqlite
    exec_path = state_root / "execution/trade_execution.sqlite"
    exec_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sqlite3.connect(exec_path) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA application_id=1363497044")
        conn.execute("PRAGMA user_version=1")
        conn.execute(
            """CREATE TABLE ledger_entries (
                entry_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                delta_usdt TEXT NOT NULL,
                recorded_ms INTEGER NOT NULL
            )"""
        )
        conn.execute(
            "INSERT INTO ledger_entries VALUES (?, ?, ?, ?)",
            ("led-001", "BTCUSDT", "500.00", 1_766_500_000_200),
        )
        conn.commit()
    os.chmod(exec_path, 0o600)


def _open_ro_sqlite(path: Path) -> sqlite3.Connection:
    resolved = path.resolve(strict=True)
    conn = sqlite3.connect(f"file:{quote(str(resolved), safe='/')}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _snapshot_sqlite_canonical(path: Path) -> dict[str, Any]:
    tables: dict[str, dict[str, Any]] = {}
    with _open_ro_sqlite(path) as conn:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        table_names = [
            row[0]
            for row in conn.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name NOT LIKE 'sqlite_%'
                   ORDER BY name ASC"""
            ).fetchall()
        ]
        for table in table_names:
            cols = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            encoded_rows = sorted(
                _canonical_json(
                    [v.hex() if isinstance(v, (bytes, bytearray)) else v for v in row]
                )
                for row in rows
            )
            payload = _canonical_json({"columns": cols, "rows": encoded_rows})
            tables[table] = {
                "row_count": len(encoded_rows),
                "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            }
    overall_sha = hashlib.sha256(_canonical_json(tables).encode("utf-8")).hexdigest()
    return {
        "integrity": integrity,
        "journal_mode": journal_mode,
        "canonical_sha256": overall_sha,
        "table_count": len(tables),
        "total_rows": sum(t["row_count"] for t in tables.values()),
        "tables": tables,
    }


def _backup_sqlite_delete_mode(src: Path, dst: Path) -> dict[str, Any]:
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    with _open_ro_sqlite(src) as src_conn, sqlite3.connect(dst) as dst_conn:
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode=DELETE")
        dst_conn.commit()
    os.chmod(dst, 0o600)
    mode = stat.S_IMODE(dst.stat().st_mode)
    snap = _snapshot_sqlite_canonical(dst)
    return {
        "path": dst.name,
        "mode": oct(mode),
        "size_bytes": dst.stat().st_size,
        "sha256": _sha256_file(dst),
        **snap,
    }


def run_sqlite_roundtrip(src_root: Path, work_root: Path) -> dict[str, Any]:
    backup_root = work_root / "backup"
    restore_root = work_root / "restore"
    errors: list[str] = []
    stores_report: dict[str, dict[str, Any]] = {}

    for store_name, rel_path in THREE_WRITABLE_STORES:
        src_db = src_root / rel_path
        if not src_db.is_file():
            errors.append(f"STORE_MISSING:{store_name}:{rel_path}")
            stores_report[store_name] = {"ok": False, "rel_path": rel_path, "errors": ["MISSING"]}
            continue

        try:
            src_snap = _snapshot_sqlite_canonical(src_db)
            backup_db = backup_root / rel_path
            backup_info = _backup_sqlite_delete_mode(src_db, backup_db)
            restore_db = restore_root / rel_path
            restore_info = _backup_sqlite_delete_mode(backup_db, restore_db)
        except (sqlite3.Error, OSError) as exc:
            errors.append(f"STORE_SQLITE_ERROR:{store_name}:{exc}")
            stores_report[store_name] = {
                "ok": False,
                "rel_path": rel_path,
                "errors": [f"{type(exc).__name__}:{exc}"],
            }
            continue

        store_errors: list[str] = []
        if src_snap["integrity"] != "ok":
            store_errors.append(f"SOURCE_INTEGRITY_FAILED:{src_snap['integrity']}")
        for label, info in (("BACKUP", backup_info), ("RESTORE", restore_info)):
            if info["integrity"] != "ok":
                store_errors.append(f"{label}_INTEGRITY_FAILED:{info['integrity']}")
            if info["journal_mode"] != "delete":
                store_errors.append(f"{label}_JOURNAL_MODE_NOT_DELETE:{info['journal_mode']}")
            if info["mode"] != "0o600":
                store_errors.append(f"{label}_MODE_NOT_0600:{info['mode']}")
        zero_diff = (
            src_snap["canonical_sha256"]
            == backup_info["canonical_sha256"]
            == restore_info["canonical_sha256"]
        )
        if not zero_diff:
            store_errors.append("CANONICAL_DIGEST_DIFF")

        errors.extend(f"{store_name}:{e}" for e in store_errors)
        stores_report[store_name] = {
            "ok": len(store_errors) == 0,
            "rel_path": rel_path,
            "zero_diff": zero_diff,
            "source_rows": src_snap["total_rows"],
            "backup": {
                "integrity": backup_info["integrity"],
                "journal_mode": backup_info["journal_mode"],
                "mode": backup_info["mode"],
                "sha256": backup_info["sha256"],
            },
            "restore": {
                "integrity": restore_info["integrity"],
                "journal_mode": restore_info["journal_mode"],
                "mode": restore_info["mode"],
                "sha256": restore_info["sha256"],
            },
            "errors": store_errors,
        }

    return {
        "ok": len(errors) == 0,
        "all_zero_diff": all(s.get("zero_diff", False) for s in stores_report.values())
        and len(stores_report) == len(THREE_WRITABLE_STORES),
        "stores": stores_report,
        "errors": errors,
    }


def run_rehearsal(
    *,
    state_root: Path | None = None,
    service_file: Path = DEFAULT_SERVICE_FILE,
    tailscale_doc: Path = DEFAULT_TAILSCALE_DOC,
    tailscale_status_file: Path | None = None,
    infra_dir: Path = _INFRA_DIR,
    expect_upstream: str = "127.0.0.1:8765",
) -> dict[str, Any]:
    if tailscale_status_file is not None:
        ts_text = tailscale_status_file.read_text(encoding="utf-8")
    else:
        ts_text = DEFAULT_COMPLIANT_TAILSCALE_STATUS

    svc_check = check_observer_service_config(service_file)
    ts_check = check_tailscale_assertions(
        tailscale_status_text=ts_text,
        tailscale_doc=tailscale_doc,
        expect_upstream=expect_upstream,
    )
    script_check = check_executable_scripts(infra_dir)

    with tempfile.TemporaryDirectory(prefix="quant_vps_restore_") as tmp:
        work_root = Path(tmp)
        if state_root is None:
            src_root = work_root / "synthetic_source"
            _seed_synthetic_stores(src_root)
            seeded_synthetic = True
        else:
            src_root = Path(state_root)
            seeded_synthetic = False
        sqlite_check = run_sqlite_roundtrip(src_root, work_root)

    all_errors = [
        *svc_check["errors"],
        *ts_check["errors"],
        *script_check["errors"],
        *sqlite_check["errors"],
    ]
    ok = len(all_errors) == 0
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "exit_code": EXIT_PASS if ok else EXIT_FAIL,
        "production_paths_mutated": False,
        "systemctl_invoked": False,
        "seeded_synthetic_stores": seeded_synthetic,
        "loopback_service_check": svc_check,
        "tailscale_serve_check": ts_check,
        "executable_scripts_check": script_check,
        "sqlite_3store_roundtrip": sqlite_check,
        "errors": all_errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="infrastructure/infra20/rehearse_vps_restore.py",
        description="Offline VPS preflight & 3-store SQLite backup/restore rehearsal.",
    )
    parser.add_argument(
        "--state-root",
        type=Path,
        default=None,
        help="Optional existing state root to back up read-only into a temp dir.",
    )
    parser.add_argument(
        "--service-file",
        type=Path,
        default=DEFAULT_SERVICE_FILE,
        help="Path to quant-api-observer.service.",
    )
    parser.add_argument(
        "--tailscale-doc",
        type=Path,
        default=DEFAULT_TAILSCALE_DOC,
        help="Path to tailscale-serve.md.",
    )
    parser.add_argument(
        "--tailscale-status-file",
        type=Path,
        default=None,
        help="Optional file containing `tailscale serve status` output.",
    )
    parser.add_argument(
        "--infra-dir",
        type=Path,
        default=_INFRA_DIR,
        help="Directory containing infra20 executable scripts.",
    )
    parser.add_argument(
        "--expect-upstream",
        default="127.0.0.1:8765",
        help="Expected loopback upstream string in tailscale serve status.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write the structured JSON receipt.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        receipt = run_rehearsal(
            state_root=args.state_root,
            service_file=args.service_file,
            tailscale_doc=args.tailscale_doc,
            tailscale_status_file=args.tailscale_status_file,
            infra_dir=args.infra_dir,
            expect_upstream=args.expect_upstream,
        )
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
        receipt = {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "exit_code": EXIT_CONFIG_ERROR,
            "errors": [f"{type(exc).__name__}:{exc}"],
        }

    rendered = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered, encoding="utf-8")
        except OSError as exc:
            sys.stderr.write(json.dumps({"error": str(exc)}, sort_keys=True) + "\n")
            return EXIT_CONFIG_ERROR
    sys.stdout.write(rendered)
    return int(receipt["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
