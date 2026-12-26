"""Unified QUANT entry point. No application or scientific imports during startup."""

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from . import doctor, ops, pairing, services
from .config import RuntimeConfigError
from .layout import MODES, Layout, OpsError, directory, regular


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message: str) -> None:
        # argparse includes untrusted argument values in its default diagnostics.
        raise OpsError("INVALID_ARGUMENTS")


def parser() -> Parser:
    root = Parser(prog="quant")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("research", help="forward arguments to the optional research studio")
    for name in (
        "install",
        "up",
        "down",
        "status",
        "upgrade",
        "rollback",
        "doctor",
        "pair",
        "strategy",
    ):
        sub = commands.add_parser(name)
        sub.add_argument("--json", action="store_true")
        if name != "pair":
            sub.add_argument("--root", help="absolute application root")
            sub.add_argument("--state-root")
        if name in ("install", "up", "down", "doctor"):
            sub.add_argument("--profile", choices=("vps", "dev"), required=name == "install")
        if name in ("install", "up", "down", "upgrade", "rollback"):
            sub.add_argument("--dry-run", action="store_true")
        if name in ("status", "doctor", "pair", "upgrade", "rollback"):
            sub.add_argument("--base-url", default=pairing.LOOPBACK)
        if name in ("status", "doctor", "pair"):
            sub.add_argument("--api-token-env", default="QUANT_API_TOKEN")
        if name in ("up", "upgrade", "rollback"):
            sub.add_argument(
                "--allow-loopback-only",
                action="store_true",
                help="Allow first boot before private Serve is attached. Funnel remains forbidden.",
            )
        if name in ("upgrade", "rollback"):
            sub.add_argument("--skip-health", action="store_true")
        if name == "upgrade":
            sub.add_argument(
                "--target", required=True, help="local Git commit or absolute source directory"
            )
        if name == "install":
            sub.add_argument("--repo-src")
            sub.add_argument(
                "--systemd-dir", help="explicit unit output directory (default ROOT/systemd)"
            )
        if name in ("up", "down"):
            sub.add_argument("--trade-mode", choices=MODES, default="DISABLED")
        if name == "doctor":
            sub.add_argument("--skip-tailscale", action="store_true")
        if name == "pair":
            sub.add_argument("--ttl-sec", type=int, default=120)
            sub.add_argument("--offline", action="store_true")
        if name == "strategy":
            sub.add_argument("action", choices=("list", "release"))
            sub.add_argument("strategy_id", nargs="?")
            sub.add_argument("--output-dir")
            sub.add_argument("--params-json")
            sub.add_argument("--strategy-version", default="1.0.0")
            sub.add_argument(
                "--governance-ceiling",
                choices=("SHADOW_ONLY", "ELIGIBLE_ALLOWED"),
                default="SHADOW_ONLY",
            )
    return root


_HOLD_IDS: frozenset[str] = frozenset({"SP2_ALPHA_SC4_R1B_3M", "SP2_ALPHA_SC4"})


def _resolve_strategy_state_root(args: argparse.Namespace) -> Path:
    if args.state_root:
        return directory(args.state_root)
    if args.root:
        return Layout.load(args.root).state
    try:
        return Layout.load(None).state
    except OpsError as exc:
        if str(exc) != "NOT_INSTALLED":
            raise
        return Path.cwd()


def strategy(args: argparse.Namespace) -> tuple[int, dict]:
    state = _resolve_strategy_state_root(args)
    if args.action == "release":
        sid = args.strategy_id
        if not isinstance(sid, str) or not re.fullmatch(r"(?:P|[A-Za-z][A-Za-z0-9_]{2,63})", sid):
            return 2, {"error": "INVALID_STRATEGY_ID"}
        if sid.upper() in _HOLD_IDS:
            return 2, {"error": "STRATEGY_ON_HOLD"}
        if args.output_dir:
            out_dir = directory(args.output_dir)
            manifests_dir = directory(str(state / "manifests"))
            if not out_dir.is_relative_to(manifests_dir):
                return 2, {"error": "OUTPUT_DIR_OUTSIDE_MANIFESTS_ROOT"}
        if not _has_research_module():
            raise OpsError("RESEARCH_EXTRA_NOT_INSTALLED")
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "quant_research.studio.export.release_gate",
            sid,
            "--state-root",
            str(state),
            "--strategy-version",
            str(args.strategy_version),
            "--governance-ceiling",
            str(args.governance_ceiling),
        ]
        if args.output_dir:
            cmd.extend(["--output-dir", str(args.output_dir)])
        if args.params_json:
            cmd.extend(["--params-json", str(args.params_json)])
        proc = subprocess.run(
            cmd,
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        try:
            payload = json.loads(proc.stdout.strip() or "{}")
        except json.JSONDecodeError:
            payload = {}
        if proc.returncode != 0:
            code = payload.get("error") if isinstance(payload, dict) else None
            safe_code = (
                code
                if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{2,64}", code)
                else "STRATEGY_RELEASE_FAILED"
            )
            return 2, {"error": safe_code}
        if not isinstance(payload, dict):
            return 2, {"error": "STRATEGY_RELEASE_FAILED"}
        return 0, payload

    folder = directory(str(state / "manifests"))
    path = folder / "active_manifests.json"
    if not regular(path):
        return 0, {"manifests": []}
    registry = json.loads(path.read_text())
    names = [registry.get("primary_manifest"), *registry.get("shadow_manifests", [])]
    out: dict = {
        "manifests": [
            Path(name).name
            for name in names
            if isinstance(name, str) and re.fullmatch(r"[\w.-]+\.json", Path(name).name)
        ]
    }
    if isinstance(registry.get("catalog"), list):
        cat_rows = []
        for row in registry["catalog"]:
            if not isinstance(row, dict):
                continue
            sid = row.get("strategy_id")
            if isinstance(sid, str) and re.fullmatch(r"(?:P|[A-Za-z][A-Za-z0-9_]{2,63})", sid):
                cat_rows.append(
                    {
                        "strategy_id": sid,
                        "strategy_version": str(row.get("strategy_version", "")),
                        "qualification": str(row.get("qualification", "")),
                        "mode": str(row.get("mode", "")),
                        "allocation": str(row.get("allocation", "0")),
                    }
                )
        out["catalog"] = cat_rows
        out["config_version"] = int(registry.get("config_version", 0))
        out["reload_required"] = bool(registry.get("reload_required", False))
    return 0, out


def dispatch(args: argparse.Namespace, runner: services.Runner) -> tuple[int, dict]:
    cmd = args.command
    url = pairing.base_url(getattr(args, "base_url", pairing.LOOPBACK))
    if cmd == "pair":
        return 0, pairing.pair(url, args.api_token_env, args.ttl_sec, args.offline)
    if cmd == "strategy":
        return strategy(args)
    layout = Layout.load(
        args.root, args.state_root, getattr(args, "profile", None), install=cmd == "install"
    )
    if cmd == "install":
        return 0, ops.install(layout, args.repo_src, args.systemd_dir, args.dry_run)
    if cmd in ("up", "down"):
        return 0, ops.control(
            layout,
            cmd == "up",
            args.trade_mode,
            args.dry_run,
            runner,
            getattr(args, "allow_loopback_only", False),
        )
    if cmd in ("upgrade", "rollback"):
        return ops.switch(
            layout,
            getattr(args, "target", None),
            url,
            args.skip_health,
            args.dry_run,
            runner,
            args.allow_loopback_only,
        )
    if cmd == "status":
        report = doctor.status(layout, url, args.api_token_env, runner)
        return (6 if report["funnel"] == "ON_OR_AMBIGUOUS" else 0), report
    return doctor.diagnose(layout, url, args.api_token_env, runner, args.skip_tailscale)


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    extra: list[str] = []
    for entry in sys.path:
        if entry and entry.endswith(
            (
                "/packages/quant_research/src",
                "/packages/quant_core/src",
                "/packages/quant_transport/src",
                "/packages/quant_runtime/src",
            )
        ):
            extra.append(entry)
    sibling_packages = Path(__file__).resolve().parents[3]
    for pkg in ("quant_research", "quant_core", "quant_transport", "quant_runtime"):
        cand = sibling_packages / pkg / "src"
        if cand.is_dir():
            extra.append(str(cand))
    if extra:
        existing = env.get("PYTHONPATH", "")
        combined = [*extra, *([existing] if existing else [])]
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(combined))
    return env


def _has_research_module() -> bool:
    probe = (
        "import importlib.util, sys; "
        "sys.exit(0 if importlib.util.find_spec('quant_research') else 127)"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        env=_subprocess_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    return proc.returncode == 0


def research(argv: list[str]) -> int:
    if not _has_research_module():
        raise OpsError("RESEARCH_EXTRA_NOT_INSTALLED")
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "quant_research.studio", *argv],
        env=_subprocess_env(),
        check=False,
    )
    return int(proc.returncode)


def main(argv: Sequence[str] | None = None, *, runner: services.Runner = services.run) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        if raw[:1] == ["research"]:
            return research(raw[1:])
        code, report = dispatch(parser().parse_args(raw), runner)
    except OpsError as exc:
        code, report = 2, {"error": str(exc)}
    except RuntimeConfigError:
        code, report = 2, {"error": "UNSAFE_OR_INACCESSIBLE_PATH"}
    except Exception:  # noqa: BLE001 - redact all unexpected exceptions
        # OS, HTTP, JSON and subprocess exceptions may contain tokens, paths or response bodies.
        code, report = 2, {"error": "OPERATION_FAILED"}
    if "--json" not in raw and "uri" in report:
        print("=== QUANT PAIRING ===")
        print(report.get("warning", "One-time code. Keep this URI private."))
        print(report["uri"])
        print("=====================")
    else:
        print(
            json.dumps(
                dict(report, ok=code == 0, exit_code=code),
                indent=None if "--json" in raw else 2,
                sort_keys=True,
            )
        )
    return code
