from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
L0_GATE_PATH = REPO_ROOT / "scripts" / "qa" / "run_l0_gate.py"
MEASURE_MEM_PATH = REPO_ROOT / "scripts" / "qa" / "measure_r5_mem.py"


def _load_l0_module() -> Any:
    spec = importlib.util.spec_from_file_location("run_l0_gate_mod", L0_GATE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _copy_file(src_root: Path, dst_root: Path, rel: str, *, preserve_mode: bool = True) -> Path:
    src = src_root / rel
    dst = dst_root / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if not preserve_mode:
        dst.chmod(0o644)
    return dst


def _build_synthetic_repo(tmp_path: Path) -> Path:
    mod = _load_l0_module()
    root = tmp_path / "synthetic_repo"
    root.mkdir()

    # Copy frozen Core & Gate J1 files
    for rel in mod.FROZEN_CORE_SHA256:
        _copy_file(REPO_ROOT, root, rel)
    for rel in mod.GATE_J1_SHA256:
        _copy_file(REPO_ROOT, root, rel)

    # Create pure-stdlib package roots
    for rel_dir in mod.PURE_STDLIB_ROOTS:
        d = root / rel_dir
        d.mkdir(parents=True, exist_ok=True)
    (root / "packages/quant_core/src/quant_core/clean_mod.py").write_text(
        "from __future__ import annotations\nimport json\nVALUE = json.dumps({'ok': True})\n",
        encoding="utf-8",
    )
    _copy_file(REPO_ROOT, root, "packages/quant_core/src/quant_core/portfolio_v2.py")
    _copy_file(REPO_ROOT, root, "packages/quant_core/src/quant_core/manifest_loader.py")

    # Create executable ops scripts
    for rel in mod.OPS_EXECUTABLE_SCRIPTS:
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        dst.chmod(0o755)

    # Minimal clean apps/terminal/
    pkg = root / "apps/terminal/package.json"
    pkg.parent.mkdir(parents=True, exist_ok=True)
    pkg.write_text('{"name": "quant-terminal", "dependencies": {}}\n', encoding="utf-8")
    src_ts = root / "apps/terminal/src/index.ts"
    src_ts.parent.mkdir(parents=True, exist_ok=True)
    src_ts.write_text("export const push = 'unifiedpush';\n", encoding="utf-8")

    return root


def _run_l0(repo_root: Path, *, skip_ruff: bool = False) -> tuple[int, dict[str, Any], float]:
    cmd = [sys.executable, str(L0_GATE_PATH), "--repo-root", str(repo_root), "--json"]
    if skip_ruff:
        cmd.append("--skip-ruff")
    t0 = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    elapsed_s = time.monotonic() - t0
    data = json.loads(proc.stdout)
    return proc.returncode, data, elapsed_s


def _check_by_name(report: dict[str, Any], name: str) -> dict[str, Any]:
    for chk in report["checks"]:
        if chk["name"] == name:
            return chk
    raise AssertionError(f"Missing check {name!r} in report: {report}")


def test_real_repo_l0_gate_passes_under_5s() -> None:
    rc, report, elapsed_s = _run_l0(REPO_ROOT)
    assert rc == 0, f"L0 gate failed on real repo: {json.dumps(report, indent=2)}"
    assert report["status"] == "PASS"
    assert report["passed"] is True
    assert elapsed_s < 5.0, f"L0 gate exceeded 5s budget: {elapsed_s:.3f}s"
    expected_checks = {
        "frozen_core_integrity",
        "gate_j1_integrity",
        "pure_stdlib_ast",
        "ruff_check",
        "ops_scripts_executable",
        "terminal_zero_firebase_gms",
        "hold_strategy_ids",
    }
    assert {c["name"] for c in report["checks"]} == expected_checks
    term_chk = _check_by_name(report, "terminal_zero_firebase_gms")
    assert term_chk["details"]["FIREBASE_COUNT"] == 0
    assert term_chk["details"]["GMS_COUNT"] == 0


def test_synthetic_baseline_passes(tmp_path: Path) -> None:
    root = _build_synthetic_repo(tmp_path)
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc == 0, json.dumps(report, indent=2)
    assert report["status"] == "PASS"


def test_ast_violation_third_party_quant_research_dunder_import(tmp_path: Path) -> None:
    root = _build_synthetic_repo(tmp_path)
    bad = root / "packages/quant_core/src/quant_core/bad_imports.py"
    bad.write_text(
        "import numpy\n"
        "from quant_research.step4 import helper\n"
        "import importlib\n"
        "os_mod = __import__('os')\n",
        encoding="utf-8",
    )
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "pure_stdlib_ast")
    assert chk["status"] == "FAIL"
    joined = "\n".join(chk["witnesses"])
    assert "THIRD_PARTY_IMPORT" in joined and "numpy" in joined
    assert "FORBIDDEN_IMPORT" in joined and "quant_research" in joined
    assert "UNALLOWED_IMPORTLIB" in joined and "bad_imports.py" in joined
    assert "FORBIDDEN_DUNDER_IMPORT" in joined and "bad_imports.py" in joined


def test_terminal_firebase_and_gms_detection(tmp_path: Path) -> None:
    root = _build_synthetic_repo(tmp_path)
    (root / "apps/terminal/package.json").write_text(
        '{"dependencies": {"@capacitor-firebase/messaging": "1.0.0"}}\n',
        encoding="utf-8",
    )
    (root / "apps/terminal/src/gms_bad.ts").write_text(
        "const svc = 'com.google.gms.play-services';\n",
        encoding="utf-8",
    )
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "terminal_zero_firebase_gms")
    assert chk["status"] == "FAIL"
    assert chk["details"]["FIREBASE_COUNT"] >= 1
    assert chk["details"]["GMS_COUNT"] >= 1
    joined = "\n".join(chk["witnesses"])
    assert "FIREBASE_HIT: apps/terminal/package.json:1" in joined
    assert "GMS_HIT: apps/terminal/src/gms_bad.ts:1" in joined


def test_tampered_frozen_core_fails(tmp_path: Path) -> None:
    root = _build_synthetic_repo(tmp_path)
    target = root / "packages/quant_core/src/quant_core/model.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n# tamper\n", encoding="utf-8")
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "frozen_core_integrity")
    assert chk["status"] == "FAIL"
    assert any("SHA256_MISMATCH" in w and "model.py" in w for w in chk["witnesses"])


def test_tampered_and_extra_execution_kernel_fails(tmp_path: Path) -> None:
    root = _build_synthetic_repo(tmp_path)
    target = root / "packages/quant_core/src/quant_core/execution_kernel/ledger.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n# tamper\n", encoding="utf-8")
    extra = root / "packages/quant_core/src/quant_core/execution_kernel/sneaky.py"
    extra.write_text("X = 1\n", encoding="utf-8")
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "gate_j1_integrity")
    assert chk["status"] == "FAIL"
    joined = "\n".join(chk["witnesses"])
    assert "SHA256_MISMATCH" in joined and "ledger.py" in joined
    assert "UNEXPECTED_FILE" in joined and "sneaky.py" in joined


def test_non_executable_ops_script_fails(tmp_path: Path) -> None:
    root = _build_synthetic_repo(tmp_path)
    script = root / "infrastructure/runtime-foundation/quantctl.py"
    mode = script.stat().st_mode
    os.chmod(script, mode & ~stat.S_IXUSR & ~stat.S_IXGRP & ~stat.S_IXOTH)
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "ops_scripts_executable")
    assert chk["status"] == "FAIL"
    assert any("NOT_EXECUTABLE" in w and "quantctl.py" in w for w in chk["witnesses"])


def test_removed_hold_strategy_ids_fails(tmp_path: Path) -> None:
    root = _build_synthetic_repo(tmp_path)
    pv2 = root / "packages/quant_core/src/quant_core/portfolio_v2.py"
    text = pv2.read_text(encoding="utf-8")
    pv2.write_text(text.replace('"SP2_ALPHA_SC4_R1B_3M",', ""), encoding="utf-8")
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "hold_strategy_ids")
    assert chk["status"] == "FAIL"
    assert any("SP2_ALPHA_SC4_R1B_3M" in w for w in chk["witnesses"])


def test_measure_r5_mem_produces_valid_telemetry(tmp_path: Path) -> None:
    out = tmp_path / "mem.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(MEASURE_MEM_PATH),
            "--json-out",
            str(out),
            "--interval-ms",
            "20",
            "--",
            sys.executable,
            "-c",
            "buf = bytearray(2 * 1024 * 1024); print('ok', len(buf))",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ok 2097152" in proc.stdout
    assert out.is_file()
    data = json.loads(out.read_text(encoding="utf-8"))
    for key in (
        "wall_s",
        "peak_pss_mb",
        "peak_uss_mb",
        "mem_available_min_mb",
        "host_oom_delta",
        "returncode",
    ):
        assert key in data, f"Missing telemetry key {key!r}: {data}"
    assert data["returncode"] == 0
    assert data["wall_s"] >= 0.0
    assert data["peak_pss_mb"] >= 0.0
    assert data["peak_uss_mb"] >= 0.0
    assert isinstance(data["host_oom_delta"], int)
