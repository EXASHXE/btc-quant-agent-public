"""Build the WSL production-compatible release from the two deployed source pins."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib

REPO = Path(__file__).resolve().parents[2]
RADAR = "07fdf0fb0b334762e757d3accc0504db624da1de"
INGRESS = "a72cd7ce69410b889c0995639a9bbd55906f53cc"
APP = "infrastructure/runtime-foundation"
S6 = "infrastructure/s6-radar"
RELAY = "infrastructure/feishu-relay"
PACKAGES = ("quant_transport", "quant_core", "quant_agent_bridge", "quant_research", "quant_runtime")
RADAR_SCRIPTS = ("run_radar", "preflight_radar", "cadence_policy", "run_analysis",
                 "run_guardian", "run_feishu_ingress", "bootstrap_daily_use", "horizon_advisory")
RELAY_SCRIPTS = ("run_feishu_unified_ingress", "run_feishu_production_gateway", "run_feishu_long_connection")


def git(*args, cwd=REPO):
    return subprocess.check_output(["git", *args], cwd=cwd)


def extract(destination, source, *paths):
    with tarfile.open(fileobj=io.BytesIO(git("archive", source, *paths))) as archive:
        archive.extractall(destination, filter="data")


def read(source, path):
    return git("show", f"{source}:{path}").decode()


def replace(text, old, new):
    if text.count(old) != 1:
        raise ValueError("Pinned source transformation did not match exactly once")
    return text.replace(old, new)


def radar_source(root, engineering):
    target = root / S6 / "run_radar.py"
    live = target.read_text()
    paths = read(engineering, f"{S6}/run_radar.py")
    live = live[:live.index("APPROVAL = Path(")] + paths[paths.index("def _resolve_runtime_defaults("):
        paths.index("STAGE = ")] + live[live.index("STAGE = "):]
    start = paths.index('\nif os.environ.get("QUANT_RUNTIME_CONFIG"):', paths.index("\nRELEASE_MANIFEST = "))
    anchor = 'RELEASE_MANIFEST = APPROVAL.with_name("RELEASE_MANIFEST.json")'
    live = replace(live, anchor, anchor + paths[start:paths.index("\nRECURRING_KEYS = ", start)])
    live = replace(live, 'Path(sysconfig.get_path("purelib"))', 'Path(sysconfig.get_path("purelib")).resolve()')
    for old, new in (
        ('    pins = {"config_sha256": state_dir / "config.json", "feishu_config_sha256": state_dir / "feishu.json",',
         '    from quant_core.radar_runtime import radar_feishu_config\n\n'
         '    pins = {"config_sha256": state_dir / "config.json", "feishu_config_sha256": radar_feishu_config(state_dir),'),
        ('FeishuConfig.load(state_dir / "feishu.json",', 'FeishuConfig.load(radar_feishu_config(state_dir),'),
        ('    target = FeishuConfig.load(activation.state / "feishu.json",',
         '    from quant_core.radar_runtime import radar_feishu_config\n\n'
         '    target = FeishuConfig.load(radar_feishu_config(activation.state),'),
    ):
        live = replace(live, old, new)
    target.write_text(live)
    preflight = root / S6 / "preflight_radar.py"
    content = preflight.read_text().replace('Path("/root/.quant-v080-venv")', "run_radar.BIN.parent")
    preflight.write_text(replace(content,
        'release_manifest_path = release_manifest_path or approval_path.with_name("RELEASE_MANIFEST.json")',
        '''release_manifest_path = release_manifest_path or (
        run_radar.RELEASE_MANIFEST if approval_path == run_radar.RECURRING_APPROVAL
        else approval_path.with_name("RELEASE_MANIFEST.json")
    )'''))


def hermes_bindings(bundle):
    base = "packages/quant_agent_bridge/hermes_assets/plugins/quant-s5/__init__.py"
    radar = "packages/quant_core/src/quant_core/radar_runtime.py"
    plugin = read(RADAR, base)
    for old, new in (
        ('Path("/etc/quant-s6-radar/RELEASE_MANIFEST.json")', 'Path(os.environ["QUANT_HERMES_MANIFEST"])'),
        ('Path("/root/.quant-v080-venv/lib/python3.12/site-packages")',
         'Path(os.environ["QUANT_HERMES_SITE"]).resolve()'),
        ('Path("/root/.quant-v080")', 'Path(os.environ["QUANT_HERMES_OPERATOR"])'),
    ):
        plugin = replace(plugin, old, new)
    core = read(RADAR, radar).replace("from pathlib import Path", "import os\nfrom pathlib import Path")
    core = replace(core, '    return operator_state.with_name(operator_state.name + "-radar-v2")',
        '''    if operator_state == Path(os.environ["QUANT_HERMES_OPERATOR"]):
        return Path(os.environ["QUANT_HERMES_RADAR"])
    return operator_state.with_name(operator_state.name + "-radar-v2")''')
    integration = bundle / "hermes"
    integration.mkdir()
    (integration / "quant-s5.py").write_text(plugin)
    (integration / "radar_runtime.py").write_text(core)


def build(bundle, engineering, builder):
    sys.path.insert(0, str(REPO / "scripts/qa"))
    from generate_release_manifest import canonical_json, verify_wheel, wheel_sha256sums

    bundle.mkdir()
    app = bundle / "app"
    wheels = bundle / "wheels"
    wheels.mkdir()
    with tempfile.TemporaryDirectory(prefix="quant-source-") as directory:
        source = Path(directory)
        radar = source / "radar"
        ingress = source / "ingress"
        radar.mkdir()
        ingress.mkdir()
        extract(radar, RADAR, *(f"packages/{name}" for name in PACKAGES[:-1]),
                *(f"{S6}/{name}.py" for name in RADAR_SCRIPTS))
        extract(radar, engineering, "packages/quant_runtime")
        extract(ingress, INGRESS, *(f"packages/{name}/src" for name in PACKAGES if name != "quant_research"),
                *(f"{RELAY}/{name}.py" for name in RELAY_SCRIPTS))
        radar_source(radar, engineering)
        for base in (radar, ingress):
            root = "packages/quant_core/src/quant_core/radar_runtime.py"
            (base / root).write_text(read(engineering, root))
            for lineage_path in ("packages/quant_core/src/quant_core/admission.py",
                                 "packages/quant_transport/src/quant_transport/budget.py"):
                if read(RADAR, lineage_path) != read(INGRESS, lineage_path):
                    raise ValueError("Production lineage source pins diverged")
                (base / lineage_path).write_text(read(engineering, lineage_path))
            # Both installed CLI entrypoints must inherit the runtime binding,
            # without importing the candidate's unrelated business changes.
            cli_path = "packages/quant_core/src/quant_core/cli.py"
            cli = base / cli_path
            text = cli.read_text()
            source_cli = read(engineering, cli_path)
            start, end = "def state_path(state=None):", "\n\ndef private_state("
            old_state = text[text.index(start):text.index(end, text.index(start))]
            new_state = source_cli[source_cli.index(start):source_cli.index(end, source_cli.index(start))]
            cli.write_text(replace(text, old_state, new_state))
            sender = base / "packages/quant_agent_bridge/src/quant_agent_bridge/feishu_sender.py"
            old = sender.read_text()
            sender.write_text(replace(replace(old,
                "from quant_core.radar_runtime import radar_state_path",
                "from quant_core.radar_runtime import radar_feishu_config, radar_state_path"),
                'else facade.state / "feishu.json" if facade else None',
                'else radar_feishu_config(facade.state) if facade else None'))
        ingress_runtime = ingress / "packages/quant_runtime/src/quant_runtime/paths.py"
        ingress_runtime.write_text(read(engineering, "packages/quant_runtime/src/quant_runtime/paths.py"))
        provenance = {"radar_base": RADAR, "ingress_base": INGRESS, "engineering_head": engineering,
                      "production_card_update": "unchanged, disabled by deployed configuration"}
        (source / "PROVENANCE.json").write_bytes(canonical_json(provenance))
        # Commit the actual composite source and retain an archive of that commit.
        git("init", "--quiet", cwd=source)
        git("add", "--all", cwd=source)
        git("-c", "user.name=QUANT release builder", "-c", "user.email=quant@localhost",
            "commit", "-qm", "Standard runtime with production feature parity", cwd=source)
        head = git("rev-parse", "HEAD", cwd=source).decode().strip()
        git("bundle", "create", str(bundle / "source.gitbundle"), "HEAD", cwd=source)
        subprocess.run([builder, "-m", "pip", "wheel", "--disable-pip-version-check", "--no-index",
                        "--no-build-isolation", "--no-deps", "--wheel-dir", wheels,
                        *(radar / f"packages/{name}" for name in PACKAGES)], check=True)
        venv = source / ".verify"
        subprocess.run([sys.executable, "-m", "venv", venv], check=True)
        subprocess.run([venv / "bin/python", "-m", "pip", "install", "--disable-pip-version-check",
                        "--no-index", "--no-compile", *sorted(wheels.glob("*.whl"))], check=True)
        site, = (venv / "lib").glob("python*/site-packages")
        info, payload = {}, {}
        for name in PACKAGES:
            root = radar / "packages" / name
            src = root / "src"
            entries = {p.relative_to(src).as_posix(): p.read_bytes()
                       for p in (src / name).rglob("*") if p.is_file()}
            project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
            wheel, = wheels.glob(f"{name}-*.whl")
            info[wheel.name], _ = verify_wheel(wheel, name, entries, project, site, venv, version=project["version"])
            payload.update(info[wheel.name]["payload_sha256"])

        installed_radar = app / "radar"
        installed_radar.mkdir(parents=True)
        shutil.copytree(ingress / RELAY, app / "ingress")
        for name in PACKAGES:
            if name != "quant_research":
                shutil.copytree(ingress / "packages" / name / "src" / name, app / "ingress" / name)
        assets = {}
        for name in RADAR_SCRIPTS:
            path = f"{S6}/{name}.py"
            raw = (radar / path).read_bytes()
            (installed_radar / f"{name}.py").write_bytes(raw)
            assets[path] = hashlib.sha256(raw).hexdigest()
        manifest = {"schema": "QUANT_S5_UNIFIED_RELEASE_V1", "release_profile": "V13_MULTI_HORIZON_ADVISORY",
                    "release_version": "1.3.0", "distribution_set_version": 2,
                    "head": head, "tree": git("rev-parse", "HEAD^{tree}", cwd=source).decode().strip(),
                    "provenance": provenance, "trade": "DISABLED", "s9": "DEFAULT_OFF", "holdout": "LOCKED",
                    "managed_assets": assets, "python_payloads": payload, "wheels": info,
                    "wheel_sha256sums_sha256": hashlib.sha256(wheel_sha256sums(info)).hexdigest()}
        (installed_radar / "RELEASE_MANIFEST.json").write_bytes(canonical_json(manifest))
        (bundle / "WHEEL_SHA256SUMS").write_bytes(wheel_sha256sums(info))
    hermes_bindings(bundle)
    shutil.copytree(REPO / APP / "systemd/standard", bundle / "units")
    (bundle / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(bundle)}\n"
        for p in sorted(bundle.rglob("*")) if p.is_file()
    ))
    print(f"Composite source {head}; engineering {engineering}; local bundle {bundle}")


def main():
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("bundle", type=Path)
    options.add_argument("--builder", type=Path, required=True)
    args = options.parse_args()
    engineering = git("rev-parse", "HEAD").decode().strip()
    if not re.fullmatch("[a-f0-9]{40}", engineering) or git("status", "--porcelain"):
        options.error("Commit the exact engineering sources before building")
    build(args.bundle.resolve(), engineering, args.builder.absolute())


if __name__ == "__main__":
    main()
