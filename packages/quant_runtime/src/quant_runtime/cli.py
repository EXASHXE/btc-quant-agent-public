"""Unified QUANT entry point. No application or scientific imports during startup."""

import argparse
import importlib
import json
import re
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
            sub.add_argument("action", choices=("list", "new", "release"))
    return root


def strategy(args: argparse.Namespace) -> tuple[int, dict]:
    if args.action != "list":
        return 2, {"error": "P1_STRATEGY_SDK_PENDING"}
    if args.state_root:
        state = directory(args.state_root)
    elif args.root:
        state = Layout.load(args.root).state
    else:
        try:
            state = Layout.load(None).state
        except OpsError as exc:
            if str(exc) != "NOT_INSTALLED":
                raise
            state = Path.cwd()
    folder = directory(str(state / "manifests"))
    path = folder / "active_manifests.json"
    if not regular(path):
        return 0, {"manifests": []}
    registry = json.loads(path.read_text())
    names = [registry.get("primary_manifest"), *registry.get("shadow_manifests", [])]
    return 0, {
        "manifests": [
            Path(name).name
            for name in names
            if isinstance(name, str) and re.fullmatch(r"[\w.-]+\.json", Path(name).name)
        ]
    }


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


def research(argv: list[str]) -> int:
    original = sys.argv
    try:
        sys.argv = ["studio", *argv]
        module = importlib.import_module("quant_research.studio.__main__")
        return module.main() or 0
    except ImportError:
        raise OpsError("RESEARCH_EXTRA_NOT_INSTALLED") from None
    finally:
        sys.argv = original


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
