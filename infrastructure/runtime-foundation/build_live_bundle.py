"""Build and verify one committed QUANT release offline."""

import argparse
import hashlib
import io
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
APP = "infrastructure/runtime-foundation"
S6 = "infrastructure/s6-radar"
RELAY = "infrastructure/feishu-relay"
PACKAGES = ("quant_transport", "quant_core", "quant_agent_bridge", "quant_research", "quant_runtime")
RADAR_SCRIPTS = ("run_radar", "radar_approval", "preflight_radar", "cadence_policy", "run_guardian", "bootstrap_daily_use")
PLUGIN = "packages/quant_agent_bridge/hermes_assets/plugins/quant-s5/__init__.py"
VERSION = "1.3.0"


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=REPO)


def hermes_bindings(bundle, source):
    plugin = (source / PLUGIN).read_text(encoding="utf-8")
    bindings = {
        'Path("/etc/quant-s6-radar/RELEASE_MANIFEST.json")': 'Path(os.environ["QUANT_HERMES_MANIFEST"])',
        'Path("/root/.quant-v080-venv/lib/python3.12/site-packages")': 'Path(os.environ["QUANT_HERMES_SITE"]).resolve()',
        'Path("/root/.quant-v080")': 'Path(os.environ["QUANT_HERMES_OPERATOR"])',
    }
    for original, binding in bindings.items():
        if original not in plugin:
            raise ValueError("The frozen Hermes plugin's runtime binding changed")
        plugin = plugin.replace(original, binding)
    integration = bundle / "hermes"
    integration.mkdir()
    (integration / "quant-s5.py").write_text(plugin, encoding="utf-8")
    (integration / "radar_runtime.py").write_text(
        '"""Local radar path binding for the Hermes plugin interpreter."""\n\n'
        'import os\nfrom pathlib import Path\n\n\n'
        'def radar_state_path(operator_state):\n'
        '    operator_state = Path(operator_state)\n'
        '    if operator_state == Path(os.environ["QUANT_HERMES_OPERATOR"]):\n'
        '        return Path(os.environ["QUANT_HERMES_RADAR"])\n'
        '    return operator_state.with_name(operator_state.name + "-radar-v2")\n',
        encoding="utf-8",
    )


def build(bundle, engineering, builder):
    head = git("rev-parse", "HEAD").decode().strip()
    if engineering != head:
        raise ValueError("Engineering commit must be HEAD")
    tree = git("rev-parse", "HEAD^{tree}").decode().strip()
    source_paths = (APP, S6, RELAY, "scripts/qa", *(f"packages/{name}" for name in PACKAGES))
    raw = git("archive", "HEAD", *source_paths)
    bundle.mkdir()
    with tempfile.TemporaryDirectory(prefix="quant-release-") as directory:
        source = Path(directory)
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            archive.extractall(source, filter="data")
        git("bundle", "create", str(bundle / "source.gitbundle"), "HEAD")
        if git("bundle", "list-heads", str(bundle / "source.gitbundle")).decode().splitlines() != [f"{head} HEAD"]:
            raise ValueError("Source bundle does not match the archived commit")
        sys.path.insert(0, str(source / "scripts/qa"))
        try:
            from generate_release_manifest import (
                canonical_json,
                single_head_manifest,
                verify_wheel,
                wheel_sha256sums,
            )
        finally:
            sys.path.pop(0)

        wheels = bundle / "wheels"
        wheels.mkdir()
        package_roots = {name: source / "packages" / name for name in PACKAGES}
        subprocess.run(
            [builder, "-m", "pip", "wheel", "--disable-pip-version-check", "--no-index", "--no-build-isolation",
             "--no-deps", "--wheel-dir", wheels, *package_roots.values()], check=True,
        )
        venv = source / ".verify"
        subprocess.run([sys.executable, "-m", "venv", venv], check=True)
        subprocess.run(
            [venv / "bin/python", "-m", "pip", "install", "--disable-pip-version-check", "--no-index",
             "--no-compile", *sorted(wheels.glob("*.whl"))], check=True,
        )
        site, = (venv / "lib").glob("python*/site-packages")
        info, payload = {}, {}
        for name, root in package_roots.items():
            src = root / "src"
            entries = {p.relative_to(src).as_posix(): p.read_bytes()
                       for p in (src / name).rglob("*") if p.is_file()}
            project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
            wheel = wheels / f"{name}-{VERSION}-py3-none-any.whl"
            info[wheel.name], _ = verify_wheel(wheel, name, entries, project, site, venv, version=VERSION)
            payload.update(info[wheel.name]["payload_sha256"])

        app = bundle / "app"
        installed_radar = app / "radar"
        installed_radar.mkdir(parents=True)
        shutil.copytree(source / RELAY, app / "ingress")
        for name, root in package_roots.items():
            if name != "quant_research":
                shutil.copytree(root / "src" / name, app / "ingress" / name)
        assets = {}
        for name in RADAR_SCRIPTS:
            relative = f"{S6}/{name}.py"
            data = (source / relative).read_bytes()
            (installed_radar / f"{name}.py").write_bytes(data)
            assets[relative] = hashlib.sha256(data).hexdigest()
        sums = wheel_sha256sums(info)
        manifest = single_head_manifest(head, tree, assets, info, payload)
        (installed_radar / "RELEASE_MANIFEST.json").write_bytes(canonical_json(manifest))
        (bundle / "WHEEL_SHA256SUMS").write_bytes(sums)
        hermes_bindings(bundle, source)
        shutil.copytree(source / APP / "systemd/standard", bundle / "units")
    (bundle / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(bundle).as_posix()}\n"
        for p in sorted(bundle.rglob("*")) if p.is_file()
    ), encoding="utf-8")
    print(f"Source {head} verified in {bundle}")


def main():
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("bundle", type=Path)
    options.add_argument("--builder", type=Path, required=True)
    args = options.parse_args()
    engineering = git("rev-parse", "HEAD").decode().strip()
    if git("status", "--porcelain"):
        options.error("Commit the exact engineering sources before building")
    build(args.bundle.resolve(), engineering, args.builder.absolute())


if __name__ == "__main__":
    main()
