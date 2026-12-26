"""Static reference non-SP2 Studio plugin (`example_v1`) proving generic ABI-V4 export."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, localcontext
from typing import Any

from quant_core.portfolio_v2 import (
    DEFAULT_S2_MAX_STALENESS_MS,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    quantize_portfolio_weights_down,
)
from quant_core.strategy_v2 import ZERO, format_canonical_decimal, parse_strict_decimal

from ....step4.lanes.common import HOUR_MS, TargetOrderIntent
from ..registry import StrategyRegistration, StrategyRegistry

EXAMPLE_V1_ID = "example_v1"
EXAMPLE_V1_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
EXAMPLE_V1_WARMUP: dict[str, int] = {"1h": 24, "5m": 12}
_DEFAULTS: dict[str, Any] = {
    "lookback_hours": 12,
    "entry_threshold_bps": "10",
    "leg_weight": "0.50",
    "direction_mode": "momentum",
}
_BPS_DIV = Decimal("10000")


def normalize_example_v1_params(
    strategy_name: str = EXAMPLE_V1_ID,
    params: Mapping[str, Any] | None = None,
    *,
    for_ledger: bool = False,
) -> dict[str, Any]:
    del strategy_name, for_ledger
    raw = dict(params or {})
    unknown = set(raw.keys()) - set(_DEFAULTS.keys())
    if unknown:
        raise ValueError(f"Unknown example_v1 params: {sorted(unknown)}")
    opts = dict(_DEFAULTS) | raw

    lb = opts["lookback_hours"]
    if type(lb) is not int or not 2 <= lb <= 168:
        raise ValueError(f"lookback_hours must be int in [2, 168], got {lb!r}")
    thresh = parse_strict_decimal(
        opts["entry_threshold_bps"], "entry_threshold_bps", nonnegative=True
    )
    leg_w = parse_strict_decimal(opts["leg_weight"], "leg_weight", positive=True)
    assert thresh is not None and leg_w is not None
    if leg_w > Decimal("0.95"):
        raise ValueError(f"leg_weight must be <= 0.95, got {leg_w}")
    dmode = opts["direction_mode"]
    if dmode not in ("momentum", "mean_reversion"):
        raise ValueError(f"direction_mode must be momentum|mean_reversion, got {dmode!r}")

    return {
        "lookback_hours": lb,
        "entry_threshold_bps": format_canonical_decimal(thresh) or "0",
        "leg_weight": format_canonical_decimal(leg_w) or "0.5",
        "direction_mode": dmode,
    }


def evaluate_example_v1_reference(
    bars_by_sym: Mapping[str, Sequence[Mapping[str, Any]]],
    params: Mapping[str, Any],
    exec_profile: ExecutionProfileSpecV2,
    *,
    warmup_1h: int = 24,
) -> dict[int, dict[str, Decimal]]:
    """Pure-Decimal causal reference evaluator matching the standalone exported plugin bit-exact."""
    opts = normalize_example_v1_params(params=params)
    lookback = int(opts["lookback_hours"])
    thresh = Decimal(opts["entry_threshold_bps"]) / _BPS_DIV
    leg_w = Decimal(opts["leg_weight"])
    sign = Decimal("1") if opts["direction_mode"] == "momentum" else Decimal("-1")

    by_end: dict[str, dict[int, Mapping[str, Any]]] = {}
    all_ends: set[int] = set()
    for sym in EXAMPLE_V1_SYMBOLS:
        smap = {int(b["end_ms"]): b for b in bars_by_sym.get(sym, ())}
        by_end[sym] = smap
        all_ends.update(smap.keys())

    history: dict[str, list[Decimal]] = {s: [] for s in EXAMPLE_V1_SYMBOLS}
    bar_count = 0
    out: dict[int, dict[str, Decimal]] = {}
    with localcontext() as ctx:
        ctx.prec = 40
        for end_ms in sorted(all_ends):
            bar_count += 1
            raw_weights: dict[str, Decimal] = {}
            for sym in EXAMPLE_V1_SYMBOLS:
                bar = by_end[sym].get(end_ms)
                if bar is not None:
                    c_dec = Decimal(str(bar["close"]))
                    buf = history[sym]
                    buf.append(c_dec)
                    if len(buf) > lookback + 1:
                        del buf[: len(buf) - (lookback + 1)]
                buf = history[sym]
                if bar_count >= warmup_1h and len(buf) >= lookback + 1 and buf[0] > ZERO:
                    ret = (buf[-1] - buf[0]) / buf[0]
                    if ret >= thresh:
                        raw_weights[sym] = sign * leg_w
                    elif ret <= -thresh:
                        raw_weights[sym] = -sign * leg_w
                    else:
                        raw_weights[sym] = ZERO
                else:
                    raw_weights[sym] = ZERO
            out[end_ms] = quantize_portfolio_weights_down(
                raw_weights,
                max_leg_leverage=exec_profile.max_leg_leverage,
                max_gross_leverage=exec_profile.max_gross_leverage,
                weight_quant=exec_profile.weight_quant,
            )
    return out


def _build_policy(
    name: str,
    panel: Any,
    window: Any,
    capital: Any,
    params: Any,
    *,
    symbols: Any = None,
) -> dict[str, Any]:
    from ..reference import make_terminal_safety_decide

    del name, capital
    opts = normalize_example_v1_params(params=params)
    active_syms = tuple(symbols or EXAMPLE_V1_SYMBOLS)
    timestamps = [int(t) for t in panel.decision_ms if window[0] <= int(t) < window[1]]
    exec_prof = ExecutionProfileSpecV2()
    bars_by_sym: dict[str, list[dict[str, Any]]] = {s: [] for s in EXAMPLE_V1_SYMBOLS}
    for sym in EXAMPLE_V1_SYMBOLS:
        if sym in panel.close.columns:
            series = panel.close[sym]
            for t_ms, px in zip(panel.decision_ms, series, strict=False):
                bars_by_sym[sym].append({"end_ms": int(t_ms), "close": str(px)})
    weights_by_ms = evaluate_example_v1_reference(bars_by_sym, opts, exec_prof)

    def _decide(view: Any, state: Any) -> list[TargetOrderIntent]:
        dec_ms = int(view.decision_ms)
        target_map = weights_by_ms.get(dec_ms, {})
        intents: list[TargetOrderIntent] = []
        for sym in active_syms:
            px = view.reference_prices.get(sym)
            if not px or px <= 0:
                continue
            w = float(target_map.get(sym, ZERO))
            cur = state.positions.get(sym)
            cur_u = cur.signed_units if cur is not None else 0.0
            tgt_u = (w * state.equity) / px
            if abs(tgt_u - cur_u) <= 1e-12:
                continue
            intents.append(
                TargetOrderIntent(
                    intent_id=f"EX1:{sym}:{dec_ms}",
                    group_id=f"EX1:{dec_ms}",
                    symbol=sym,
                    target_units=tgt_u,
                    decision_ms=dec_ms,
                    release_ms=dec_ms,
                    reason="example_v1_rebalance",
                    role="rebalance",
                    sleeve="example_v1",
                    cohort_id=f"EX1:{sym}",
                    reduction_fraction=1.0 if tgt_u == 0 else 0.0,
                    reference_price=px,
                    priority=1.0,
                )
            )
        return intents

    return {
        "decide": _decide,
        "safety_decide": make_terminal_safety_decide(terminal_buffer_ms=2 * HOUR_MS),
        "decision_timestamps_ms": timestamps,
    }


def _render_standalone_source(
    *,
    strategy_id: str,
    strategy_version: str,
    symbols: tuple[str, ...],
    warmup_bars: Mapping[str, int],
    s2_max_staleness_ms: int,
    parameters: Mapping[str, Any],
    execution_profile_dict: Mapping[str, Any],
    catastrophe_stop_dict: Mapping[str, Any],
    governance_ceiling: str,
    data_pins: Mapping[str, str],
) -> str:
    return f'''"""Standalone pure-stdlib + quant_core ABI-V4 reference plugin (`example_v1`)."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, localcontext
from typing import Any

from quant_core.portfolio_v2 import (
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    PortfolioTargetDecisionV2,
    quantize_portfolio_weights_down,
)
from quant_core.strategy_contracts import require_contract, require_exact_int
from quant_core.strategy_v2 import (
    ONE,
    ZERO,
    CrossAssetFrameV2,
    ExecutionPolicyHint,
    StrategyStateV2,
    format_canonical_decimal,
    parse_strict_decimal,
)

STRATEGY_ID: str = {strategy_id!r}
STRATEGY_VERSION: str = {strategy_version!r}
SYMBOLS: tuple[str, ...] = {symbols!r}
PRIMARY_CADENCE: str = "1h"
ACTIVE_CADENCE: str = "5m"
WARMUP_BARS: dict[str, int] = {dict(sorted(warmup_bars.items()))!r}
REQUIRED_S2_SERIES: tuple[str, ...] = ()
S2_MAX_STALENESS_MS: int = {int(s2_max_staleness_ms)!r}
GOVERNANCE_CEILING: str = {governance_ceiling!r}
PARAMETERS: dict[str, Any] = {dict(sorted(parameters.items()))!r}
EXECUTION_PROFILE: dict[str, Any] = {dict(sorted(execution_profile_dict.items()))!r}
CATASTROPHE_STOP: dict[str, Any] = {dict(sorted(catastrophe_stop_dict.items()))!r}
DATA_PINS: dict[str, str] = {dict(sorted(data_pins.items()))!r}
_BPS_DIV = Decimal("10000")


def _bar_attr(bar: Any, name: str) -> Any:
    return bar.get(name) if isinstance(bar, Mapping) else getattr(bar, name)


class PortfolioPlugin:
    """Self-contained causal momentum/mean-reversion reference ABI-V4 plugin."""

    def __init__(
        self,
        manifest: CandidateManifestV2 | None = None,
        *,
        artifact_sha256: str | None = None,
    ) -> None:
        if manifest is None:
            require_contract(artifact_sha256 is not None, "ARTIFACT_SHA256_OR_MANIFEST_REQUIRED")
            assert artifact_sha256 is not None
            manifest = CandidateManifestV2.build(
                strategy_id=STRATEGY_ID,
                strategy_version=STRATEGY_VERSION,
                plugin_module="example_v1.py",
                plugin_class="PortfolioPlugin",
                symbols=SYMBOLS,
                primary_cadence=PRIMARY_CADENCE,
                active_cadence=ACTIVE_CADENCE,
                warmup_bars=WARMUP_BARS,
                required_s2_series=REQUIRED_S2_SERIES,
                s2_max_staleness_ms=S2_MAX_STALENESS_MS,
                parameters=PARAMETERS,
                execution_profile=ExecutionProfileSpecV2.from_mapping(EXECUTION_PROFILE),
                catastrophe_stop=CatastropheStopSpecV2.from_mapping(CATASTROPHE_STOP),
                governance_ceiling=GOVERNANCE_CEILING,
                artifact_sha256=artifact_sha256,
                data_pins=DATA_PINS,
            )
        else:
            require_contract(isinstance(manifest, CandidateManifestV2), "INVALID_CANDIDATE_MANIFEST")
            expected = CandidateManifestV2.build(
                strategy_id=STRATEGY_ID,
                strategy_version=STRATEGY_VERSION,
                plugin_module=manifest.plugin_module,
                plugin_class=manifest.plugin_class,
                symbols=SYMBOLS,
                primary_cadence=PRIMARY_CADENCE,
                active_cadence=ACTIVE_CADENCE,
                warmup_bars=WARMUP_BARS,
                required_s2_series=REQUIRED_S2_SERIES,
                s2_max_staleness_ms=S2_MAX_STALENESS_MS,
                parameters=PARAMETERS,
                execution_profile=ExecutionProfileSpecV2.from_mapping(EXECUTION_PROFILE),
                catastrophe_stop=CatastropheStopSpecV2.from_mapping(CATASTROPHE_STOP),
                governance_ceiling=GOVERNANCE_CEILING,
                artifact_sha256=manifest.artifact_sha256,
                data_pins=DATA_PINS,
            )
            require_contract(
                manifest == expected and manifest.spec_sha256 == expected.spec_sha256,
                "ARTIFACT_POLICY_BINDING_MISMATCH",
            )
        self._manifest = manifest

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._manifest

    def initial_state(self, cycle_ms: int) -> StrategyStateV2:
        require_exact_int(cycle_ms, "cycle_ms", minimum=0)
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=cycle_ms,
            payload={{
                "bar_count": 0,
                "last_end_ms": None,
                "history": {{s: [] for s in self._manifest.symbols}},
                "last_close": {{}},
                "last_target_weights": {{s: "0" for s in self._manifest.symbols}},
            }},
        )

    def evaluate_portfolio_v2(
        self,
        frame: CrossAssetFrameV2,
        *,
        state: StrategyStateV2 | None = None,
        positions: Mapping[str, Decimal] | None = None,
        equity_usdt: Decimal | None = None,
        filter_specs: Mapping[str, Mapping[str, Decimal]] | None = None,
    ) -> PortfolioTargetDecisionV2:
        del positions, filter_specs
        require_contract(isinstance(frame, CrossAssetFrameV2), "INVALID_FRAME")
        parse_strict_decimal(equity_usdt, "equity_usdt", allow_none=True, positive=True)
        m = self._manifest
        cur_state = state if state is not None else self.initial_state(0)
        require_contract(cur_state.spec_sha256 == m.spec_sha256, "STATE_SPEC_SHA_MISMATCH")

        lookback = int(m.parameters["lookback_hours"])
        thresh = Decimal(m.parameters["entry_threshold_bps"]) / _BPS_DIV
        leg_w = Decimal(m.parameters["leg_weight"])
        sign = Decimal("1") if m.parameters["direction_mode"] == "momentum" else Decimal("-1")
        warmup_1h = int(m.warmup_bars["1h"])

        payload = cur_state.payload
        bar_count = int(payload["bar_count"])
        last_end_ms = payload["last_end_ms"]
        history: dict[str, list[Decimal]] = {{
            s: [Decimal(x) for x in payload["history"].get(s, ())] for s in m.symbols
        }}
        last_close: dict[str, Decimal] = {{
            s: Decimal(px) for s, px in payload["last_close"].items()
        }}
        last_weights: dict[str, Decimal] = {{
            s: Decimal(w) for s, w in payload["last_target_weights"].items()
        }}

        bar_maps: dict[str, dict[int, Any]] = {{}}
        pending: set[int] = set()
        for sym in m.symbols:
            smap: dict[int, Any] = {{}}
            for bar in frame.bars.get(sym, {{}}).get("1h", ()):
                ems = int(_bar_attr(bar, "end_ms"))
                if last_end_ms is None or ems > last_end_ms:
                    smap[ems] = bar
                    pending.add(ems)
            bar_maps[sym] = smap

        target_weights = dict(last_weights)
        with localcontext() as ctx:
            ctx.prec = 40
            for end_ms in sorted(pending):
                bar_count += 1
                last_end_ms = end_ms
                raw_weights: dict[str, Decimal] = {{}}
                for sym in m.symbols:
                    bar = bar_maps[sym].get(end_ms)
                    if bar is not None:
                        c_dec = parse_strict_decimal(_bar_attr(bar, "close"), f"close[{{sym}}]", positive=True)
                        assert c_dec is not None
                        buf = history[sym]
                        buf.append(c_dec)
                        if len(buf) > lookback + 1:
                            del buf[: len(buf) - (lookback + 1)]
                        last_close[sym] = c_dec
                    buf = history[sym]
                    if bar_count >= warmup_1h and len(buf) >= lookback + 1 and buf[0] > ZERO:
                        ret = (buf[-1] - buf[0]) / buf[0]
                        if ret >= thresh:
                            raw_weights[sym] = sign * leg_w
                        elif ret <= -thresh:
                            raw_weights[sym] = -sign * leg_w
                        else:
                            raw_weights[sym] = ZERO
                    else:
                        raw_weights[sym] = ZERO
                target_weights = quantize_portfolio_weights_down(
                    raw_weights,
                    max_leg_leverage=m.execution_profile.max_leg_leverage,
                    max_gross_leverage=m.execution_profile.max_gross_leverage,
                    weight_quant=m.execution_profile.weight_quant,
                )

        gross = sum((abs(w) for w in target_weights.values()), ZERO)
        lev = max(ONE, gross)
        stops: dict[str, Decimal] = {{}}
        for sym in m.symbols:
            w = target_weights[sym]
            if w != ZERO and sym in last_close:
                stops[sym] = m.catastrophe_stop.compute_stop_price(
                    side=1 if w > ZERO else -1,
                    reference_px=last_close[sym],
                    leverage=lev,
                )

        next_state = cur_state.with_payload(
            {{
                "bar_count": bar_count,
                "last_end_ms": last_end_ms,
                "history": {{
                    s: [format_canonical_decimal(x) or "0" for x in history[s]] for s in m.symbols
                }},
                "last_close": {{
                    s: format_canonical_decimal(px) or "0" for s, px in sorted(last_close.items())
                }},
                "last_target_weights": {{
                    s: format_canonical_decimal(target_weights.get(s, ZERO)) or "0"
                    for s in m.symbols
                }},
            }},
            updated_ms=frame.cycle_ms,
        )
        return PortfolioTargetDecisionV2(
            strategy_id=m.strategy_id,
            strategy_version=m.strategy_version,
            spec_sha256=m.spec_sha256,
            decision_ms=frame.cycle_ms,
            target_weights=target_weights,
            max_gross_leverage=m.execution_profile.max_gross_leverage,
            max_leg_leverage=m.execution_profile.max_leg_leverage,
            catastrophe_stops=stops,
            execution_hint=ExecutionPolicyHint("TAKER"),
            next_state=next_state,
            diagnostics={{"bar_count": bar_count, "last_end_ms": last_end_ms}},
        )
'''


def export_example_v1(
    *,
    strategy_id: str = EXAMPLE_V1_ID,
    params: Mapping[str, Any] | None = None,
    strategy_version: str = "1.0.0",
    governance_ceiling: str = "SHADOW_ONLY",
    exogenous_root: Any = None,
) -> Any:
    del exogenous_root
    from ...export.generic import ExportSpecV2

    opts = normalize_example_v1_params(strategy_id, params)
    exec_prof = ExecutionProfileSpecV2(
        profile_id="example_v1_netted",
        max_gross_leverage=Decimal("1.85"),
        max_leg_leverage=Decimal("0.95"),
        min_notional_buffer=Decimal("1.02"),
    )
    cat_stop = CatastropheStopSpecV2(
        floor_pct=Decimal("0.25"),
        atr_24h_mult=Decimal("4"),
        max_distance_pct=Decimal("0.30"),
        liquidation_safety_fraction=Decimal("0.70"),
    )
    src = _render_standalone_source(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        symbols=EXAMPLE_V1_SYMBOLS,
        warmup_bars=EXAMPLE_V1_WARMUP,
        s2_max_staleness_ms=DEFAULT_S2_MAX_STALENESS_MS,
        parameters=opts,
        execution_profile_dict=exec_prof.to_canonical_dict(),
        catastrophe_stop_dict=cat_stop.to_canonical_dict(),
        governance_ceiling=governance_ceiling,
        data_pins={},
    )
    return ExportSpecV2(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        plugin_module="example_v1.py",
        plugin_class="PortfolioPlugin",
        source_code=src,
        symbols=EXAMPLE_V1_SYMBOLS,
        primary_cadence="1h",
        active_cadence="5m",
        warmup_bars=EXAMPLE_V1_WARMUP,
        required_s2_series=(),
        s2_max_staleness_ms=DEFAULT_S2_MAX_STALENESS_MS,
        parameters=opts,
        execution_profile=exec_prof,
        catastrophe_stop=cat_stop,
        governance_ceiling=governance_ceiling,
        data_pins={},
        dev_metrics={"net": "0.00", "sharpe": "0.00", "drawdown": "0.00"},
        parity_evaluator=lambda bars_by_sym, p, ep: evaluate_example_v1_reference(
            bars_by_sym, p, ep, warmup_1h=EXAMPLE_V1_WARMUP["1h"]
        ),
    )


def register(registry: StrategyRegistry) -> None:
    registry.register(
        StrategyRegistration(
            name=EXAMPLE_V1_ID,
            builder=_build_policy,
            family="reference_v4",
            extended_panel=False,
            swarm_panel=False,
            pass_raw_params=True,
            normalize_params=normalize_example_v1_params,
            export_v2=export_example_v1,
        )
    )


__all__ = [
    "EXAMPLE_V1_ID",
    "EXAMPLE_V1_SYMBOLS",
    "EXAMPLE_V1_WARMUP",
    "evaluate_example_v1_reference",
    "export_example_v1",
    "normalize_example_v1_params",
    "register",
]
