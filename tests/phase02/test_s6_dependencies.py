"""I01 & I04: AST import-graph enforcement, frozen B2 and clock digests, and provenance checks."""

from __future__ import annotations

import ast
import hashlib
from importlib import import_module
import json
import re
import sys
import tomllib
from pathlib import Path

import pytest

from quant_research.baseline_b2 import BaselineB2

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

V11_TRANSPORT_SHA256 = {
    "layer2.py": "881d63c28fe1ac4cc2165af94fde1e3ba41b2b131e3ba22310d645174108c14e",
    "routes.py": "595025eddd65e305fec580b0bc06572f1dae1147a8f81244ef7a9e13e60463a4",
    "budget.py": "57faea11145d7113fa70801a00d12105a729fb5bcdb83f97d04125e1ec3abda3",
    "transport_v3.py": "085be6933bc3ae419124e2ef1db352de0756e99704df52cfd3e3a45430b828e5",
    "scope.py": "4e5ae6a62d9a640c4ddd602bdd250363b4288bfe9405cc42948db383bb1d821e",
}

V11_CORE_SHA256 = {
    "account_context.py": "7688194dc1b5b4674012153e7b9a8180872ef60ee901f092e16f381f924163bc",
    "collector.py": "a25dc615628a21241048c8656b2d30f8a6b05ae030d7fad4cff8f5d140585424",
    "admission.py": "02394be0aa3d0ab1c3cb9b69c8204edc91ca054af43a95a3c5612f9ea0675811",
    "cli.py": "60090455545d530ae8dd3544475da4ff2c9a7f5491f8a1e9e7493af9d6f0f099",
}

V12_CORE_SHA256 = {
    "certified_oi.py": "47861dfefd640a3cd102e696de261ed51dc7e3b6587df957f3723b23aa91ca84",
    "oi_publication.py": "c2f144b9a89d8b1704c68a4f088cda898ae44952cd3ceed434ceef795bfcb33e",
    "strategy_contracts.py": "ed3e7276e6d432986536f72041f117531ce53a7050649c69958dcc1ce11bb786",
    "position_guardian.py": "d003ebd2ed816c2bd3eefa7eeff0c8fbc612b649eaff21c1ea8106a90fde5ffa",
    "portfolio_risk.py": "7f402e8dcf5aeb23cf4b586cf60dfae501c5819c28f8f89b2c2c772f89c92e31",
    "opportunity_triage.py": "50daf13199565cfae7941768be5c16710bb494c7d485adbfc3db00f363ef6465",
    "event_bus.py": "b87fce98ae7c9248951c59c9c783c2b94cd94a81cebca47ec8957134f914d954",
    "factor_registry.py": "97a934c1518a53ede22299e30a1ed1235b92b3b12db632d3444583866a7a5e10",
    "prospective_scorecard.py": "5129f072e8045b01adfbdd3edf4ceee946a9e233659bcb21ea8a6b3a9fc7e852",
    "regime_router.py": "b2fae9df653ddd7c88a728a2c2a56ff32396a8c37bb2450664ce4b17ed751f8b",
    "shadow_strategies.py": "bc6f6164cc4ba80c63caea609a63a44d9cd9e5fbfd565b91575822c49ad7ebd4",
    "strategy_catalog.py": "080d23caae9b9836e12758ccd5c8977510cc3a3e20719da4719f90680ec70209",
    "strategy_runtime.py": "7ea9208d14d1eadb5bb47929b58031d8081e1efef623dd4506e9744b7d5c12b1",
}

V13_W1_CORE_SHA256 = {
    "multi_horizon_strategies.py": "e12dc52f832889ddf963370414b32fc891fe467f7202d720d2d56709a267c35e",
    "plan_manifest.py": "e2e4580497214c472e246ca76f8bfee848b5795fd627a7d7c25544db693860a3",
    "regime_router_v2.py": "6e0f98b57b0075e5d13b8612b0450cd6076bfeb7b3e07250bfe9c481d095d63c",
}

V12_P0_BRIDGE_SHA256 = {
    "event_advisory.py": "a7cb5881840026859b44d4fdc561eb58a01b4d0f9cd6c31858cd0c5364647834",
    "event_llm_gate.py": "c0bdac12ace0222b8979fb40e848a32e3071710fb47f5a15d1bd3eded6c64976",
    "feishu_card.py": "3df0fef70aecd3008cbf096dd621f13c540e44293356f2589849796654f83a23",
    "feishu_interaction.py": "f0c12071bb870f414c7d731d731642b906a259db5ed45102b447c4323c975506",
    "feishu_sender.py": "5b01bc41d44658ef8de137a085bac46431cd0b18e4d2216135436681bbb343ca",
    "manual_journal.py": "909cc32e6cf904ac997a7dbd56792702f1838a14cfb9a1e1bce9facf8c1b42c4",
    "outbox.py": "3e298ec75d64720ede90eb223bb2784ec7987e032002025690aaa7b2469f6ab3",
    "review_reconciliation.py": "6863b3a83f34b06adffd9677c261a712786681abd2e1b45f1f6e00f18e11d1f2",
}
V12_P0_PREFLIGHT_SHA256 = "40d8a6667397c8547b8dbc256e39285e67306468d71995f979e4a55c9581c110"

V13_W2_SOURCE_SHA256 = {
    "packages/quant_core/src/quant_core/collection_planner.py": "b81f06bef8dd4e03e2447b195c8f71afb55c00af24fd398f5213d9ebf3f3555c",
    "packages/quant_core/src/quant_core/radar_runtime.py": "635763c05cfbaf0db38e069e838056d63f7750c6d944cd1a19d24aa5ac9a42bf",
    "packages/quant_core/src/quant_core/radar_snapshot.py": "7fb7e806b5ee954c04ca00760d936f36b4db678e88f5a5107050923a2692cc8c",
    "packages/quant_agent_bridge/src/quant_agent_bridge/advisory_policy.py": "8b9b38ff3fb15a2f16ed7a56e531f8c4298c20fae1466d1d646ff164f6ebd881",
    "packages/quant_research/src/quant_research/attribution_diagnostics.py": "fa50d741700a375e0c8d9800f91e7579cdf88f4e6667768a228b4ebf0dd79b61",
    "packages/quant_research/src/quant_research/multi_horizon_replay.py": "065c5a3bccb5166e1001eebb1e671590a9426eefc8866c10f980977af94f9505",
    "packages/quant_research/src/quant_research/simple_baseline.py": "5d6ba314de2e607eb1bd0e995c3c85cf5041cff844a3ef9ac977ba7eeb44d948",
    "infrastructure/s6-radar/run_radar.py": "680aa27ccca8b70c2f9ad607983c5e5b4a7afdb3b9ddc455224e52f03ddf7d4c",
    "infrastructure/s6-radar/horizon_advisory.py": "f2b9eeaa7b3c55317c7da53116286ec7d015ab255ee2bf8b8e9a4c6160dccaab",
    "infrastructure/s6-radar/bootstrap_daily_use.py": "b3cd86671ae2c1ecf27c8073955017b5b6b4ce1b397bc578f2435a839c0ccafc",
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


def test_i01_ast_dependency_allowlist_all_four_packages():
    """Enforce x-dependency-allowlist across every runtime module in all 4 distributions."""
    allowlists = {
        "quant_transport": STDLIB_TOP_LEVEL | {"quant_transport"},
        "quant_core": STDLIB_TOP_LEVEL | {"quant_core", "quant_transport"},
        "quant_agent_bridge": STDLIB_TOP_LEVEL | {"quant_agent_bridge", "quant_core", "quant_transport"},
        "quant_research": STDLIB_TOP_LEVEL | {"quant_research", "quant_core"},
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
    assert rs_top <= (STDLIB_TOP_LEVEL | {"quant_core", "quant_transport"})
    assert "quant_agent_bridge" not in rs_top
    assert "quant_research" not in rs_top
    for forbidden_net in ("socket", "http", "urllib", "ssl", "subprocess"):
        assert forbidden_net not in rs_top, f"radar_snapshot must not import {forbidden_net}"
    for _, module, names in rs_detailed:
        joined = f"{module or ''}:{','.join(names)}"
        assert "feishu" not in joined and "journal" not in joined and "transport_v3" not in joined


def test_i01_pyproject_four_distributions_and_no_extra_runtime_deps():
    """Verify exact 4-distribution metadata and zero added third-party runtime dependencies."""
    expected = {
        "quant_transport": ("quant-transport", []),
        "quant_core": ("quant-core", ["quant-transport==1.3.0"]),
        "quant_agent_bridge": ("quant-agent-bridge", ["quant-core==1.3.0", "quant-transport==1.3.0"]),
        "quant_research": ("quant-research", ["quant-core==1.3.0"]),
    }
    for folder, (dist_name, deps) in expected.items():
        data = tomllib.loads((PACKAGES_DIR / folder / "pyproject.toml").read_text(encoding="utf-8"))
        assert data["project"]["name"] == dist_name
        assert data["project"]["version"] == "1.3.0"
        assert data["project"].get("dependencies", []) == deps
        assert import_module(folder).__version__ == "1.3.0"
        command = {"quant_core": "quant", "quant_agent_bridge": "quant-bridge",
                   "quant_research": "quant-research"}.get(folder)
        assert data["project"].get("scripts", {}) == ({command: f"{folder}.cli:main"} if command else {})


def test_i01_frozen_b2_kernels_and_transport_clock_unchanged():
    """Assert frozen B2 kernels, the clock guard, and unaffected source pins."""
    core_src = PACKAGES_DIR / "quant_core/src/quant_core"
    baseline_hashes = dict(BaselineB2().spec.parameters["frozen_kernel_sha256"])
    assert baseline_hashes == FROZEN_B2_KERNEL_SHA256
    for filename, expected_sha in FROZEN_B2_KERNEL_SHA256.items():
        assert _sha256_file(core_src / filename) == expected_sha, f"Frozen B2 kernel modified: {filename}"

    transport_src = PACKAGES_DIR / "quant_transport/src/quant_transport"
    assert _sha256_file(transport_src / "clock.py") == FROZEN_CLOCK_SHA256

    for filename, expected_sha in FROZEN_CORE_NON_S6_SHA256.items():
        assert _sha256_file(core_src / filename) == expected_sha, f"Frozen RC2 core file modified: {filename}"
    plugin = PACKAGES_DIR / "quant_agent_bridge/hermes_assets/plugins/quant-s5/__init__.py"
    assert _sha256_file(plugin) == "74263e758920937277be7e3b69b7119024492948d58b27c6f830dbb9321f19ef"


def test_reviewed_v11_source_pins():
    for package, pins in (("quant_transport", V11_TRANSPORT_SHA256), ("quant_core", V11_CORE_SHA256)):
        source = PACKAGES_DIR / package / "src" / package
        for filename, expected_sha in pins.items():
            assert _sha256_file(source / filename) == expected_sha, f"Reviewed v1.1 source drift: {package}/{filename}"


def test_reviewed_v12_source_pins():
    source = PACKAGES_DIR / "quant_core" / "src" / "quant_core"
    for filename, expected_sha in V12_CORE_SHA256.items():
        assert _sha256_file(source / filename) == expected_sha, f"Reviewed v1.2 source drift: {filename}"
    bridge = PACKAGES_DIR / "quant_agent_bridge" / "src" / "quant_agent_bridge"
    for filename, expected_sha in V12_P0_BRIDGE_SHA256.items():
        assert _sha256_file(bridge / filename) == expected_sha, f"Reviewed v1.2 P0 source drift: {filename}"
    preflight = REPO_ROOT / "infrastructure/s6-radar/preflight_radar.py"
    assert _sha256_file(preflight) == V12_P0_PREFLIGHT_SHA256


def test_v13_w1_core_source_pins():
    source = PACKAGES_DIR / "quant_core" / "src" / "quant_core"
    for filename, expected_sha in V13_W1_CORE_SHA256.items():
        assert _sha256_file(source / filename) == expected_sha, f"Wave 1 source drift: {filename}"


def test_v13_w2_source_pins():
    for path, expected_sha in V13_W2_SOURCE_SHA256.items():
        assert _sha256_file(REPO_ROOT / path) == expected_sha, f"Wave 2 source drift: {path}"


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
