"""Compact JSON CLI."""

import argparse
import json
import sys
from pathlib import Path

from . import api
from .compute.profiler import profile_evidence
from .compute.runner import run


def main():
    parser = argparse.ArgumentParser(prog="studio")
    sub = parser.add_subparsers(dest="verb", required=True)
    for verb in (
        "submit",
        "batch",
        "catalog",
        "status",
        "compare",
        "replay",
        "resume",
        "cancel",
        "profile",
        "_worker",
    ):
        p = sub.add_parser(verb)
        if verb == "profile":
            p.add_argument("--results", required=True)
            p.add_argument("--output-dir", required=True)
            p.add_argument("--corr")
            p.add_argument("--ledger")
        elif verb in ("submit", "batch"):
            p.add_argument("--spec", required=True, help="inline JSON or @file")
            p.add_argument("--capitals", type=float, nargs="+", default=api.DEFAULT_CAPITALS)
            p.add_argument("--workers", type=int, default=1)
            p.add_argument("--cache")
            p.add_argument("--reference-root")
        elif verb != "catalog":
            p.add_argument("source")
        if verb in ("compare", "replay"):
            p.add_argument("--details", action="store_true")
        if verb in ("submit", "batch", "resume", "replay"):
            p.add_argument("--output", required=verb != "replay")
            p.add_argument("--async", action="store_true", dest="async_")
    args = vars(parser.parse_args())
    verb = args.pop("verb")
    positional = []
    if "spec" in args:
        value = args.pop("spec")
        positional.append(
            json.loads(Path(value[1:]).read_text() if value.startswith("@") else value)
        )
    if "source" in args:
        positional.append(Path(args.pop("source")))
    if verb == "profile":
        result = profile_evidence(**args)
    else:
        result = (run if verb == "_worker" else getattr(api, verb))(*positional, **args)
    print(json.dumps(result, separators=(",", ":"), allow_nan=False))
    if isinstance(result, dict) and result.get("state") in ("failed", "deferred"):
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(json.dumps({"error": str(e)}))
        sys.exit(1)
