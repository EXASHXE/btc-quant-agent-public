"""Offline 0-diff parity, restart equivalence, and catastrophe-SL verifier for ABI-V4 portfolios."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

if importlib.util.find_spec("quant_core") is None:
    _core_src = Path(__file__).resolve().parents[5] / "quant_core" / "src"
    if _core_src.is_dir() and str(_core_src) not in sys.path:
        sys.path.insert(0, str(_core_src))

from ..data import MAJORS_3
from ..data.market import reference_panel
from . import export_portfolio_v2
from ._parity_v2.frames import (
    _build_s2_context_payload,
    _float_to_dec_str,
    _row_to_bar_tuple,
    _s2_value_to_strict_str,
    build_isolated_frames_from_panel,
    load_s2_tables_for_export,
)
from ._parity_v2.stops import (
    AnchoredStopEpisodeState,
    advance_anchored_episode_stop,
)
from ._parity_v2.verifier import (
    verify_portfolio_v2_parity,
    verify_portfolio_v2_parity_modes,
)


def _parse_capital_arg(raw: str) -> float | None:
    if raw.strip().lower() in ("none", "common", "common_signal"):
        return None
    return float(raw)


def main() -> None:
    from quant_core.plugins.sp2_portfolio_core import EXPORTABLE_PORTFOLIO_PRESETS

    parser = argparse.ArgumentParser(description="Export and verify ABI-V4 3M portfolio parity.")
    parser.add_argument("strategy_id", choices=sorted(EXPORTABLE_PORTFOLIO_PRESETS))
    parser.add_argument("output")
    parser.add_argument("--ref-root", required=True)
    parser.add_argument("--exogenous-root", required=True)
    parser.add_argument("--quant-core-path")
    parser.add_argument("--start-ms", type=int, default=1_704_067_200_000)  # 2024-01-01
    parser.add_argument("--end-ms", type=int, default=1_711_929_600_000)    # 2024-04-01
    parser.add_argument("--warmup-bars", type=int, default=1440)
    parser.add_argument(
        "--capital",
        default="5000",
        help="Capital tier in USDT (e.g. 5000, 500) or 'none' for common-signal.",
    )
    parser.add_argument(
        "--all-modes",
        action="store_true",
        help="Verify common-signal (None) AND explicit-capital ($5,000, $500) parity.",
    )
    args = parser.parse_args()

    export_portfolio_v2(
        args.strategy_id,
        args.output,
        quant_core_path=args.quant_core_path,
        exogenous_root=args.exogenous_root,
    )
    panel = reference_panel(
        Path(args.ref_root),
        MAJORS_3,
        (args.start_ms, args.end_ms),
        False,
        extended=True,
        swarm=True,
    )
    panel = panel.loc[panel["decision_ms"] >= args.start_ms].reset_index(drop=True)
    if args.all_modes:
        report: Any = verify_portfolio_v2_parity_modes(
            args.output,
            args.strategy_id,
            panel,
            capital_modes=(None, 5000.0, 500.0),
            exogenous_root=args.exogenous_root,
            quant_core_path=args.quant_core_path,
            warmup_bars=args.warmup_bars,
            restart_offsets=(100, 250),
        )
    else:
        report = verify_portfolio_v2_parity(
            args.output,
            args.strategy_id,
            panel,
            exogenous_root=args.exogenous_root,
            quant_core_path=args.quant_core_path,
            warmup_bars=args.warmup_bars,
            capital_usdt=_parse_capital_arg(args.capital),
            restart_offsets=(100, 250),
        )
    print(json.dumps(report, indent=2, sort_keys=True))


__all__ = [
    "AnchoredStopEpisodeState",
    "_build_s2_context_payload",
    "_float_to_dec_str",
    "_parse_capital_arg",
    "_row_to_bar_tuple",
    "_s2_value_to_strict_str",
    "advance_anchored_episode_stop",
    "build_isolated_frames_from_panel",
    "load_s2_tables_for_export",
    "main",
    "verify_portfolio_v2_parity",
    "verify_portfolio_v2_parity_modes",
]


if __name__ == "__main__":
    main()
