"""Pure-stdlib multi-strategy CompositePortfolioPlugin with isolated state, mode gates, and <=1.85x netting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, localcontext
from pathlib import Path
from typing import Any

from ..manifest.models import LoadedPortfolioPlugin, compute_file_sha256
from ..manifest.store import ACTIVE_EXPOSURE_MODES
from ..portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    HOLD_STRATEGY_IDS,
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    PortfolioTargetDecisionV2,
    quantize_portfolio_weights_down,
)
from ..strategy_contracts import require_contract, require_exact_int
from ..strategy_v2 import (
    ONE,
    ZERO,
    CrossAssetFrameV2,
    ExecutionPolicyHint,
    StrategyStateV2,
    format_canonical_decimal,
    parse_strict_decimal,
)

COMPOSITE_STRATEGY_ID = "COMPOSITE_PORTFOLIO_V1"


def _is_hold_id(strategy_id: str) -> bool:
    return strategy_id in HOLD_STRATEGY_IDS or strategy_id.upper() in HOLD_STRATEGY_IDS


def _apply_mode_gate(mode: str, v_prev: Decimal, raw_alloc: Decimal) -> Decimal:
    """Apply virtual sub-portfolio mode gate per child symbol weight."""
    if mode == "ACTIVE":
        return raw_alloc
    if mode == "PAUSE_NEW_ENTRIES":
        if v_prev == ZERO:
            return ZERO
        if v_prev > ZERO:
            return max(ZERO, min(v_prev, raw_alloc))
        return min(ZERO, max(v_prev, raw_alloc))
    if mode == "FLATTEN_AND_PAUSE":
        return ZERO
    raise ValueError(f"INVALID_CHILD_MODE:{mode}")


def _net_and_cap_weights(
    virtual_weights: dict[str, dict[str, Decimal]],
    *,
    symbols: tuple[str, ...],
    max_leg_leverage: Decimal,
    max_gross_leverage: Decimal,
    weight_quant: Decimal,
) -> tuple[dict[str, Decimal], dict[str, dict[str, Decimal]]]:
    """Sum child virtual weights per symbol and enforce leg/gross caps strictly downward."""
    eff_gross_cap = min(DEFAULT_MAX_GROSS_LEVERAGE, max_gross_leverage)
    eff_leg_cap = min(DEFAULT_MAX_LEG_LEVERAGE, eff_gross_cap, max_leg_leverage)

    raw_net: dict[str, Decimal] = {}
    with localcontext() as ctx:
        ctx.prec = 40
        for sym in symbols:
            raw_net[sym] = sum(
                (vw.get(sym, ZERO) for vw in virtual_weights.values()),
                ZERO,
            )

    net_weights = quantize_portfolio_weights_down(
        raw_net,
        max_leg_leverage=eff_leg_cap,
        max_gross_leverage=eff_gross_cap,
        weight_quant=weight_quant,
    )

    scaled_virtual: dict[str, dict[str, Decimal]] = {
        sid: dict(vw) for sid, vw in virtual_weights.items()
    }
    with localcontext() as ctx:
        ctx.prec = 40
        # Preserve offsetting virtual positions (e.g. +0.50 and -0.50 -> net 0) intact; only scale
        # virtual weights proportionally when a leg or gross cap actually binds on a nonzero net leg.
        leg_clamped: dict[str, Decimal] = {}
        leg_scale: dict[str, Decimal] = {}
        for sym in symbols:
            raw_s = raw_net[sym]
            if abs(raw_s) > eff_leg_cap:
                leg_scale[sym] = eff_leg_cap / abs(raw_s)
                leg_clamped[sym] = eff_leg_cap if raw_s > ZERO else -eff_leg_cap
            else:
                leg_scale[sym] = ONE
                leg_clamped[sym] = raw_s
        gross_after_leg = sum((abs(v) for v in leg_clamped.values()), ZERO)
        gross_scale = (eff_gross_cap / gross_after_leg) if gross_after_leg > eff_gross_cap else ONE
        for sym in symbols:
            eff_scale = leg_scale[sym] * gross_scale
            if eff_scale < ONE:
                for vw in scaled_virtual.values():
                    cur = vw.get(sym, ZERO)
                    if cur != ZERO:
                        scaled = cur * eff_scale
                        q = (
                            (scaled / weight_quant).to_integral_value(rounding=ROUND_DOWN)
                            * weight_quant
                        )
                        vw[sym] = ZERO if q == ZERO else q
    return net_weights, scaled_virtual


@dataclass(frozen=True, slots=True)
class ActiveChildSpec:
    """Verified child portfolio plugin bound to a positive capital allocation and initial mode."""

    loaded: LoadedPortfolioPlugin
    allocation: Decimal
    mode: str = "ACTIVE"

    def __post_init__(self) -> None:
        require_contract(isinstance(self.loaded, LoadedPortfolioPlugin), "INVALID_CHILD_PLUGIN")
        require_contract(not _is_hold_id(self.loaded.strategy_id), "STRATEGY_ON_HOLD")
        alloc = parse_strict_decimal(self.allocation, "allocation", positive=True)
        assert alloc is not None
        require_contract(alloc <= ONE, "INVALID_ALLOCATION")
        require_contract(self.mode in ACTIVE_EXPOSURE_MODES, "INVALID_CHILD_MODE", self.mode)
        object.__setattr__(self, "allocation", alloc)


def _synthesize_composite_manifest(
    children: tuple[ActiveChildSpec, ...],
    *,
    strategy_id: str,
    strategy_version: str,
) -> CandidateManifestV2:
    all_symbols = tuple(sorted({s for c in children for s in c.loaded.manifest.symbols}))
    all_s2 = tuple(sorted({k for c in children for k in c.loaded.manifest.required_s2_series}))
    min_staleness = min(c.loaded.manifest.s2_max_staleness_ms for c in children)
    prim_cadences = {c.loaded.manifest.primary_cadence for c in children}
    act_cadences = {c.loaded.manifest.active_cadence for c in children}
    require_contract(len(prim_cadences) == 1, "INCOMPATIBLE_CHILD_PRIMARY_CADENCE")
    require_contract(len(act_cadences) == 1, "INCOMPATIBLE_CHILD_ACTIVE_CADENCE")

    warmup: dict[str, int] = {}
    for c in children:
        for frame, count in c.loaded.manifest.warmup_bars.items():
            warmup[frame] = max(warmup.get(frame, 0), int(count))

    max_gross = min(
        DEFAULT_MAX_GROSS_LEVERAGE,
        *(c.loaded.manifest.execution_profile.max_gross_leverage for c in children),
    )
    max_leg = min(
        DEFAULT_MAX_LEG_LEVERAGE,
        max_gross,
        *(c.loaded.manifest.execution_profile.max_leg_leverage for c in children),
    )
    exec_profile = ExecutionProfileSpecV2(
        profile_id="composite_netted_v4",
        netting_mode="unified_net",
        rounding_mode="ROUND_FLOOR",
        deadband_abs=min(c.loaded.manifest.execution_profile.deadband_abs for c in children),
        deadband_rel=min(c.loaded.manifest.execution_profile.deadband_rel for c in children),
        max_gross_leverage=max_gross,
        max_leg_leverage=max_leg,
        min_notional_aware=any(
            c.loaded.manifest.execution_profile.min_notional_aware for c in children
        ),
        step_round_aware=any(
            c.loaded.manifest.execution_profile.step_round_aware for c in children
        ),
        min_notional_buffer=max(
            c.loaded.manifest.execution_profile.min_notional_buffer for c in children
        ),
        btc_policy="allow" if "BTCUSDT" in all_symbols else "exclude",
        weight_quant=min(c.loaded.manifest.execution_profile.weight_quant for c in children),
    )
    # Rule C: strictest (minimum) catastrophe stop safety envelope across all active children.
    cat_stop = CatastropheStopSpecV2(
        floor_pct=min(c.loaded.manifest.catastrophe_stop.floor_pct for c in children),
        atr_24h_mult=min(c.loaded.manifest.catastrophe_stop.atr_24h_mult for c in children),
        max_distance_pct=min(c.loaded.manifest.catastrophe_stop.max_distance_pct for c in children),
        liquidation_safety_fraction=min(
            c.loaded.manifest.catastrophe_stop.liquidation_safety_fraction for c in children
        ),
    )
    gov = (
        "ELIGIBLE_ALLOWED"
        if all(c.loaded.manifest.governance_ceiling == "ELIGIBLE_ALLOWED" for c in children)
        else "SHADOW_ONLY"
    )
    params = {
        "children": [
            {
                "strategy_id": c.loaded.strategy_id,
                "strategy_version": c.loaded.strategy_version,
                "spec_sha256": c.loaded.spec_sha256,
                "artifact_sha256": c.loaded.artifact_sha256,
                "allocation": format_canonical_decimal(c.allocation) or "0",
            }
            for c in children
        ]
    }
    return CandidateManifestV2.build(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        plugin_module="quant_core.plugins.composite",
        plugin_class="CompositePortfolioPlugin",
        symbols=all_symbols,
        primary_cadence=next(iter(prim_cadences)),
        active_cadence=next(iter(act_cadences)),
        warmup_bars=warmup,
        required_s2_series=all_s2,
        s2_max_staleness_ms=min_staleness,
        parameters=params,
        execution_profile=exec_profile,
        catastrophe_stop=cat_stop,
        governance_ceiling=gov,
        artifact_sha256=compute_file_sha256(Path(__file__).resolve()),
        data_pins={},
    )


class CompositePortfolioPlugin:
    """Multi-strategy ABI-V4 composite with isolated child states, mode gates, and <=1.85x netting."""

    def __init__(
        self,
        children: Sequence[ActiveChildSpec],
        *,
        strategy_id: str = COMPOSITE_STRATEGY_ID,
        strategy_version: str = "1.0.0",
    ) -> None:
        require_contract(len(children) >= 1, "EMPTY_COMPOSITE_CHILDREN")
        ordered = tuple(sorted(children, key=lambda c: c.loaded.strategy_id))
        seen: set[str] = set()
        total_alloc = ZERO
        for child in ordered:
            sid = child.loaded.strategy_id
            require_contract(not _is_hold_id(sid), "STRATEGY_ON_HOLD", sid)
            require_contract(sid not in seen, "DUPLICATE_COMPOSITE_CHILD", sid)
            seen.add(sid)
            total_alloc += child.allocation
        require_contract(total_alloc <= ONE, "ALLOCATION_BUDGET_EXCEEDED", str(total_alloc))

        self._children: tuple[ActiveChildSpec, ...] = ordered
        self._children_by_id: dict[str, ActiveChildSpec] = {
            c.loaded.strategy_id: c for c in ordered
        }
        self._mode_overrides: dict[str, str] = {
            c.loaded.strategy_id: c.mode for c in ordered
        }
        self._manifest = _synthesize_composite_manifest(
            ordered,
            strategy_id=strategy_id,
            strategy_version=strategy_version,
        )

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._manifest

    @property
    def children(self) -> tuple[ActiveChildSpec, ...]:
        return self._children

    def child_by_id(self, strategy_id: str) -> ActiveChildSpec:
        if strategy_id not in self._children_by_id:
            raise KeyError(f"UNKNOWN_COMPOSITE_CHILD:{strategy_id}")
        return self._children_by_id[strategy_id]

    def get_child_modes(self, state: StrategyStateV2 | None = None) -> dict[str, str]:
        base = {c.loaded.strategy_id: self._mode_overrides[c.loaded.strategy_id] for c in self._children}
        if state is not None:
            stored = state.payload.get("child_modes")
            if isinstance(stored, Mapping):
                for sid in base:
                    if sid in self._mode_overrides and self._mode_overrides[sid] != self._children_by_id[sid].mode:
                        continue
                    mode = stored.get(sid)
                    if isinstance(mode, str) and mode in ACTIVE_EXPOSURE_MODES:
                        base[sid] = mode
        return base

    def set_child_mode(self, strategy_id: str, mode: str) -> None:
        if strategy_id not in self._children_by_id:
            raise ValueError(f"UNKNOWN_COMPOSITE_CHILD:{strategy_id}")
        if mode not in ACTIVE_EXPOSURE_MODES:
            raise ValueError(f"INVALID_CHILD_MODE:{mode}")
        self._mode_overrides[strategy_id] = mode

    def _encode_payload(
        self,
        *,
        child_states: Mapping[str, StrategyStateV2],
        virtual_weights: Mapping[str, Mapping[str, Decimal]],
        child_modes: Mapping[str, str],
        child_bar_counts: Mapping[str, int],
    ) -> dict[str, Any]:
        return {
            "child_states": {
                sid: child_states[sid].to_json() for sid in sorted(self._children_by_id)
            },
            "child_state_sha256": {
                sid: child_states[sid].state_sha256 for sid in sorted(self._children_by_id)
            },
            "virtual_weights": {
                sid: {
                    sym: format_canonical_decimal(virtual_weights[sid].get(sym, ZERO)) or "0"
                    for sym in self._manifest.symbols
                }
                for sid in sorted(self._children_by_id)
            },
            "child_modes": {
                sid: child_modes[sid] for sid in sorted(self._children_by_id)
            },
            "child_bar_counts": {
                sid: int(child_bar_counts.get(sid, 0)) for sid in sorted(self._children_by_id)
            },
        }

    def _decode_state(
        self, state: StrategyStateV2 | None
    ) -> tuple[
        dict[str, StrategyStateV2],
        dict[str, dict[str, Decimal]],
        dict[str, str],
        dict[str, int],
    ]:
        if state is None:
            state = self.initial_state(0)
        require_contract(isinstance(state, StrategyStateV2), "INVALID_STATE")
        require_contract(state.symbol == PORTFOLIO_STATE_SYMBOL, "PORTFOLIO_STATE_SYMBOL_MISMATCH")
        require_contract(state.spec_sha256 == self._manifest.spec_sha256, "STATE_SPEC_SHA_MISMATCH")
        payload = state.payload
        raw_child_states = payload["child_states"]
        raw_child_shas = payload["child_state_sha256"]
        raw_vw = payload["virtual_weights"]
        raw_modes = payload.get("child_modes", {})
        raw_counts = payload.get("child_bar_counts", {})

        child_states: dict[str, StrategyStateV2] = {}
        virtual_weights: dict[str, dict[str, Decimal]] = {}
        child_modes: dict[str, str] = {}
        child_bar_counts: dict[str, int] = {}
        for sid, child in sorted(self._children_by_id.items()):
            cs = StrategyStateV2.from_json(
                raw_child_states[sid],
                expected_sha256=raw_child_shas[sid],
            )
            require_contract(
                cs.strategy_id == child.loaded.strategy_id
                and cs.spec_sha256 == child.loaded.spec_sha256,
                "CHILD_STATE_IDENTITY_MISMATCH",
                sid,
            )
            child_states[sid] = cs
            vw_map: dict[str, Decimal] = {}
            for sym in self._manifest.symbols:
                d = parse_strict_decimal(raw_vw[sid].get(sym, "0"), f"virtual_weights[{sid}][{sym}]")
                assert d is not None
                vw_map[sym] = ZERO if d == ZERO else d
            virtual_weights[sid] = vw_map
            stored_mode = raw_modes.get(sid, child.mode)
            eff_mode = (
                self._mode_overrides[sid]
                if self._mode_overrides[sid] != child.mode
                else (stored_mode if stored_mode in ACTIVE_EXPOSURE_MODES else child.mode)
            )
            child_modes[sid] = eff_mode
            child_bar_counts[sid] = int(raw_counts.get(sid, cs.payload.get("bar_count", 0)))
        return child_states, virtual_weights, child_modes, child_bar_counts

    def initial_state(self, cycle_ms: int) -> StrategyStateV2:
        require_exact_int(cycle_ms, "cycle_ms", minimum=0)
        child_states = {
            c.loaded.strategy_id: c.loaded.plugin.initial_state(cycle_ms)
            for c in self._children
        }
        virtual_weights = {
            c.loaded.strategy_id: {sym: ZERO for sym in self._manifest.symbols}
            for c in self._children
        }
        child_modes = {
            c.loaded.strategy_id: self._mode_overrides[c.loaded.strategy_id]
            for c in self._children
        }
        child_bar_counts = {c.loaded.strategy_id: 0 for c in self._children}
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=cycle_ms,
            payload=self._encode_payload(
                child_states=child_states,
                virtual_weights=virtual_weights,
                child_modes=child_modes,
                child_bar_counts=child_bar_counts,
            ),
        )

    def hydrate_child_state(
        self,
        state: StrategyStateV2,
        strategy_id: str,
        child_state: StrategyStateV2,
        *,
        bar_count: int,
        updated_ms: int,
    ) -> StrategyStateV2:
        """Inject a causally warmed child state without altering sibling states or virtual_weights."""
        child = self.child_by_id(strategy_id)
        require_contract(
            child_state.strategy_id == child.loaded.strategy_id
            and child_state.spec_sha256 == child.loaded.spec_sha256,
            "CHILD_STATE_IDENTITY_MISMATCH",
            strategy_id,
        )
        child_states, virtual_weights, child_modes, child_bar_counts = self._decode_state(state)
        child_states[strategy_id] = child_state
        child_bar_counts[strategy_id] = int(bar_count)
        # Newly hydrated child keeps zero virtual weight until its first live rebalance cycle.
        virtual_weights[strategy_id] = {sym: ZERO for sym in self._manifest.symbols}
        return state.with_payload(
            self._encode_payload(
                child_states=child_states,
                virtual_weights=virtual_weights,
                child_modes=child_modes,
                child_bar_counts=child_bar_counts,
            ),
            updated_ms=max(state.updated_ms, int(updated_ms)),
        )

    def build_flatten_child_decision(
        self,
        state: StrategyStateV2 | None,
        *,
        strategy_id: str,
        decision_ms: int,
        transition_to_pause: bool = True,
    ) -> PortfolioTargetDecisionV2:
        """Zero one child's virtual contribution while keeping all sibling children untouched."""
        if strategy_id not in self._children_by_id:
            raise KeyError(f"UNKNOWN_COMPOSITE_CHILD:{strategy_id}")
        cur_state = state if state is not None else self.initial_state(decision_ms)
        child_states, virtual_weights, child_modes, child_bar_counts = self._decode_state(cur_state)
        virtual_weights[strategy_id] = {sym: ZERO for sym in self._manifest.symbols}
        next_mode = "PAUSE_NEW_ENTRIES" if transition_to_pause else "FLATTEN_AND_PAUSE"
        child_modes[strategy_id] = next_mode
        # Keep build_flatten_child_decision pure; callers commit set_child_mode() after rebalance succeeds.

        net_weights, scaled_virtual = _net_and_cap_weights(
            virtual_weights,
            symbols=self._manifest.symbols,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
            weight_quant=self._manifest.execution_profile.weight_quant,
        )
        next_state = cur_state.with_payload(
            self._encode_payload(
                child_states=child_states,
                virtual_weights=scaled_virtual,
                child_modes=child_modes,
                child_bar_counts=child_bar_counts,
            ),
            updated_ms=max(cur_state.updated_ms, decision_ms),
        )
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=decision_ms,
            target_weights=net_weights,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            catastrophe_stops={},
            execution_hint=ExecutionPolicyHint("TAKER"),
            next_state=next_state,
            diagnostics={
                "flattened_child": strategy_id,
                "child_modes": dict(sorted(child_modes.items())),
            },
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
        del positions  # Child strategies evaluate isolated virtual sub-portfolios.
        require_contract(isinstance(frame, CrossAssetFrameV2), "INVALID_FRAME")
        cur_state = state if state is not None else self.initial_state(0)
        child_states, prev_virtual, child_modes, child_bar_counts = self._decode_state(cur_state)
        eq_dec = parse_strict_decimal(equity_usdt, "equity_usdt", allow_none=True, positive=True)

        next_child_states: dict[str, StrategyStateV2] = {}
        next_virtual: dict[str, dict[str, Decimal]] = {}
        next_counts: dict[str, int] = {}
        next_modes: dict[str, str] = {}

        with localcontext() as ctx:
            ctx.prec = 40
            for child in self._children:
                sid = child.loaded.strategy_id
                child_eq = (eq_dec * child.allocation) if eq_dec is not None else None
                child_filters = (
                    {
                        s: filter_specs[s]
                        for s in child.loaded.manifest.symbols
                        if s in filter_specs
                    }
                    if filter_specs is not None
                    else None
                )
                child_dec = child.loaded.plugin.evaluate_portfolio_v2(
                    frame,
                    state=child_states[sid],
                    positions=None,
                    equity_usdt=child_eq,
                    filter_specs=child_filters,
                )
                c_next = child_dec.next_state or child_states[sid]
                next_child_states[sid] = c_next
                raw_bc = c_next.payload.get("bar_count")
                if isinstance(raw_bc, int):
                    next_counts[sid] = raw_bc
                else:
                    next_counts[sid] = child_bar_counts[sid] + 1

                mode = child_modes[sid]
                next_modes[sid] = mode
                c_vw: dict[str, Decimal] = {}
                for sym in self._manifest.symbols:
                    raw_w = child_dec.target_weights.get(sym, ZERO)
                    raw_alloc = child.allocation * raw_w
                    gated = _apply_mode_gate(mode, prev_virtual[sid].get(sym, ZERO), raw_alloc)
                    c_vw[sym] = ZERO if gated == ZERO else gated
                next_virtual[sid] = c_vw

        net_weights, scaled_virtual = _net_and_cap_weights(
            next_virtual,
            symbols=self._manifest.symbols,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
            weight_quant=self._manifest.execution_profile.weight_quant,
        )
        next_state = cur_state.with_payload(
            self._encode_payload(
                child_states=next_child_states,
                virtual_weights=scaled_virtual,
                child_modes=next_modes,
                child_bar_counts=next_counts,
            ),
            updated_ms=frame.cycle_ms,
        )
        # Rule C: emit catastrophe_stops={} so PortfolioRebalancer anchors net single-sided stops.
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.cycle_ms,
            target_weights=net_weights,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            catastrophe_stops={},
            execution_hint=ExecutionPolicyHint("TAKER"),
            next_state=next_state,
            diagnostics={
                "child_modes": dict(sorted(next_modes.items())),
                "child_allocations": {
                    c.loaded.strategy_id: format_canonical_decimal(c.allocation) or "0"
                    for c in self._children
                },
                "virtual_weights": {
                    sid: {
                        s: format_canonical_decimal(w) or "0"
                        for s, w in sorted(vw.items())
                        if w != ZERO
                    }
                    for sid, vw in sorted(scaled_virtual.items())
                },
                "child_bar_counts": dict(sorted(next_counts.items())),
            },
        )


def build_active_plugin(
    children: Sequence[ActiveChildSpec],
    *,
    strategy_id: str = COMPOSITE_STRATEGY_ID,
    strategy_version: str = "1.0.0",
) -> LoadedPortfolioPlugin | None:
    """Keep the single-strategy checkpoint identity when the worker pauses entries."""
    if not children:
        return None
    ordered = tuple(children)
    if (
        len(ordered) == 1
        and ordered[0].allocation == ONE
        and ordered[0].mode in ("ACTIVE", "PAUSE_NEW_ENTRIES")
    ):
        return ordered[0].loaded
    composite = CompositePortfolioPlugin(
        ordered,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
    )
    return LoadedPortfolioPlugin(
        manifest=composite.manifest_v2,
        plugin=composite,
        artifact_path=Path(__file__).resolve(),
        verified_spec_sha256=composite.manifest_v2.spec_sha256,
        verified_artifact_sha256=composite.manifest_v2.artifact_sha256,
        manifest_path=None,
        observation_mode="SIMULATION",
    )


__all__ = [
    "COMPOSITE_STRATEGY_ID",
    "ActiveChildSpec",
    "CompositePortfolioPlugin",
    "build_active_plugin",
]
