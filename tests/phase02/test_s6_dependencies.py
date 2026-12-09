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
    "admission.py": "f5cb8e8ea7131ebd020ff3d80ea51cbc70ba1c6f346fdfc6504e81001170d6df",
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
    "strategy_runtime.py": "83deb0c6047dc5ffd8bd8ff15897f666a4d7d472941f55ffdb14904ba102fb33",
}

V13_W1_CORE_SHA256 = {
    "multi_horizon_strategies.py": "e12dc52f832889ddf963370414b32fc891fe467f7202d720d2d56709a267c35e",
    "plan_manifest.py": "79bd3cb2d969f4e4eaf85241658c253eae872e305aa3845f96661d3872a1766f",
    "regime_router_v2.py": "6e0f98b57b0075e5d13b8612b0450cd6076bfeb7b3e07250bfe9c481d095d63c",
}

V12_P0_BRIDGE_SHA256 = {
    "event_advisory.py": "622ab04e7ad269f5d89f3f3fdadca21e59853dd76afb3afa5222c50eb3ac3569",
    "event_llm_gate.py": "309ae21f7d71d55834ca067b612aed6aff43f7995b34eb277668e27cecadcd36",
    "feishu_card.py": "717bfe5c3d4c0c49b1cd0a34f2678e1bab009f1caba42ef9d0f858261bc803f2",
    "feishu_interaction.py": "28b9e9c5cb2f58882da5632ce965822d2b58ed8bae1c16da93653f8fb4ef8247",
    "feishu_sender.py": "6e7294624edb3cb0e7dd21d05425fc7f832c0cf270bbbc41910b5ce5c0bf73b7",
    "manual_journal.py": "c262ab4790667de1afad3b8b5c15e7b90472684e98d0898129fc564823c7c2d5",
    "outbox.py": "b7ddba772689ffa401fbf192b024a733c87d7fc70b5fb15a30305492e8636612",
    "review_reconciliation.py": "6863b3a83f34b06adffd9677c261a712786681abd2e1b45f1f6e00f18e11d1f2",
}
# CLIENT-05 revises the Guardian renderer in this previously pinned Bridge module.
V152_CLIENT05_FEISHU_CARD_SHA256 = "ef2a94474b238570093a24e37d2efbe3859ee241ec25650e60eb298b31c32a33"
# CLIENT06C release overrides for the four intentionally revised Bridge files.
CLIENT06C_BRIDGE_SHA256 = {
    "event_advisory.py": "b72f86a6f319f8a32cb80ebbd91075d1ccea1c60c22b086c3b4f6cd428fa5214",
    "event_llm_gate.py": "aeae49a8905ed13d391200877fee828cdc59d08c7ee98c95e0580eac9126ca2b",
    "feishu_card.py": "f29767c059c987bb664052c85dabaaa4c013ee54ebe06751cb21afc9bd4c1342",
    "feishu_sender.py": "a635db71de2b1084ae5940b8363d1c3936e0e74cabf04cf1f24e8036dc4dc9ff",
}
# CLIENT07 source hashes for the revised Bridge paths. Historical release hashes stay pinned.
CLIENT07_BRIDGE_SHA256 = {
    "event_llm_gate.py": "05505100191e65ac3bbf3baf0a6586fd5da6fe09ac14eee97d7d1ea9b5716063",
    "feishu_interaction.py": "316c6bca9a3a9829510c9ff4bba7edbde37a0ac01ba8720a1d049a9b86c7bf0d",
    "feishu_sender.py": "a91e9edf1709825beab5e06578188780dd412aa5741a8993e10dfabf47504a4c",
    "outbox.py": "8402ed9668bf27f551d1b73ed996e0257bac13a9e9dbc79fe1887924eaa4b5fa",
    "opportunity_watchlist.py": "eb7563c80195e935ace186da6959c994385b2e0a799c0326c4548a1c3b9c57a3",
}
# V6 integrated terminal (CLIENT-07B..10) additive overrides. Historical release hashes stay pinned.
V15_V6_CLIENT07B_10_BRIDGE_SHA256 = {
    "feishu_sender.py": "25015772f25fdb41362ec355c9d207743a641d994d09072d03ab728a4109c512",
    "opportunity_watchlist.py": "7ef2439695317056dbe45d26e746f2d5bc938e19fd5a71ff4cd64f7d81de0e18",
}
# V6 runtime-closure (PKG-V15-V6-RUNTIME-CLOSURE-20261207) additive overrides.
V15_V6_RUNTIME_CLOSURE_BRIDGE_SHA256 = {
    "feishu_sender.py": "2dc503e327e9de89ad7f9c5bcd21514f78781e6adad83341618ca71c4adc27ff",
    "outbox.py": "ffffe5264a99f2d5acd66d947475da151000aa48950b4757466fb4da6f8fbd54",
}
V15_V6_CLIENT07B_10_SOURCE_SHA256 = {
    "infrastructure/s6-radar/run_radar.py": "11f7451de2ba5c91844301b98b4f6dedb0d49142c54262cdb44113bdc5567a7c",
}
V12_P0_PREFLIGHT_SHA256 = "40d8a6667397c8547b8dbc256e39285e67306468d71995f979e4a55c9581c110"

V13_W2_SOURCE_SHA256 = {
    "packages/quant_core/src/quant_core/collection_planner.py": "b81f06bef8dd4e03e2447b195c8f71afb55c00af24fd398f5213d9ebf3f3555c",
    "packages/quant_core/src/quant_core/radar_runtime.py": "635763c05cfbaf0db38e069e838056d63f7750c6d944cd1a19d24aa5ac9a42bf",
    "packages/quant_core/src/quant_core/radar_snapshot.py": "f0c5529279fee56e8ee8b3af572a779baf14e734cbaacf0727f25c49e3d5384a",
    "packages/quant_agent_bridge/src/quant_agent_bridge/advisory_policy.py": "8b9b38ff3fb15a2f16ed7a56e531f8c4298c20fae1466d1d646ff164f6ebd881",
    "packages/quant_research/src/quant_research/attribution_diagnostics.py": "0c3617e2ed574fe97365e58fafa54f6b458c4dba40fe10ad138919e10defa1d1",
    "packages/quant_research/src/quant_research/multi_horizon_replay.py": "5ab61731fc29f097e7d5c8ba5e102877fe155de18551905e7bbe256aca8d690f",
    "packages/quant_research/src/quant_research/simple_baseline.py": "5d6ba314de2e607eb1bd0e995c3c85cf5041cff844a3ef9ac977ba7eeb44d948",
    "infrastructure/s6-radar/run_radar.py": "870fa73452e542951452f74c9702af0362ff03eef5931d73ec4cad01b15be249",
    "infrastructure/s6-radar/horizon_advisory.py": "35af7664c4d79c1a6e1b8ae26a987be5d223e762bd4c72c5f55f6725469bdfa1",
    "infrastructure/s6-radar/bootstrap_daily_use.py": "77774789d6863348c12a8f9a83a25394830eefc038b353871ff076c69e97d894",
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
    """Enforce the dependency allowlist across all five distributions."""
    allowlists = {
        "quant_transport": STDLIB_TOP_LEVEL | {"quant_transport"},
        "quant_core": STDLIB_TOP_LEVEL | {"quant_core", "quant_transport"},
        "quant_agent_bridge": STDLIB_TOP_LEVEL | {"quant_agent_bridge", "quant_core", "quant_transport"},
        "quant_research": STDLIB_TOP_LEVEL | {"quant_research", "quant_core"},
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
    assert rs_top <= (STDLIB_TOP_LEVEL | {"quant_core", "quant_transport"})
    assert "quant_agent_bridge" not in rs_top
    assert "quant_research" not in rs_top
    for forbidden_net in ("socket", "http", "urllib", "ssl", "subprocess"):
        assert forbidden_net not in rs_top, f"radar_snapshot must not import {forbidden_net}"
    for _, module, names in rs_detailed:
        joined = f"{module or ''}:{','.join(names)}"
        assert "feishu" not in joined and "journal" not in joined and "transport_v3" not in joined


def test_i01_pyproject_distributions_and_no_extra_runtime_deps():
    """Verify the five distribution identities and their runtime dependencies."""
    expected = {
        "quant_transport": ("quant-transport", []),
        "quant_core": ("quant-core", ["quant-transport==1.3.0"]),
        "quant_agent_bridge": ("quant-agent-bridge", ["quant-core==1.3.0", "quant-transport==1.3.0"]),
        "quant_research": ("quant-research", ["quant-core==1.3.0"]),
        "quant_runtime": ("quant-runtime", []),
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
    current_bridge_pins = (
        V12_P0_BRIDGE_SHA256 | {"feishu_card.py": V152_CLIENT05_FEISHU_CARD_SHA256} | CLIENT06C_BRIDGE_SHA256
        | CLIENT07_BRIDGE_SHA256 | V15_V6_CLIENT07B_10_BRIDGE_SHA256 | V15_V6_RUNTIME_CLOSURE_BRIDGE_SHA256
    )
    for filename, expected_sha in current_bridge_pins.items():
        assert _sha256_file(bridge / filename) == expected_sha, f"Reviewed Bridge source drift: {filename}"
    preflight = REPO_ROOT / "infrastructure/s6-radar/preflight_radar.py"
    assert _sha256_file(preflight) == V12_P0_PREFLIGHT_SHA256


def test_v13_w1_core_source_pins():
    source = PACKAGES_DIR / "quant_core" / "src" / "quant_core"
    for filename, expected_sha in V13_W1_CORE_SHA256.items():
        assert _sha256_file(source / filename) == expected_sha, f"Wave 1 source drift: {filename}"


def test_v13_w2_source_pins():
    current_w2_pins = V13_W2_SOURCE_SHA256 | V15_V6_CLIENT07B_10_SOURCE_SHA256
    for path, expected_sha in current_w2_pins.items():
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
