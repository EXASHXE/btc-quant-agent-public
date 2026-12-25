#!/usr/bin/env python3
"""Fast (<5s) pure-stdlib Failure-to-Eval L0 structural gate for QUANT.

Encodes historical structural failure modes:
  1. frozen_core_integrity     - 5 frozen Core files (SHA-256 + git ref 5d9a564)
  2. gate_j1_integrity         - execution_kernel/** + strategy_v2.py (SHA-256 + git ref cdebdff)
  3. pure_stdlib_ast           - 0 third-party / quant_research / quant_agent_bridge / __import__ /
                                 unallowed importlib in packages/{quant_runtime,quant_transport,quant_core}/src
  4. ruff_check                - ruff check across core/API/QA Python paths (--skip-ruff for synthetic fixtures)
  5. ops_scripts_executable    - executable mode (S_IXUSR + tracked git 100755) on ops/QA scripts
  6. terminal_zero_firebase_gms - apps/terminal/ FIREBASE_COUNT=0 / GMS_COUNT=0 static guard
  7. hold_strategy_ids         - HOLD_STRATEGY_IDS presence & non-exportability guard
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

FROZEN_CORE_GIT_REF = "5d9a564"
FROZEN_CORE_SHA256: dict[str, str] = {
    "packages/quant_core/src/quant_core/model.py": (
        "715852ceb94ff4e1fd3ee0b5537ded4eb530f21f55167f188e8e4e6039657c24"
    ),
    "packages/quant_core/src/quant_core/engine_v1.py": (
        "0ccc53ccf59ded97f22f971ead5e9261b36ca500f2b7898c712fc199b5ad9d65"
    ),
    "packages/quant_core/src/quant_core/strategy_v1.py": (
        "03c8d10aef11661d486433cff151de58b8a85bfd3e088bc23b0fc53c319238ae"
    ),
    "packages/quant_core/src/quant_core/risk_v1.py": (
        "dbc95782cff5b8cdcd3cea95c7c20c968e68e12d0293c7579ccde9a1560456e2"
    ),
    "packages/quant_transport/src/quant_transport/clock.py": (
        "a35fc3e7266b3a9aec0eaf486fe44283f587abe5e6db5de6f9caa59c7a4e47f7"
    ),
}

GATE_J1_GIT_REF = "cdebdff"
GATE_J1_KERNEL_DIR = "packages/quant_core/src/quant_core/execution_kernel"
GATE_J1_SHA256: dict[str, str] = {
    "packages/quant_core/src/quant_core/execution_kernel/__init__.py": (
        "dbb13769ce8d3d387ecadcf5c847235734eeab0579be5adbc99c9437b46d35c6"
    ),
    "packages/quant_core/src/quant_core/execution_kernel/contracts.py": (
        "50dd015c7ad18f77d80d0125ad0c8e7fcdf61286109b5ec2fa9895a2e67f4141"
    ),
    "packages/quant_core/src/quant_core/execution_kernel/filters.py": (
        "bb8b93c2c270f20cd0730e0349eb7d1480756ece16b9da0805f10a9b7c24bc0f"
    ),
    "packages/quant_core/src/quant_core/execution_kernel/ledger.py": (
        "45bcdbf7b4f6cfa92a6f44c4afee74703ab253d311a6aa364cd4420f23f40895"
    ),
    "packages/quant_core/src/quant_core/execution_kernel/state_machine.py": (
        "c1baa366154dea9fd526ed7f38dc27b5e38f7eeeecb7abbe24c57941b9186de2"
    ),
    "packages/quant_core/src/quant_core/execution_kernel/venue_rules.py": (
        "addad2a0d82944a72eb0e2c49f5278f336e1059988530a55b4e35e3e21d8f3cd"
    ),
    "packages/quant_core/src/quant_core/strategy_v2.py": (
        "f44cea88c579ea24b9086aa250be5a2a7a625412d2d60665957faa412c97abad"
    ),
}

PURE_STDLIB_ROOTS: tuple[str, ...] = (
    "packages/quant_runtime/src",
    "packages/quant_transport/src",
    "packages/quant_core/src",
)
ALLOWED_INTRACORE_PACKAGES: frozenset[str] = frozenset(
    {"quant_runtime", "quant_transport", "quant_core", "__future__"}
)
FORBIDDEN_CORE_PACKAGES: frozenset[str] = frozenset({"quant_research", "quant_agent_bridge"})
IMPORTLIB_ALLOWLIST: dict[str, frozenset[str]] = {
    "packages/quant_core/src/quant_core/manifest_loader.py": frozenset(
        {"importlib", "importlib.util"}
    ),
}

RUFF_TARGETS: tuple[str, ...] = (
    "packages/quant_core/src",
    "packages/quant_transport/src",
    "packages/quant_runtime/src",
    "apps/quant_api/src",
    "scripts/qa",
)

OPS_EXECUTABLE_SCRIPTS: tuple[str, ...] = (
    "scripts/qa/run_offline.sh",
    "scripts/qa/run_l0_gate.py",
    "scripts/qa/measure_r5_mem.py",
    "infrastructure/infra20/preflight_vps_deploy.py",
    "infrastructure/infra20/qualify_android_t1_t6.py",
    "infrastructure/infra20/quant_external_heartbeat.py",
    "infrastructure/infra20/rehearse_s2_clean_cache_upgrade.py",
    "infrastructure/infra20/rehearse_vps_restore.py",
    "infrastructure/runtime-foundation/consolidate_runtime_data.py",
    "infrastructure/runtime-foundation/quantctl.py",
    "tests/phase01/run_offline.sh",
)

TERMINAL_STATIC_FILES: tuple[str, ...] = (
    "apps/terminal/package.json",
    "apps/terminal/android/build.gradle",
    "apps/terminal/android/app/build.gradle",
    "apps/terminal/android/app/capacitor.build.gradle",
    "apps/terminal/android/app/src/main/AndroidManifest.xml",
)
TERMINAL_STATIC_DIRS: tuple[str, ...] = (
    "apps/terminal/android-native",
    "apps/terminal/src",
)
TERMINAL_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {"node_modules", "dist", "build", ".git", "__pycache__"}
)
FIREBASE_RE = re.compile(
    r"com\.google\.firebase|firebase-messaging|firebase-core|firebase_messaging|@capacitor-firebase",
    re.IGNORECASE,
)
GMS_RE = re.compile(
    r"com\.google\.gms|play-services|google-services",
    re.IGNORECASE,
)

REQUIRED_HOLD_STRATEGY_IDS: frozenset[str] = frozenset(
    {"SP2_ALPHA_SC4_R1B_3M", "SP2_ALPHA_SC4"}
)
MANIFEST_SCAN_DIRS: tuple[str, ...] = ("packages", "apps", "infrastructure", "config")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_git_repo(repo_root: Path) -> bool:
    return (repo_root / ".git").exists()


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def _git_diff_names(repo_root: Path, ref: str, paths: list[str]) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--name-only", ref, "--", *paths],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return [f"git diff error vs {ref}: {proc.stderr.strip()}"]
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _result(
    name: str,
    passed: bool,
    elapsed_ms: float,
    witnesses: list[str],
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "status": "PASS" if passed else "FAIL",
        "passed": passed,
        "elapsed_ms": round(elapsed_ms, 2),
        "witnesses": witnesses,
        "details": details or {},
    }


def _check_pinned_hashes(
    repo_root: Path,
    name: str,
    pinned: dict[str, str],
    git_ref: str,
    extra_dir_exact: str | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    witnesses: list[str] = []

    for rel, expected_sha in sorted(pinned.items()):
        path = repo_root / rel
        if not path.is_file():
            witnesses.append(f"MISSING: {rel}")
            continue
        actual_sha = _sha256_file(path)
        if actual_sha != expected_sha:
            witnesses.append(
                f"SHA256_MISMATCH: {rel} expected={expected_sha[:12]} actual={actual_sha[:12]}"
            )

    if extra_dir_exact is not None:
        kernel_dir = repo_root / extra_dir_exact
        if not kernel_dir.is_dir():
            witnesses.append(f"MISSING_DIR: {extra_dir_exact}")
        else:
            expected_kernel_files = {
                rel for rel in pinned if rel.startswith(extra_dir_exact + "/")
            }
            for child in sorted(kernel_dir.rglob("*")):
                if not child.is_file():
                    continue
                if "__pycache__" in child.parts or child.suffix == ".pyc":
                    continue
                rel = child.relative_to(repo_root).as_posix()
                if rel not in expected_kernel_files:
                    witnesses.append(f"UNEXPECTED_FILE: {rel}")

    git_checked = False
    if _is_git_repo(repo_root) and _git_ref_exists(repo_root, git_ref):
        git_checked = True
        diff_paths = sorted(pinned.keys())
        if extra_dir_exact is not None:
            diff_paths.append(extra_dir_exact)
        changed = _git_diff_names(repo_root, git_ref, diff_paths)
        for item in changed:
            witnesses.append(f"GIT_DIFF_VS_{git_ref}: {item}")

    return _result(
        name=name,
        passed=len(witnesses) == 0,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        witnesses=witnesses,
        details={
            "checked_files": len(pinned),
            "git_ref": git_ref,
            "git_ref_checked": git_checked,
        },
    )


def _check_pure_stdlib_ast(repo_root: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    witnesses: list[str] = []
    scanned = 0
    allowed_stdlib = sys.stdlib_module_names | ALLOWED_INTRACORE_PACKAGES
    allowlisted_importlib_hits = 0

    for rel_root in PURE_STDLIB_ROOTS:
        root = repo_root / rel_root
        if not root.is_dir():
            witnesses.append(f"MISSING_ROOT: {rel_root}")
            continue
        for py_file in sorted(root.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            scanned += 1
            rel = py_file.relative_to(repo_root).as_posix()
            try:
                source = py_file.read_text(encoding="utf-8")
                tree = ast.parse(source, filename=rel)
            except SyntaxError as exc:
                witnesses.append(f"SYNTAX_ERROR: {rel}:{exc.lineno}: {exc.msg}")
                continue
            except OSError as exc:
                witnesses.append(f"READ_ERROR: {rel}: {exc}")
                continue

            allowed_importlib = IMPORTLIB_ALLOWLIST.get(rel, frozenset())

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mod = alias.name
                        top = mod.split(".")[0]
                        if top == "importlib":
                            if mod in allowed_importlib:
                                allowlisted_importlib_hits += 1
                            else:
                                witnesses.append(f"UNALLOWED_IMPORTLIB: {rel}:{node.lineno} import {mod}")
                        elif top in FORBIDDEN_CORE_PACKAGES:
                            witnesses.append(f"FORBIDDEN_IMPORT: {rel}:{node.lineno} import {mod}")
                        elif top not in allowed_stdlib:
                            witnesses.append(f"THIRD_PARTY_IMPORT: {rel}:{node.lineno} import {mod}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        continue
                    mod = node.module or ""
                    top = mod.split(".")[0]
                    if top == "importlib":
                        if mod in allowed_importlib:
                            allowlisted_importlib_hits += 1
                        else:
                            witnesses.append(
                                f"UNALLOWED_IMPORTLIB: {rel}:{node.lineno} from {mod} import ..."
                            )
                    elif top in FORBIDDEN_CORE_PACKAGES:
                        witnesses.append(
                            f"FORBIDDEN_IMPORT: {rel}:{node.lineno} from {mod} import ..."
                        )
                    elif top and top not in allowed_stdlib:
                        witnesses.append(
                            f"THIRD_PARTY_IMPORT: {rel}:{node.lineno} from {mod} import ..."
                        )
                elif isinstance(node, ast.Call) and (
                    (isinstance(node.func, ast.Name) and node.func.id == "__import__")
                    or (isinstance(node.func, ast.Attribute) and node.func.attr == "__import__")
                ):
                    witnesses.append(f"FORBIDDEN_DUNDER_IMPORT: {rel}:{node.lineno}")

    return _result(
        name="pure_stdlib_ast",
        passed=len(witnesses) == 0,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        witnesses=witnesses,
        details={
            "files_scanned": scanned,
            "allowlisted_importlib_hits": allowlisted_importlib_hits,
        },
    )


def _check_ruff(repo_root: Path, skip: bool) -> dict[str, Any]:
    t0 = time.perf_counter()
    if skip:
        return _result(
            name="ruff_check",
            passed=True,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            witnesses=[],
            details={"skipped": True},
        )
    ruff_bin = shutil.which("ruff")
    if not ruff_bin:
        return _result(
            name="ruff_check",
            passed=False,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            witnesses=["MISSING_BINARY: ruff not found on PATH"],
        )
    targets = [t for t in RUFF_TARGETS if (repo_root / t).exists()]
    if not targets:
        return _result(
            name="ruff_check",
            passed=False,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            witnesses=["MISSING_TARGETS: no ruff target paths found"],
        )
    proc = subprocess.run(
        [ruff_bin, "check", *targets],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    witnesses: list[str] = []
    if proc.returncode != 0:
        lines = [ln for ln in (proc.stdout + "\n" + proc.stderr).splitlines() if ln.strip()]
        witnesses = lines[:40]
        if len(lines) > 40:
            witnesses.append(f"... ({len(lines) - 40} more lines)")
    return _result(
        name="ruff_check",
        passed=proc.returncode == 0,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        witnesses=witnesses,
        details={"targets": targets, "returncode": proc.returncode},
    )


def _git_tracked_modes(repo_root: Path, rel_paths: tuple[str, ...]) -> dict[str, str]:
    if not _is_git_repo(repo_root):
        return {}
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-s", "--", *rel_paths],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return {}
    modes: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        meta = parts[0].split()
        if meta:
            modes[parts[1].strip()] = meta[0]
    return modes


def _check_ops_scripts_executable(repo_root: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    witnesses: list[str] = []
    tracked_modes = _git_tracked_modes(repo_root, OPS_EXECUTABLE_SCRIPTS)

    for rel in OPS_EXECUTABLE_SCRIPTS:
        path = repo_root / rel
        if not path.is_file():
            witnesses.append(f"MISSING: {rel}")
            continue
        mode = path.stat().st_mode
        if not (mode & stat.S_IXUSR):
            witnesses.append(f"NOT_EXECUTABLE: {rel} mode={oct(stat.S_IMODE(mode))}")
        git_mode = tracked_modes.get(rel)
        if git_mode is not None and git_mode != "100755":
            witnesses.append(f"GIT_MODE_MISMATCH: {rel} git_mode={git_mode} expected=100755")

    return _result(
        name="ops_scripts_executable",
        passed=len(witnesses) == 0,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        witnesses=witnesses,
        details={"scripts_checked": len(OPS_EXECUTABLE_SCRIPTS)},
    )


def _check_terminal_zero_firebase_gms(repo_root: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    witnesses: list[str] = []
    firebase_count = 0
    gms_count = 0
    scanned = 0

    targets: list[Path] = []
    for rel in TERMINAL_STATIC_FILES:
        p = repo_root / rel
        if p.is_file():
            targets.append(p)
    for rel_dir in TERMINAL_STATIC_DIRS:
        d = repo_root / rel_dir
        if not d.is_dir():
            continue
        for root, dirs, files in os.walk(d):
            dirs[:] = sorted(name for name in dirs if name not in TERMINAL_EXCLUDED_DIRS)
            for fname in sorted(files):
                if fname == ".gitignore":
                    continue
                targets.append(Path(root) / fname)

    for target in targets:
        try:
            text = target.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            witnesses.append(f"READ_ERROR: {target}: {exc}")
            continue
        scanned += 1
        rel = target.relative_to(repo_root).as_posix()
        for lineno, line in enumerate(text.splitlines(), start=1):
            if FIREBASE_RE.search(line):
                firebase_count += 1
                witnesses.append(f"FIREBASE_HIT: {rel}:{lineno}")
            if GMS_RE.search(line):
                gms_count += 1
                witnesses.append(f"GMS_HIT: {rel}:{lineno}")

    return _result(
        name="terminal_zero_firebase_gms",
        passed=firebase_count == 0 and gms_count == 0 and len(witnesses) == 0,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        witnesses=witnesses,
        details={
            "files_scanned": scanned,
            "FIREBASE_COUNT": firebase_count,
            "GMS_COUNT": gms_count,
        },
    )


def _extract_string_set(node: ast.expr) -> set[str] | None:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"frozenset", "set"}
    ):
        if len(node.args) == 1:
            return _extract_string_set(node.args[0])
        if not node.args:
            return set()
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        vals: set[str] = set()
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                vals.add(elt.value)
        return vals
    return None


def _check_hold_strategy_ids(repo_root: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    witnesses: list[str] = []

    portfolio_v2_rel = "packages/quant_core/src/quant_core/portfolio_v2.py"
    portfolio_v2_path = repo_root / portfolio_v2_rel
    found_hold_ids: set[str] = set()

    if not portfolio_v2_path.is_file():
        witnesses.append(f"MISSING: {portfolio_v2_rel}")
    else:
        try:
            tree = ast.parse(portfolio_v2_path.read_text(encoding="utf-8"), filename=portfolio_v2_rel)
            found_def = False
            for node in tree.body:
                value: ast.expr | None = None
                if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    if node.target.id == "HOLD_STRATEGY_IDS":
                        value = node.value
                elif isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == "HOLD_STRATEGY_IDS":
                            value = node.value
                if value is not None:
                    found_def = True
                    extracted = _extract_string_set(value)
                    if extracted is not None:
                        found_hold_ids = extracted
                    break
            if not found_def:
                witnesses.append(f"MISSING_HOLD_STRATEGY_IDS: {portfolio_v2_rel}")
            else:
                missing_ids = sorted(REQUIRED_HOLD_STRATEGY_IDS - found_hold_ids)
                if missing_ids:
                    witnesses.append(
                        f"MISSING_HOLD_IDS: {portfolio_v2_rel} missing={missing_ids}"
                    )
        except SyntaxError as exc:
            witnesses.append(f"SYNTAX_ERROR: {portfolio_v2_rel}:{exc.lineno}: {exc.msg}")

    loader_rel = "packages/quant_core/src/quant_core/manifest_loader.py"
    loader_path = repo_root / loader_rel
    loader_blocks_hold = False
    if not loader_path.is_file():
        witnesses.append(f"MISSING: {loader_rel}")
    else:
        try:
            loader_src = loader_path.read_text(encoding="utf-8")
            loader_tree = ast.parse(loader_src, filename=loader_rel)
            imports_hold = False
            has_hold_guard = False
            for node in ast.walk(loader_tree):
                if isinstance(node, ast.ImportFrom) and node.names:
                    if any(a.name == "HOLD_STRATEGY_IDS" for a in node.names):
                        imports_hold = True
                elif isinstance(node, ast.FunctionDef) and node.name == "_assert_not_hold":
                    fn_src = ast.get_source_segment(loader_src, node) or ""
                    if "HOLD_STRATEGY_IDS" in fn_src and "STRATEGY_ON_HOLD" in fn_src:
                        has_hold_guard = True
            loader_blocks_hold = imports_hold and has_hold_guard
            if not imports_hold:
                witnesses.append(f"LOADER_MISSING_HOLD_IMPORT: {loader_rel}")
            if not has_hold_guard:
                witnesses.append(f"LOADER_MISSING_HOLD_GUARD: {loader_rel}")
        except SyntaxError as exc:
            witnesses.append(f"SYNTAX_ERROR: {loader_rel}:{exc.lineno}: {exc.msg}")

    # Ensure no static JSON/TOML manifest under repo dirs declares a hold ID as active/exportable.
    exportable_hits = 0
    for rel_dir in MANIFEST_SCAN_DIRS:
        base = repo_root / rel_dir
        if not base.is_dir():
            continue
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(name for name in dirs if name not in TERMINAL_EXCLUDED_DIRS)
            for fname in sorted(files):
                if not fname.endswith((".json", ".toml")):
                    continue
                fpath = Path(root) / fname
                try:
                    raw = fpath.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if not any(hid in raw for hid in REQUIRED_HOLD_STRATEGY_IDS):
                    continue
                if fname.endswith(".json"):
                    try:
                        parsed = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    sid = parsed.get("strategy_id") or parsed.get("portfolio_id") if isinstance(parsed, dict) else None
                    if sid in REQUIRED_HOLD_STRATEGY_IDS:
                        status = str(parsed.get("status", "")).upper()
                        exportable = bool(parsed.get("exportable", False))
                        if exportable or status in {"ACTIVE", "EXPORTED", "LIVE", "PAPER"}:
                            exportable_hits += 1
                            rel = fpath.relative_to(repo_root).as_posix()
                            witnesses.append(f"EXPORTABLE_HOLD_MANIFEST: {rel} strategy_id={sid}")
                else:
                    rel = fpath.relative_to(repo_root).as_posix()
                    witnesses.append(f"HOLD_ID_IN_TOML_MANIFEST: {rel}")

    return _result(
        name="hold_strategy_ids",
        passed=len(witnesses) == 0,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        witnesses=witnesses,
        details={
            "found_hold_ids": sorted(found_hold_ids),
            "loader_blocks_hold": loader_blocks_hold,
            "exportable_hits": exportable_hits,
        },
    )


def run_gate(repo_root: Path, *, skip_ruff: bool = False) -> dict[str, Any]:
    t0 = time.perf_counter()
    checks = [
        _check_pinned_hashes(
            repo_root,
            name="frozen_core_integrity",
            pinned=FROZEN_CORE_SHA256,
            git_ref=FROZEN_CORE_GIT_REF,
        ),
        _check_pinned_hashes(
            repo_root,
            name="gate_j1_integrity",
            pinned=GATE_J1_SHA256,
            git_ref=GATE_J1_GIT_REF,
            extra_dir_exact=GATE_J1_KERNEL_DIR,
        ),
        _check_pure_stdlib_ast(repo_root),
        _check_ruff(repo_root, skip=skip_ruff),
        _check_ops_scripts_executable(repo_root),
        _check_terminal_zero_firebase_gms(repo_root),
        _check_hold_strategy_ids(repo_root),
    ]
    total_ms = (time.perf_counter() - t0) * 1000.0
    all_passed = all(c["passed"] for c in checks)
    return {
        "gate": "L0",
        "repo_root": str(repo_root),
        "status": "PASS" if all_passed else "FAIL",
        "passed": all_passed,
        "elapsed_ms": round(total_ms, 2),
        "checks": checks,
    }


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QUANT <5s Failure-to-Eval L0 structural gate")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=_default_repo_root(),
        help="Repository root to check (default: auto-resolved from script path)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON telemetry summary")
    parser.add_argument(
        "--skip-ruff",
        action="store_true",
        help="Skip ruff check (for synthetic unit-test fixtures only)",
    )
    args = parser.parse_args(argv)
    report = run_gate(args.repo_root.resolve(), skip_ruff=args.skip_ruff)

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"L0_GATE={report['status']} elapsed_ms={report['elapsed_ms']}")
        for chk in report["checks"]:
            print(f"  [{chk['status']}] {chk['name']} ({chk['elapsed_ms']} ms)")
            for witness in chk["witnesses"]:
                print(f"    WITNESS: {witness}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
