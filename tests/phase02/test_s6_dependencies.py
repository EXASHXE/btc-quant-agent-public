"""I01 & I04: AST import-graph enforcement, frozen B2 and clock digests, and provenance checks."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
import tomllib
from importlib import import_module
from inspect import signature
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGES_DIR = REPO_ROOT / "packages"
S6_DESIGN_DIR = Path("/root/workspace/project/quant-qrkp/s6-design")

STDLIB_TOP_LEVEL = frozenset(sys.stdlib_module_names) | frozenset({"__future__"})

# Exact frozen B2 kernel SHA-256 digests from RC2 (cd8cef634df6075c0bc02ba67240e782e03eb39d)
# and DESIGN_CHECKPOINT_AND_MANIFEST.md.
FROZEN_B2_KERNEL_SHA256 = {
    "model.py": "715852ceb94ff4e1fd3ee0b5537ded4eb530f21f55167f188e8e4e6039657c24",
    "engine_v1.py": "0ccc53ccf59ded97f22f971ead5e9261b36ca500f2b7898c712fc199b5ad9d65",
    "strategy_v1.py": "03c8d10aef11661d486433cff151de58b8a85bfd3e088bc23b0fc53c319238ae",
    "risk_v1.py": "dbc95782cff5b8cdcd3cea95c7c20c968e68e12d0293c7579ccde9a1560456e2",
}

# Package I-1 extends collection, transport and admission. Keep the clock
# implementation pinned and exercise the changed paths with wire/replay tests.
FROZEN_CLOCK_SHA256 = "a35fc3e7266b3a9aec0eaf486fe44283f587abe5e6db5de6f9caa59c7a4e47f7"

FROZEN_CORE_NON_S6_SHA256 = {
    "normalize.py": "5a632f12552b4bb6b6c35c3b64446611e1d5229c689704088ae95d477e298130",
    "usd_m.py": "a05d5083914dd092275745fcd88932b8af890cfa8a8f3953db18f2678f4cf8f1",
    "journal.py": "40ba905fcbeda2dd91a83d1eb9a5ec051ca3bb78c01a8906824392cbfcd67462",
    "reader.py": "5be0e011b3c0d1705a0eec9ee172b3a5ed7794f735e5834a9af68c05561d1616",
}

V13_W1_CORE_SHA256 = {
    "multi_horizon_strategies.py": "e12dc52f832889ddf963370414b32fc891fe467f7202d720d2d56709a267c35e",
    "plan_manifest.py": "79bd3cb2d969f4e4eaf85241658c253eae872e305aa3845f96661d3872a1766f",
    "regime_router_v2.py": "6e0f98b57b0075e5d13b8612b0450cd6076bfeb7b3e07250bfe9c481d095d63c",
}

FROZEN_S6_DESIGN_SHA256 = {
    "S6_CACHE_CONTRACT.md": "6a060335a8b7b56b556bc112f7ce3b8ee992ba05a5c74f59fb0da2716ab246c5",
    "S6_FACTOR_CONTRACT.md": "520c3876568fe47474397109767561011d6549293109378acc909ac1c91e04cf",
    "S6_BRIDGE_AND_CARD_UX_SPEC.md": "5ce9fe2c83d3fca027779cca6c77f83b22e7a1ed718f580d42ed18f52c407850",
    "S6_SCHEMAS_AND_TEST_MATRIX.json": "20ac31bc55c23d9d4cf4b584d82a28b8a803bf745f62e259e39e9600a6b4097d",
    "WAVE_C_PARALLEL_EXECUTION_PLAN.md": "bd42788c859b042bf07ca5ee0fea2c3871f06031e9c61dd1fc64c4e9c43f55e3",
}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _extract_imports(path: Path) -> tuple[set[str], list[tuple[int, str | None, list[str]]]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    top_levels: set[str] = set()
    detailed: list[tuple[int, str | None, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
            for name in names:
                top_levels.add(name.split(".")[0])
            detailed.append((0, None, names))
        elif isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names]
            if node.level == 0 and node.module:
                top_levels.add(node.module.split(".")[0])
            detailed.append((node.level, node.module, names))
    return top_levels, detailed


def _iter_pkg_files(pkg_name: str) -> list[Path]:
    src = PACKAGES_DIR / pkg_name / "src" / pkg_name
    files = sorted(src.rglob("*.py"))
    assert files, f"No Python files found under {src}"
    return files


def test_i01_ast_dependency_allowlist_all_packages():
    """Enforce the dependency allowlist across the four runtime distributions."""
    allowlists = {
        "quant_transport": STDLIB_TOP_LEVEL | {"quant_transport"},
        "quant_core": STDLIB_TOP_LEVEL | {"quant_core", "quant_transport", "quant_runtime"},
        "quant_agent_bridge": STDLIB_TOP_LEVEL | {"quant_agent_bridge", "quant_core", "quant_transport", "quant_runtime"},
        "quant_runtime": STDLIB_TOP_LEVEL | {"quant_runtime"},
    }
    for pkg_name, allowed in allowlists.items():
        for py_file in _iter_pkg_files(pkg_name):
            imported, _ = _extract_imports(py_file)
            disallowed = imported - allowed
            assert not disallowed, f"{py_file} imports disallowed modules: {sorted(disallowed)}"


def test_i01_market_context_pure_stdlib_and_zero_io():
    """quant_core.market_context must be pure stdlib + self with zero I/O, clock, or B2/cache refs."""
    mc_dir = PACKAGES_DIR / "quant_core/src/quant_core/market_context"
    forbidden_stdlib = {
        "os",
        "sys",
        "pathlib",
        "sqlite3",
        "time",
        "datetime",
        "socket",
        "http",
        "urllib",
        "subprocess",
        "shutil",
        "tempfile",
        "io",
    }
    mc_files = sorted(mc_dir.glob("*.py"))
    assert len(mc_files) == 7
    for py_file in mc_files:
        top_levels, detailed = _extract_imports(py_file)
        non_stdlib = top_levels - STDLIB_TOP_LEVEL - {"quant_core"}
        assert not non_stdlib, f"{py_file} imports non-stdlib: {sorted(non_stdlib)}"
        assert not (top_levels & forbidden_stdlib), f"{py_file} imports forbidden I/O/clock module: {top_levels & forbidden_stdlib}"
        for level, module, names in detailed:
            if level > 1:
                raise AssertionError(f"{py_file} escapes market_context via relative import level={level}")
            if level == 0 and module and module.startswith("quant_core"):
                assert module.startswith("quant_core.market_context"), f"{py_file} imports outside market_context: {module}"
            for name in names:
                assert name not in {"rolling_cache", "quant_transport", "quant_agent_bridge", "quant_research"}


def test_i01_context_reader_and_radar_snapshot_isolation():
    """context_reader is stdlib-only; radar_snapshot has zero bridge/research/network imports."""
    ctx_reader = PACKAGES_DIR / "quant_agent_bridge/src/quant_agent_bridge/context_reader.py"
    cr_top, cr_detailed = _extract_imports(ctx_reader)
    assert cr_top <= STDLIB_TOP_LEVEL, f"context_reader imports non-stdlib: {cr_top - STDLIB_TOP_LEVEL}"
    for level, module, _ in cr_detailed:
        assert level == 0, f"context_reader must not use relative imports: level={level}, module={module}"

    snapshot_py = PACKAGES_DIR / "quant_core/src/quant_core/radar_snapshot.py"
    rs_top, rs_detailed = _extract_imports(snapshot_py)
    assert rs_top <= (STDLIB_TOP_LEVEL | {"quant_core", "quant_transport", "quant_runtime"})
    assert "quant_agent_bridge" not in rs_top
    assert "quant_research" not in rs_top
    for forbidden_net in ("socket", "http", "urllib", "ssl", "subprocess"):
        assert forbidden_net not in rs_top, f"radar_snapshot must not import {forbidden_net}"
    for _, module, names in rs_detailed:
        joined = f"{module or ''}:{','.join(names)}"
        assert "feishu" not in joined and "journal" not in joined and "transport_v3" not in joined


def test_i01_pyproject_distributions_and_no_extra_runtime_deps():
    """Verify the four distribution identities and their runtime dependencies."""
    expected = {
        "quant_transport": ("quant-transport", []),
        "quant_core": ("quant-core", ["quant-transport==1.3.0"]),
        "quant_agent_bridge": ("quant-agent-bridge", ["quant-core==1.3.0", "quant-transport==1.3.0"]),
        "quant_runtime": ("quant-runtime", []),
    }
    for folder, (dist_name, deps) in expected.items():
        data = tomllib.loads((PACKAGES_DIR / folder / "pyproject.toml").read_text(encoding="utf-8"))
        assert data["project"]["name"] == dist_name
        assert data["project"]["version"] == "1.3.0"
        assert data["project"].get("dependencies", []) == deps
        assert import_module(folder).__version__ == "1.3.0"
        command = {"quant_core": "quant", "quant_agent_bridge": "quant-bridge"}.get(folder)
        assert data["project"].get("scripts", {}) == ({command: f"{folder}.cli:main"} if command else {})


def test_i01_quant_core_research_abi_contract():
    """Pin the Base signatures Research consumes without importing Research."""
    from quant_core import (
        collector,
        engine_v1,
        market_context,
        model,
        opportunity_triage,
        portfolio_risk,
        risk_v1,
        strategy_contracts,
        strategy_v1,
    )

    assert collector.WARM_BARS == 32
    assert model.STRATEGY == "B2_TREND_SETUP_V1"
    surfaces = {
        collector.collect: "ledger scope transport origin cache oi_policy warmup_frames",
        model.Bar: "open_ms end_ms open high low close volume source",
        model.Market: "symbol evaluated_ms cutoff_ms source bars context warm",
        engine_v1.base_card: "symbol now receipt extra",
        strategy_v1.setup_candidates: "market tick policy",
        strategy_v1.trigger: "episode market",
        risk_v1.market_plan: "market episode policy frozen_targets",
        market_context.FundingPoint: "symbol event_ms available_ms receipt_ms rate",
        strategy_contracts.StrategyEvaluationInput: (
            "generation_id cycle_ms bar_cutoff_ms symbol evidence_lane source_origin "
            "source_publication_sha256 bars funding oi context prior_card drain_only certified_oi"
        ),
        portfolio_risk.reserve_portfolio_risk_batch: (
            "requests account positions policy open_orders now_ms cluster_map active_reservations reservation_ttl_ms"
        ),
        opportunity_triage.triage_opportunities: "candidates tick_ms now_ms policy positions cluster_map scorecard",
        opportunity_triage.select_cross_horizon_opportunities: (
            "candidates tick_ms now_ms policy positions cluster_map scorecard"
        ),
    }
    for function, parameters in surfaces.items():
        assert tuple(signature(function).parameters) == tuple(parameters.split()), function.__qualname__


def test_i01_frozen_b2_kernels_and_transport_clock_unchanged():
    """Assert frozen B2 kernels, the clock guard, and unaffected source pins."""
    core_src = PACKAGES_DIR / "quant_core/src/quant_core"
    for filename, expected_sha in FROZEN_B2_KERNEL_SHA256.items():
        assert _sha256_file(core_src / filename) == expected_sha, f"Frozen B2 kernel modified: {filename}"

    transport_src = PACKAGES_DIR / "quant_transport/src/quant_transport"
    assert _sha256_file(transport_src / "clock.py") == FROZEN_CLOCK_SHA256

    for filename, expected_sha in FROZEN_CORE_NON_S6_SHA256.items():
        assert _sha256_file(core_src / filename) == expected_sha, f"Frozen RC2 core file modified: {filename}"


def test_quant_s5_uses_canonical_runtime_and_readers():
    plugin = PACKAGES_DIR / "quant_agent_bridge/hermes_assets/plugins/quant-s5/__init__.py"
    source = plugin.read_text(encoding="utf-8")
    assert all(name not in source for name in ("stage8_facade", "s9_gate", "/root/.quant-v080"))


def test_v13_w1_core_source_pins():
    source = PACKAGES_DIR / "quant_core" / "src" / "quant_core"
    for filename, expected_sha in V13_W1_CORE_SHA256.items():
        assert _sha256_file(source / filename) == expected_sha, f"Wave 1 source drift: {filename}"


def test_i01_zero_import_cycles_across_packages():
    packages = ("quant_transport", "quant_runtime", "quant_core", "quant_agent_bridge")
    modules = {
        ".".join(path.relative_to(PACKAGES_DIR / package / "src").with_suffix("").parts).removesuffix(".__init__"):
        path
        for package in packages for path in _iter_pkg_files(package)
    }
    edges = {module: set() for module in modules}
    for module, path in modules.items():
        context = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                dependencies = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                parent_parts = context[:len(context) - node.level + 1] if node.level else []
                if node.module:
                    parent_parts.extend(node.module.split("."))
                parent = ".".join(parent_parts)
                dependencies = [parent, *(f"{parent}.{alias.name}" for alias in node.names)]
            else:
                continue
            assert all(dep.split(".")[0] != "infrastructure" for dep in dependencies), path
            edges[module].update(dep for dep in dependencies if dep in modules and dep != module)

    # Tarjan includes imports inside functions and TYPE_CHECKING blocks.
    indices, low_links = {}, {}
    stack, active, cycles = [], set(), []

    def visit(module):
        indices[module] = low_links[module] = len(indices)
        stack.append(module)
        active.add(module)
        for dependency in sorted(edges[module]):
            if dependency not in indices:
                visit(dependency)
                low_links[module] = min(low_links[module], low_links[dependency])
            elif dependency in active:
                low_links[module] = min(low_links[module], indices[dependency])
        if low_links[module] == indices[module]:
            component = []
            while not component or component[-1] != module:
                entry = stack.pop()
                active.remove(entry)
                component.append(entry)
            if len(component) > 1:
                cycles.append(sorted(component))

    for module in modules:
        if module not in indices:
            visit(module)
    assert not cycles, f"Cyclic import components: {cycles}"


def test_single_head_release_scripts_and_profile():
    paths = (
        REPO_ROOT / "infrastructure/runtime-foundation/build_live_bundle.py",
        REPO_ROOT / "infrastructure/s6-radar/run_radar.py",
        REPO_ROOT / "scripts/qa/generate_release_manifest.py",
    )
    expected = ("run_radar", "radar_approval", "preflight_radar", "cadence_policy", "run_guardian", "bootstrap_daily_use")
    retired = ("run_analysis", "run_feishu_ingress", "horizon_advisory", "check_hermes_rc2", "send_horizon_advisory")
    for path in paths:
        source = path.read_text(encoding="utf-8")
        assert not any(old in source for old in retired), path
        tree = ast.parse(source)
        assignments = {
            target.id: node.value for node in tree.body if isinstance(node, ast.Assign)
            for target in node.targets if isinstance(target, ast.Name)
        }
        assert ast.literal_eval(assignments["RADAR_SCRIPTS"]) == expected, path
        if path == paths[0]:
            assert assignments.keys().isdisjoint({"RADAR", "INGRESS"})
            calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Name) and node.func.id == "git"]
            assert any([arg.value for arg in node.args[:2] if isinstance(arg, ast.Constant)]
                       == ["archive", "HEAD"] for node in calls)
            assert any([arg.value for arg in node.args if isinstance(arg, ast.Constant)]
                       == ["bundle", "create", "HEAD"] for node in calls)
            assert not any(node.args and isinstance(node.args[0], ast.Constant)
                           and node.args[0].value in {"init", "commit"} for node in calls)
        elif path == paths[2]:
            assert ast.literal_eval(assignments["V15_CORE_PROFILE"]) == "V15_CORE_4PKG_SINGLE_HEAD"


def test_advisory_hard_safety_checks_precede_optional_claim_omission():
    path = PACKAGES_DIR / "quant_agent_bridge/src/quant_agent_bridge/advisory_v3.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    verify = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "verify")
    hard_safety = {"_COMMAND_RE", "_SECRET_MARKER", "_OVERRIDE_VETO_RE"}
    hard_check, = [node for node in ast.walk(verify)
                   if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_require"
                   and hard_safety <= {name.id for name in ast.walk(node) if isinstance(name, ast.Name)}]
    omission, = [node for node in ast.walk(verify) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute) and node.func.attr == "append"
                 and isinstance(node.func.value, ast.Name) and node.func.value.id == "omitted_claims"]
    assert hard_check.lineno < omission.lineno
    assert ast.literal_eval(hard_check.args[1]) == "UNSAFE_TEXT"


def test_i04_s6_design_manifests_checksums_and_provenance_annotations():
    """I04: Verify S6 design contract checksums, x-trace/test matrix, and QR-R1/R3 provenance."""
    if not S6_DESIGN_DIR.is_dir():
        pytest.skip("External S6 design directory not mounted in this environment")

    for filename, expected_sha in FROZEN_S6_DESIGN_SHA256.items():
        path = S6_DESIGN_DIR / filename
        assert path.is_file(), f"Missing frozen design artifact: {path}"
        assert _sha256_file(path) == expected_sha, f"Design contract digest drift: {filename}"

    # Verify DESIGN_CHECKPOINT_AND_MANIFEST.md self-digest.
    manifest_path = S6_DESIGN_DIR / "DESIGN_CHECKPOINT_AND_MANIFEST.md"
    manifest_text = manifest_path.read_text(encoding="utf-8")
    match = re.search(r"^manifest_normalized_sha256=([0-9a-f]{64})$", manifest_text, flags=re.MULTILINE)
    assert match is not None
    expected_norm = match.group(1)
    normalized_text = re.sub(
        r"^manifest_normalized_sha256=[0-9a-f]{64}$",
        f"manifest_normalized_sha256={'0' * 64}",
        manifest_text,
        count=1,
        flags=re.MULTILINE,
    )
    assert hashlib.sha256(normalized_text.encode("utf-8")).hexdigest() == expected_norm

    # Verify JSON contract structure, x-trace, x-wave-c-tests, and x-evidence provenance.
    schema = json.loads((S6_DESIGN_DIR / "S6_SCHEMAS_AND_TEST_MATRIX.json").read_text(encoding="utf-8"))
    test_ids = [entry["id"] for entry in schema["x-wave-c-tests"]]
    assert test_ids == [
        "C01", "C02", "C03", "C04", "C05", "C06",
        "F01", "F02", "F03", "F04", "F05",
        "B01", "B02",
        "I01", "I02", "I03", "I04",
    ]
    assert set(schema["x-trace"]) == {"QR3-F01", "QR3-F03", "QR3-F04", "QR1-F01", "QR1-F03", "QR1-F05"}
    assert "sampled" in schema["x-evidence"].lower()
    assert "worker-reported" in schema["x-evidence"].lower()
    assert schema["x-cache"]["live_limits"] == "UNKNOWN"

    # Verify QR-R1/R3 sampled verification & worker-reported chronology preserved across all 5 docs.
    for doc_name in (
        "S6_CACHE_CONTRACT.md",
        "S6_FACTOR_CONTRACT.md",
        "S6_BRIDGE_AND_CARD_UX_SPEC.md",
        "WAVE_C_PARALLEL_EXECUTION_PLAN.md",
        "DESIGN_CHECKPOINT_AND_MANIFEST.md",
    ):
        text = (S6_DESIGN_DIR / doc_name).read_text(encoding="utf-8").lower()
        assert "sampled" in text, f"Missing sampled QR-R1/R3 note in {doc_name}"
        assert "worker-reported" in text or "worker_reported" in text, (
            f"Missing worker-reported QR-R1 chronology note in {doc_name}"
        )
        assert "live_accepted" not in text
