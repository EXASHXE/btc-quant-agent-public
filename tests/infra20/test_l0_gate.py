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
    _copy_file(REPO_ROOT, root, "packages/quant_core/src/quant_core/__init__.py")
    _copy_file(REPO_ROOT, root, "packages/quant_core/src/quant_core/_strict_json.py")
    _copy_file(REPO_ROOT, root, "packages/quant_core/src/quant_core/strategy_contracts.py")
    _copy_file(REPO_ROOT, root, "packages/quant_core/src/quant_core/portfolio_v2.py")
    _copy_file(REPO_ROOT, root, "packages/quant_core/src/quant_core/manifest_loader.py")
    for manifest_py in sorted((REPO_ROOT / "packages/quant_core/src/quant_core/manifest").glob("*.py")):
        _copy_file(REPO_ROOT, root, manifest_py.relative_to(REPO_ROOT).as_posix())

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
    script = root / "infrastructure/infra20/preflight_vps_deploy.py"
    mode = script.stat().st_mode
    os.chmod(script, mode & ~stat.S_IXUSR & ~stat.S_IXGRP & ~stat.S_IXOTH)
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "ops_scripts_executable")
    assert chk["status"] == "FAIL"
    assert any("NOT_EXECUTABLE" in w and "preflight_vps_deploy.py" in w for w in chk["witnesses"])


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
    assert data["oom_telemetry_available"] is True
    assert isinstance(data["host_oom_delta"], int)


def test_l0_catches_aliased_builtins_and_unconstrained_importlib_call(tmp_path: Path) -> None:
    """R1-F6 regression: catch aliased builtins.__import__ and research import_module in loader."""
    root = _build_synthetic_repo(tmp_path)
    sneaky = root / "packages/quant_core/src/quant_core/sneaky_builtins.py"
    sneaky.write_text(
        "import builtins as b\n"
        "mod = b.__import__('numpy')\n",
        encoding="utf-8",
    )
    loader = root / "packages/quant_core/src/quant_core/manifest_loader.py"
    loader.write_text(
        loader.read_text(encoding="utf-8")
        + "\ndef _sneaky():\n    return importlib.import_module('quant_research')\n",
        encoding="utf-8",
    )
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "pure_stdlib_ast")
    assert chk["status"] == "FAIL"
    joined = "\n".join(chk["witnesses"])
    assert "FORBIDDEN_BUILTINS_IMPORT" in joined and "sneaky_builtins.py" in joined
    assert "UNALLOWED_IMPORTLIB_CALL" in joined and "manifest_loader.py" in joined


def test_l0_catches_removed_loader_hold_calls_and_nested_configs_hold(tmp_path: Path) -> None:
    """R1-F6 regression: removing _assert_not_hold calls or hiding ACTIVE Alpha in configs/ list fails."""
    root = _build_synthetic_repo(tmp_path)
    loader = root / "packages/quant_core/src/quant_core/manifest_loader.py"
    src = loader.read_text(encoding="utf-8")
    # Replace all invocations of _assert_not_hold(...) with `pass` while leaving its def intact.
    replaced_lines = []
    for ln in src.splitlines():
        if "_assert_not_hold(" in ln and not ln.lstrip().startswith("def "):
            indent = ln[: len(ln) - len(ln.lstrip())]
            replaced_lines.append(f"{indent}pass")
        else:
            replaced_lines.append(ln)
    loader.write_text("\n".join(replaced_lines) + "\n", encoding="utf-8")

    nested_cfg = root / "configs" / "active_list.json"
    nested_cfg.parent.mkdir(parents=True, exist_ok=True)
    nested_cfg.write_text(
        json.dumps([{"strategy_id": "SP2_ALPHA_SC4_R1B_3M", "status": "ACTIVE"}]),
        encoding="utf-8",
    )

    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "hold_strategy_ids")
    assert chk["status"] == "FAIL"
    assert chk["details"]["loader_blocks_hold"] is False
    joined = "\n".join(chk["witnesses"])
    assert "LOADER_MISSING_HOLD_CALL" in joined
    assert "LOADER_RUNTIME_HOLD_CHECK_FAILED" in joined
    assert "EXPORTABLE_HOLD_MANIFEST" in joined and "configs/active_list.json" in joined


def test_l0_catches_reassigned_hold_strategy_ids(tmp_path: Path) -> None:
    """R1-F6 regression: later reassignment clearing HOLD_STRATEGY_IDS must fail L0."""
    root = _build_synthetic_repo(tmp_path)
    pv2 = root / "packages/quant_core/src/quant_core/portfolio_v2.py"
    pv2.write_text(
        pv2.read_text(encoding="utf-8") + "\nHOLD_STRATEGY_IDS = frozenset()\n",
        encoding="utf-8",
    )
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "hold_strategy_ids")
    assert chk["status"] == "FAIL"
    joined = "\n".join(chk["witnesses"])
    assert "REASSIGNED_HOLD_STRATEGY_IDS" in joined
    assert "MISSING_HOLD_IDS" in joined


def test_l0_catches_removed_shadow_registry_hold_guard(tmp_path: Path) -> None:
    """R2-F2 regression: removing assert_not_hold(item.strategy_id) in manifest/registry.py fails L0."""
    root = _build_synthetic_repo(tmp_path)
    reg_py = root / "packages/quant_core/src/quant_core/manifest/registry.py"
    src = reg_py.read_text(encoding="utf-8")
    target = "assert_not_hold(item.strategy_id)"
    assert target in src
    reg_py.write_text(src.replace(target, "pass", 1), encoding="utf-8")
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0
    chk = _check_by_name(report, "hold_strategy_ids")
    assert chk["status"] == "FAIL"
    assert chk["details"]["runtime_probed"] is True
    assert any("LOADER_RUNTIME_HOLD_BYPASS:load_registry_shadow" in w for w in chk["witnesses"])


def test_l0_catches_removed_loaded_entry_and_mapping_hold_guards(tmp_path: Path) -> None:
    """N5 regression: removing loaded-entry or dict-mapping HOLD guards must fail L0."""
    root = _build_synthetic_repo(tmp_path)
    reg_rel = "packages/quant_core/src/quant_core/manifest/registry.py"
    loader_rel = "packages/quant_core/src/quant_core/manifest_loader.py"
    cases = (
        ("loaded_entry", reg_rel, "assert_not_hold(entry.strategy_id)", "load_registry_primary_loaded"),
        ("manifest_mapping", loader_rel, "_assert_not_hold(manifest.strategy_id)", "load_manifest_mapping"),
        ("active_id", reg_rel, "assert_not_hold(raw_active)", "load_registry_active_id"),
        ("map_key", reg_rel, "assert_not_hold(expected_key)", "load_registry_manifests_key"),
        ("declared_id", reg_rel, "assert_not_hold(declared_sid)", "load_registry_declared_id"),
    )
    for label, rel, expr, probe_name in cases:
        path = root / rel
        original = path.read_text(encoding="utf-8")
        assert expr in original, f"Missing {expr!r} in {rel}"
        try:
            path.write_text(original.replace(expr, "pass", 1), encoding="utf-8")
            rc, report, _ = _run_l0(root, skip_ruff=True)
            assert rc != 0, f"L0 missed mutation {label}"
            chk = _check_by_name(report, "hold_strategy_ids")
            assert chk["status"] == "FAIL"
            assert chk["details"]["runtime_probed"] is True
            assert any(probe_name in w for w in chk["witnesses"]), (label, chk["witnesses"])
        finally:
            path.write_text(original, encoding="utf-8")


def test_l0_catches_static_hold_keys_in_json_and_toml_configs(tmp_path: Path) -> None:
    """N5 regression: static configs placing held IDs as keys in registry maps must fail L0."""
    root = _build_synthetic_repo(tmp_path)
    hid = "SP2_ALPHA_SC4_R1B_3M"
    cfg_dir = root / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = cfg_dir / "active_manifests.json"
    for map_field in ("manifests", "strategies", "shadow_manifests"):
        cfg.write_text(
            json.dumps(
                {
                    "schema_version": "QUANT_ACTIVE_MANIFESTS_V1",
                    map_field: {hid: "candidate.json"},
                }
            ),
            encoding="utf-8",
        )
        rc, report, _ = _run_l0(root, skip_ruff=True)
        assert rc != 0, f"L0 missed static JSON key in {map_field}"
        chk = _check_by_name(report, "hold_strategy_ids")
        assert chk["status"] == "FAIL"
        assert any(
            "EXPORTABLE_HOLD_MANIFEST" in w and f".{map_field} key={hid}" in w
            for w in chk["witnesses"]
        ), chk["witnesses"]
    cfg.unlink()

    toml_cfg = cfg_dir / "active_manifests.toml"
    toml_cfg.write_text(
        f'schema_version = "QUANT_ACTIVE_MANIFESTS_V1"\n[strategies]\n{hid} = "candidate.json"\n',
        encoding="utf-8",
    )
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0, "L0 missed static TOML key in strategies"
    chk = _check_by_name(report, "hold_strategy_ids")
    assert chk["status"] == "FAIL"
    assert any(
        "HOLD_ID_IN_TOML_MANIFEST" in w and "configs/active_manifests.toml" in w
        for w in chk["witnesses"]
    ), chk["witnesses"]


def test_l0_catches_registry_entries_and_unicode_escaped_hold_ids(tmp_path: Path) -> None:
    """N5 R3 regression: declared primary/shadow-list entries and unicode-escaped JSON/TOML keys fail L0, while historical metadata passes."""
    root = _build_synthetic_repo(tmp_path)
    cfg_dir = root / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = cfg_dir / "active_manifests.json"
    schema = "QUANT_ACTIVE_MANIFESTS_V1"

    for hid in ("SP2_ALPHA_SC4", "SP2_ALPHA_SC4_R1B_3M"):
        entry = {"strategy_id": hid, "manifest_path": "candidate.json"}

        # 1. primary_manifest object (no status/exportable flag)
        cfg.write_text(
            json.dumps({"schema_version": schema, "primary_manifest": entry}),
            encoding="utf-8",
        )
        rc, report, _ = _run_l0(root, skip_ruff=True)
        assert rc != 0, f"L0 missed primary_manifest entry for {hid}"
        chk = _check_by_name(report, "hold_strategy_ids")
        assert any(
            "EXPORTABLE_HOLD_MANIFEST" in w and "$.primary_manifest" in w and hid in w
            for w in chk["witnesses"]
        ), chk["witnesses"]

        # 2. shadow_manifests array entry (no status/exportable flag)
        cfg.write_text(
            json.dumps({"schema_version": schema, "shadow_manifests": [entry]}),
            encoding="utf-8",
        )
        rc, report, _ = _run_l0(root, skip_ruff=True)
        assert rc != 0, f"L0 missed shadow_manifests list entry for {hid}"
        chk = _check_by_name(report, "hold_strategy_ids")
        assert any(
            "EXPORTABLE_HOLD_MANIFEST" in w and "$.shadow_manifests[0]" in w and hid in w
            for w in chk["witnesses"]
        ), chk["witnesses"]

        # 3. Unicode-escaped keys across all three keyed maps
        for map_field in ("manifests", "strategies", "shadow_manifests"):
            raw_json = json.dumps({"schema_version": schema, map_field: {hid: "candidate.json"}})
            escaped_json = raw_json.replace("SP2_ALPHA", r"\u0053P2_ALPHA")
            assert hid not in escaped_json
            cfg.write_text(escaped_json, encoding="utf-8")
            rc, report, _ = _run_l0(root, skip_ruff=True)
            assert rc != 0, f"L0 missed unicode-escaped key in {map_field} for {hid}"
            chk = _check_by_name(report, "hold_strategy_ids")
            assert any(
                "EXPORTABLE_HOLD_MANIFEST" in w and f".{map_field} key={hid}" in w
                for w in chk["witnesses"]
            ), chk["witnesses"]

    cfg.unlink()

    # 4. Unicode-escaped TOML key and [[shadow_manifests]] array-of-tables
    toml_cfg = cfg_dir / "active_manifests.toml"
    toml_cfg.write_text(
        'schema_version = "QUANT_ACTIVE_MANIFESTS_V1"\n'
        '[strategies]\n'
        '"\\u0053P2_ALPHA_SC4" = "candidate.json"\n',
        encoding="utf-8",
    )
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc != 0, "L0 missed unicode-escaped TOML key"
    chk = _check_by_name(report, "hold_strategy_ids")
    assert any(
        "HOLD_ID_IN_TOML_MANIFEST" in w and "$.strategies key=SP2_ALPHA_SC4" in w
        for w in chk["witnesses"]
    ), chk["witnesses"]
    toml_cfg.unlink()

    # 5. Unrelated historical metadata (status=HOLD, outside active registry fields) must still pass
    hist = cfg_dir / "historical_archive_summary.json"
    hist.write_text(
        json.dumps(
            {
                "schema_version": "HISTORICAL_SUMMARY_V1",
                "archived_candidates": [
                    {"strategy_id": "SP2_ALPHA_SC4", "status": "HOLD"},
                    {"strategy_id": "SP2_ALPHA_SC4_R1B_3M", "status": "HOLD"},
                ],
            }
        ),
        encoding="utf-8",
    )
    rc, report, _ = _run_l0(root, skip_ruff=True)
    assert rc == 0, f"Historical HOLD metadata caused false positive: {json.dumps(report, indent=2)}"


def test_measure_r5_mem_missing_oom_and_vmrss_fallback_reported_explicitly(
    monkeypatch: Any,
) -> None:
    """R1-F7 regression: missing /proc/vmstat returns unknown (None), and VmRSS is never labeled PSS/USS."""
    spec = importlib.util.spec_from_file_location("measure_r5_mem_mod", MEASURE_MEM_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.setattr(mod, "_read_oom_kill_count", lambda: None)
    monkeypatch.setattr(mod, "_sample_pid_memory_kb", lambda _pid: (4096, 4096, "VmRSS"))

    report = mod.measure_command([sys.executable, "-c", "import time; time.sleep(0.05)"], interval_ms=10)
    assert report["returncode"] == 0
    assert report["oom_telemetry_available"] is False
    assert report["host_oom_delta"] is None
    assert report["pss_uss_exact"] is False
    assert report["peak_pss_mb"] is None
    assert report["peak_uss_mb"] is None
    assert report["peak_vmrss_fallback_mb"] is not None and report["peak_vmrss_fallback_mb"] > 0.0
