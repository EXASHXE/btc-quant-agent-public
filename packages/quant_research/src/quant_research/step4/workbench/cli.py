import argparse
import json

from .composable import ComposableStrategySpec
from .panel_store import DEV
from .sdk import run_e2e, run_variant_sweep


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--stage", choices=["l2", "preflight", "l3_fast", "l3_full"], default="l2")
    p.add_argument("--spec", type=json.loads, default={})
    p.add_argument("--grid", type=json.loads)
    p.add_argument("--symbols", nargs="+", default=["BTCUSDT"])
    p.add_argument("--window", nargs=2, type=int, default=DEV)
    p.add_argument("--capitals", nargs="+", type=float, default=[500.0, 1000.0])
    p.add_argument("--cost-bps", nargs="+", type=float, default=[10.0, 15.0, 20.0])
    p.add_argument("--adverse-funding-mults", nargs="+", type=float, default=[1.0, 2.0])
    for name in ("registry-path", "trace-dir", "cache-dir"):
        p.add_argument("--" + name)
    args = vars(p.parse_args())
    spec = ComposableStrategySpec(**args.pop("spec"))
    grid = args.pop("grid")
    if grid is not None:
        if args.pop("stage") != "l2":
            p.error("use SDK promote indices for L3 sweep")
        result = run_variant_sweep(spec, grid, **args)
    else:
        result = run_e2e(spec, **args)
    print(json.dumps(result, allow_nan=False))
