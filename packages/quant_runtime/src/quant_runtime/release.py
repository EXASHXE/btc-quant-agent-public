"""Stage code only. Never copy, migrate or restore application databases."""

import hashlib
import os
import re
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

from .layout import UNITS, Layout, OpsError, directory, regular, write
from .paths import _PROTECTED, _crosses, _open_directory

INFRA = Path("infrastructure/infra20")
PROJECTS = (
    "packages/quant_runtime",
    "packages/quant_transport",
    "packages/quant_core",
    "apps/quant_api",
)
PROBE = """
import sys
sys.path[:0] = sys.argv[1:]
import quant_runtime, quant_transport, quant_core, quant_core.cli
versions = {m.__version__ for m in (quant_runtime, quant_transport, quant_core)}
if len(versions) != 1 or sys.version_info < (3, 12):
    sys.exit(1)
"""


def repository() -> Path:
    source = Path(__file__).resolve().parents[4]
    return source if (source / INFRA).is_dir() else Path.cwd()


def check_core(release: Path, python: str) -> bool:
    paths = [str(release / p / "src") for p in PROJECTS[:-1]]
    try:
        result = subprocess.run(
            [python, "-I", "-S", "-B", "-c", PROBE, *paths],
            env={},
            capture_output=True,
            timeout=20,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _files(profile: str) -> tuple[list[str], list[str]]:
    projects = list(PROJECTS)
    if profile == "dev":
        projects.append("packages/quant_research")
    trees = [f"{p}/src/{Path(p).name}" for p in projects]
    files = [f"{p}/pyproject.toml" for p in projects]
    files += [
        str(INFRA / name)
        for name in (
            *UNITS,
            "preflight_vps_deploy.py",
            "quant-ops.sh",
            "env.example/api.env.example",
            "env.example/pilot.env.example",
            "env.example/exchange.env.example",
        )
    ]
    return trees, files


def _allowed(path: Path) -> bool:
    return not _crosses(path, _PROTECTED - {"quant_research"}) and not any(
        part.startswith(".") or part == "__pycache__" for part in path.parts
    )


def _local(source: Path, trees: list[str], files: list[str]) -> Iterator[tuple[Path, bytes]]:
    for name in files:
        file = source / name
        with _open_directory(file.parent, missing_ok=True):
            pass
        if regular(file):
            yield Path(name), file.read_bytes()
    for tree in trees:
        base = source / tree
        with _open_directory(base.parent, missing_ok=True):
            pass
        if base.is_symlink():
            raise OpsError("UNSAFE_SOURCE")
        for parent, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if _allowed(Path(d)))
            for name in sorted(names):
                path = Path(parent) / name
                rel = path.relative_to(source)
                if name.endswith((".py", ".py.in")) and _allowed(rel) and regular(path):
                    yield rel, path.read_bytes()


def _archive(
    repo: Path, sha: str, trees: list[str], files: list[str]
) -> Iterator[tuple[Path, bytes]]:
    # Read selected tracked blobs, never extract links or arbitrary archive paths.
    with tempfile.TemporaryFile() as output:
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "archive",
                "--format=tar",
                sha,
                "--",
                *trees,
                *(f for f in files if f.endswith("toml")),
                str(INFRA),
            ],
            stdout=output,
            stderr=subprocess.PIPE,
            check=True,
            timeout=30,
        )
        output.seek(0)
        with tarfile.open(fileobj=output) as archive:
            for member in archive:
                rel = Path(member.name)
                if not member.isfile() or rel.is_absolute() or ".." in rel.parts:
                    continue
                if member.name in files or (
                    member.name.endswith((".py", ".py.in"))
                    and _allowed(rel)
                    and any(rel.is_relative_to(t) for t in trees)
                ):
                    with archive.extractfile(member) as stream:
                        yield rel, stream.read()


def resolve_target(target: str) -> tuple[Path, str]:
    if re.fullmatch("[0-9a-fA-F]{7,40}", target):
        repo = repository()
        if not (repo / ".git").exists():
            repo = Path.cwd()
        sha = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--verify", target + "^{commit}"],
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        ).strip()
        return repo, sha
    source = directory(target)
    if not source.is_dir():
        raise OpsError("SOURCE_MISSING")
    return source, ""


def stage(layout: Layout, target: str) -> str:
    trees, files = _files(layout.profile)
    source, sha = resolve_target(target)
    if not sha and any(layout.root.is_relative_to(source / tree) for tree in trees):
        raise OpsError("SOURCE_OVERLAP")
    blobs = _archive(source, sha, trees, files) if sha else _local(source, trees, files)

    with tempfile.TemporaryDirectory(dir=layout.root / "releases") as scratch:
        candidate = Path(scratch) / "tree"
        digest = hashlib.sha256()
        for rel, content in blobs:
            digest.update(str(rel).encode() + b"\0" + hashlib.sha256(content).digest())
            dest = candidate / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            mode = 0o755 if dest.suffix == ".sh" else 0o644
            dest.chmod(0o600 if dest.name == "exchange.env.example" else mode)
        pin = sha or digest.hexdigest()
        release = layout.release(pin)
        tree = release if release.exists() else candidate
        for name in (
            "apps/quant_api/src/quant_api/app.py",
            "apps/quant_api/src/quant_api/pilot1_feed.py",
            str(INFRA / "preflight_vps_deploy.py"),
        ):
            if not regular(tree / name):
                raise OpsError("INCOMPLETE_RELEASE")
        if not check_core(tree, layout.python):
            raise OpsError("CORE_INCOMPATIBLE")
        if tree == candidate:
            for folder, _, _ in os.walk(candidate):
                os.chmod(folder, 0o755)
            candidate.rename(release)
        return pin


def _pointers(layout: Layout) -> None:
    with tempfile.TemporaryDirectory(dir=layout.root) as tmp:
        for name, pin in (("previous", layout.previous), ("current", layout.current)):
            path = layout.root / name
            if not pin:
                path.unlink(missing_ok=True)
                continue
            link = Path(tmp) / name
            link.symlink_to(Path("releases") / pin)
            link.replace(path)
    layout.save()


def activate(old: Layout, pin: str) -> Layout:
    if old.current == pin:
        return old
    new = replace(old, current=pin, previous=old.current)
    try:
        _pointers(new)
    except Exception:
        if old.current:
            _pointers(old)
        else:
            (old.root / "current").unlink(missing_ok=True)
        raise
    return new


def restore(old: Layout) -> None:
    _pointers(old)


def service_env(layout: Layout) -> None:
    flag = "--pilot-observer" if layout.mode == "SIMULATION" else ""
    path = layout.root / "service.env"
    data = f"QUANT_MODE={layout.mode}\nQUANT_OBSERVER={flag}\nQUANT_BUILD_PIN={layout.current}\n"
    if not regular(path, private=True) or path.read_text() != data:
        write(path, data)
    layout.align_owner(path, private=True)
