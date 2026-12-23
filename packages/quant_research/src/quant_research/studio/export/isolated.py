"""Run with -I -S. Only the specified ABI and the exported source enter this interpreter."""

import importlib.util
import json
import sys
from decimal import Decimal
from pathlib import Path


def main():
    path, core = sys.argv[1:]
    if core:
        sys.path.insert(0, core)
    from quant_core import strategy_v2 as abi

    if core and not Path(abi.__file__).resolve().is_relative_to(Path(core).resolve()):
        raise RuntimeError("unexpected ABI")
    spec = importlib.util.spec_from_file_location("candidate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    plugin = module.Plugin()
    assert isinstance(plugin, abi.StrategyPluginV2)
    s = plugin.spec_v2
    symbol = s.data_requirements.symbols[0]
    clock = s.data_requirements.raw_frames[0]
    state = plugin.initial_state(symbol, 0)
    diffs = []
    kinds = {}
    records = json.load(sys.stdin)
    for row in records:
        t = row["time"]
        bars = tuple(
            abi.BarV2(int(b[0]), int(b[1]), *(Decimal(str(x)) for x in b[2:])) for b in row["bars"]
        )
        frame = abi.CrossAssetFrameV2(
            "0" * 64, t, t, (symbol,), "DEV", "offline", "0" * 64, {symbol: {clock: bars}}
        )
        p = row["position"]
        pos = None
        if p:
            qty = abs(Decimal(str(p["units"])))
            entry = Decimal(str(p["entry"]))
            pos = abi.PositionLifecycleView(
                symbol,
                "LONG" if p["units"] > 0 else "SHORT",
                entry,
                qty,
                qty,
                p["opened_ms"],
                t,
                entry * Decimal("0.9" if p["units"] > 0 else "1.1"),
            )
        d = plugin.evaluate_v2(frame, symbol, state=state, position=pos)
        state = d.next_state
        target = row["target"]
        kind = "ENTRY_INTENT" if target else "EXIT_INTENT" if p and target == 0 else "NO_ACTION"
        side = ("LONG" if target > 0 else "SHORT") if target else None
        kinds[kind] = kinds.get(kind, 0) + 1
        if (
            d.decision_kind,
            d.direction,
            d.filter_meta.get("decision_ms"),
            d.filter_meta.get("target_bp"),
            dict(state.payload),
        ) != (kind, side, t, target, row["state"]):
            diffs.append(t)
    if {"numpy", "pandas", "pyarrow", "quant_research"} & set(sys.modules):
        raise RuntimeError("non-stdlib dependency")
    print(
        json.dumps(
            dict(
                strategy_id=s.strategy_id,
                strategy_version=s.version,
                spec_sha256=s.spec_sha256,
                artifact_sha256=s.code_sha256,
                **{k: v for k, v in s.spec_payload().items() if k != "strategy_id"},
                isolated=True,
                counts=kinds,
                decisions=len(records),
                diffs=diffs,
            )
        )
    )


if __name__ == "__main__":
    main()
