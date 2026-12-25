"""Pure-stdlib ABI-V4 PortfolioPluginV2 implementation for SPACK2 3M 5-sleeve portfolios.

Zero third-party imports, zero quant_research imports, zero filesystem/network/clock I/O.
Strict binary-float rejection at every ABI-V4 boundary.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from ..portfolio_v2 import (
    EXOGENOUS_S2_CONTEXT_KEY,
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    PortfolioTargetDecisionV2,
    S2SnapshotV2,
)
from ..strategy_contracts import require_contract, require_exact_int, require_symbol
from ..strategy_v2 import (
    ONE,
    ZERO,
    CrossAssetFrameV2,
    ExecutionPolicyHint,
    StrategyStateV2,
    format_canonical_decimal,
    parse_strict_decimal,
)
from .sp2_portfolio_core import (
    BarFeaturesInput,
    SP2PortfolioEngine,
    aggregate_5m_bars_for_hour,
    compute_gk_from_ohlc,
    quantize_row_down_zero_tolerance,
)


def _bar_attr(bar: Any, name: str, default: Any = None) -> Any:
    if isinstance(bar, Mapping):
        return bar.get(name, default)
    return getattr(bar, name, default)


def _parse_optional_bar_float(
    value: Any,
    field_name: str,
    *,
    nonnegative: bool = False,
) -> float:
    parsed = parse_strict_decimal(
        value, field_name, allow_none=True, nonnegative=nonnegative
    )
    return float(parsed) if parsed is not None else math.nan


def _parse_filter_specs(
    raw: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, dict[str, Decimal]] | None:
    if raw is None:
        return None
    require_contract(isinstance(raw, Mapping), "INVALID_FILTER_SPECS")
    clean: dict[str, dict[str, Decimal]] = {}
    for sym, spec in sorted(raw.items()):
        s = require_symbol(sym)
        require_contract(isinstance(spec, Mapping), "INVALID_SYMBOL_FILTER_SPEC", s)
        raw_step = spec.get("step_size", spec.get("lot_step"))
        raw_minn = spec.get("min_notional")
        step_d = parse_strict_decimal(raw_step, f"filter_specs[{s}].step_size", positive=True)
        minn_d = parse_strict_decimal(raw_minn, f"filter_specs[{s}].min_notional", nonnegative=True)
        assert step_d is not None and minn_d is not None
        clean[s] = {"step_size": step_d, "min_notional": minn_d}
    return clean


def _validate_positions(positions: Mapping[str, Any] | None) -> dict[str, Decimal] | None:
    if positions is None:
        return None
    require_contract(isinstance(positions, Mapping), "INVALID_POSITIONS")
    clean: dict[str, Decimal] = {}
    for sym, qty in sorted(positions.items()):
        s = require_symbol(sym)
        q = parse_strict_decimal(qty, f"positions[{s}]")
        assert q is not None
        clean[s] = q
    return clean


def _extract_bar_features(
    bar: Any,
    *,
    frame_available: bool,
    bars_5m: Sequence[Any],
    sym_state: dict[str, Any],
) -> BarFeaturesInput:
    open_ms = int(_bar_attr(bar, "open_ms"))
    end_ms = int(_bar_attr(bar, "end_ms", _bar_attr(bar, "close_ms")))
    trad_flag = _bar_attr(bar, "tradable", True)
    require_contract(type(trad_flag) is bool, "INVALID_BAR_TRADABLE")
    tradable = bool(trad_flag and frame_available)

    o_d = parse_strict_decimal(_bar_attr(bar, "open"), "bar.open", positive=True)
    h_d = parse_strict_decimal(_bar_attr(bar, "high"), "bar.high", positive=True)
    l_d = parse_strict_decimal(_bar_attr(bar, "low"), "bar.low", positive=True)
    c_d = parse_strict_decimal(_bar_attr(bar, "close"), "bar.close", positive=True)
    assert o_d is not None and h_d is not None and l_d is not None and c_d is not None

    if not tradable:
        return BarFeaturesInput(
            open_ms=open_ms,
            end_ms=end_ms,
            tradable=False,
            open=math.nan,
            high=math.nan,
            low=math.nan,
            close=math.nan,
            quote_volume=math.nan,
            taker_buy_vol=math.nan,
            taker_sell_vol=math.nan,
            rv_5m=math.nan,
            up_rv_5m=math.nan,
            dn_rv_5m=math.nan,
            gk_5m=math.nan,
            prem_mean=math.nan,
        )

    qv = _parse_optional_bar_float(_bar_attr(bar, "quote_volume"), "bar.quote_volume", nonnegative=True)
    tb = _parse_optional_bar_float(_bar_attr(bar, "taker_buy_volume"), "bar.taker_buy_volume", nonnegative=True)
    ts_raw = _bar_attr(bar, "taker_sell_volume")
    if ts_raw is None:
        vol_raw = _bar_attr(bar, "volume")
        vol_f = _parse_optional_bar_float(vol_raw, "bar.volume", nonnegative=True)
        ts = max(0.0, vol_f - tb) if (math.isfinite(vol_f) and math.isfinite(tb)) else math.nan
    else:
        ts = _parse_optional_bar_float(ts_raw, "bar.taker_sell_volume", nonnegative=True)

    rv = _parse_optional_bar_float(_bar_attr(bar, "rv_5m"), "bar.rv_5m", nonnegative=True)
    up_rv = _parse_optional_bar_float(_bar_attr(bar, "up_rv_5m"), "bar.up_rv_5m", nonnegative=True)
    dn_rv = _parse_optional_bar_float(_bar_attr(bar, "dn_rv_5m"), "bar.dn_rv_5m", nonnegative=True)
    prem = _parse_optional_bar_float(_bar_attr(bar, "prem_mean"), "bar.prem_mean", nonnegative=False)

    # Priority 1: explicit gk_5m on bar or bar.source["gk_5m"] (rejecting binary floats).
    src = _bar_attr(bar, "source", None)
    raw_gk = _bar_attr(bar, "gk_5m", None)
    if raw_gk is None and isinstance(src, Mapping):
        raw_gk = src.get("gk_5m")
    gk = _parse_optional_bar_float(raw_gk, "bar.gk_5m", nonnegative=True)

    # Priority 2: exact 5m->1h aggregation if 5m bars cover this hour and any hf feature is absent.
    if bars_5m and (
        not math.isfinite(gk)
        or not math.isfinite(rv)
        or not math.isfinite(up_rv)
        or not math.isfinite(dn_rv)
    ):
        a_rv, a_up, a_dn, a_gk, next_oms, next_c = aggregate_5m_bars_for_hour(
            bars_5m,
            open_ms,
            end_ms,
            sym_state.get("last_5m_open_ms"),
            sym_state.get("last_5m_close", math.nan),
        )
        sym_state["last_5m_open_ms"] = next_oms
        sym_state["last_5m_close"] = next_c
        if not math.isfinite(rv):
            rv = a_rv
        if not math.isfinite(up_rv):
            up_rv = a_up
        if not math.isfinite(dn_rv):
            dn_rv = a_dn
        if not math.isfinite(gk):
            gk = a_gk

    # Priority 3: deterministic 1h OHLC Garman-Klass fallback if neither source.gk_5m nor 5m bars exist.
    o_f, h_f, l_f, c_f = float(o_d), float(h_d), float(l_d), float(c_d)
    if not math.isfinite(gk):
        gk = compute_gk_from_ohlc(o_f, h_f, l_f, c_f)

    return BarFeaturesInput(
        open_ms=open_ms,
        end_ms=end_ms,
        tradable=True,
        open=o_f,
        high=h_f,
        low=l_f,
        close=c_f,
        quote_volume=qv,
        taker_buy_vol=tb,
        taker_sell_vol=ts,
        rv_5m=rv,
        up_rv_5m=up_rv,
        dn_rv_5m=dn_rv,
        gk_5m=gk,
        prem_mean=prem,
    )


class SP2PortfolioPlugin:
    """ABI-V4 PortfolioPluginV2 wrapping SP2PortfolioEngine with restart-safe state."""

    def __init__(self, manifest: CandidateManifestV2) -> None:
        require_contract(isinstance(manifest, CandidateManifestV2), "INVALID_MANIFEST")
        self._manifest = manifest
        self._engine = SP2PortfolioEngine(
            symbols=manifest.symbols,
            parameters=manifest.parameters,
            execution_profile=manifest.execution_profile,
            s2_max_staleness_ms=manifest.s2_max_staleness_ms,
        )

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
            payload=self._engine.serialize_state(self._engine.fresh_state_dict()),
        )

    def _compute_catastrophe_stops(
        self,
        target_weights: Mapping[str, Decimal],
        st: Mapping[str, Any],
    ) -> dict[str, Decimal]:
        gross = sum((abs(w) for w in target_weights.values()), ZERO)
        lev = max(ONE, gross)
        stops: dict[str, Decimal] = {}
        for sym in self._manifest.symbols:
            w = target_weights[sym]
            if w == ZERO:
                continue
            raw_px = st["last_close"].get(sym)
            if raw_px is None:
                continue
            ref_px = parse_strict_decimal(
                Decimal(raw_px) if type(raw_px) is str else raw_px,
                f"last_close[{sym}]",
                positive=True,
            )
            assert ref_px is not None
            raw_atr = st["last_atr_24h"].get(sym)
            atr_d = (
                parse_strict_decimal(
                    Decimal(raw_atr) if type(raw_atr) is str else raw_atr,
                    f"last_atr_24h[{sym}]",
                    nonnegative=True,
                )
                if raw_atr is not None
                else None
            )
            stops[sym] = self._manifest.catastrophe_stop.compute_stop_price(
                side=1 if w > ZERO else -1,
                reference_px=ref_px,
                atr_24h=atr_d,
                leverage=lev,
            )
        return stops

    def evaluate_portfolio_v2(
        self,
        frame: CrossAssetFrameV2,
        *,
        state: StrategyStateV2 | None = None,
        positions: Mapping[str, Decimal] | None = None,
        equity_usdt: Decimal | None = None,
        filter_specs: Mapping[str, Mapping[str, Decimal]] | None = None,
    ) -> PortfolioTargetDecisionV2:
        require_contract(isinstance(frame, CrossAssetFrameV2), "INVALID_FRAME")
        m = self._manifest
        for sym in m.symbols:
            require_contract(sym in frame.symbols, "MISSING_DECLARED_SYMBOL", sym)

        _validate_positions(positions)
        eq_dec = parse_strict_decimal(equity_usdt, "equity_usdt", allow_none=True, positive=True)
        clean_filters = _parse_filter_specs(filter_specs)

        cur_state = state if state is not None else self.initial_state(0)
        require_contract(isinstance(cur_state, StrategyStateV2), "INVALID_STATE")
        require_contract(cur_state.strategy_id == m.strategy_id, "STATE_STRATEGY_ID_MISMATCH")
        require_contract(
            cur_state.strategy_version == m.strategy_version, "STATE_STRATEGY_VERSION_MISMATCH"
        )
        require_contract(cur_state.spec_sha256 == m.spec_sha256, "STATE_SPEC_SHA_MISMATCH")
        require_contract(cur_state.symbol == PORTFOLIO_STATE_SYMBOL, "PORTFOLIO_STATE_SYMBOL_MISMATCH")
        require_contract(cur_state.updated_ms <= frame.cycle_ms, "FUTURE_STATE_TIMESTAMP")

        s2_snapshot: S2SnapshotV2 | None = None
        if EXOGENOUS_S2_CONTEXT_KEY in frame.context:
            s2_snapshot = S2SnapshotV2.from_context_payload(frame.context)
            if s2_snapshot is not None:
                require_contract(
                    s2_snapshot.as_of_ms <= frame.bar_cutoff_ms, "FUTURE_S2_SNAPSHOT"
                )

        st = self._engine.deserialize_state(cur_state.payload)
        last_end_ms: int | None = st["last_end_ms"]

        # Index all unprocessed 1h bars across declared symbols in chronological order.
        bar_maps: dict[str, dict[int, Any]] = {}
        pending_times_set: set[int] = set()
        for sym in m.symbols:
            seq_1h = frame.bars.get(sym, {}).get("1h", ())
            smap: dict[int, Any] = {}
            for bar in seq_1h:
                ems = int(_bar_attr(bar, "end_ms", _bar_attr(bar, "close_ms")))
                if last_end_ms is None or ems > last_end_ms:
                    smap[ems] = bar
                    pending_times_set.add(ems)
            bar_maps[sym] = smap

        pending_times = sorted(pending_times_set)
        diag: dict[str, Any] = {}
        target_weights: dict[str, Decimal]

        if not pending_times:
            # No new closed 1h bar since last evaluation (e.g. intra-hour 5m check): hold latched targets.
            raw_last = {s: st["last_target_weights"][s] for s in m.symbols}
            target_weights = quantize_row_down_zero_tolerance(
                raw_last,
                max_leg_leverage=m.execution_profile.max_leg_leverage,
                max_gross_leverage=m.execution_profile.max_gross_leverage,
                weight_quant=m.execution_profile.weight_quant,
            )
            gross_dec = sum((abs(w) for w in target_weights.values()), ZERO)
            diag = {
                "bar_count": int(st["bar_count"]),
                "last_end_ms": st["last_end_ms"],
                "gross_leverage": format_canonical_decimal(gross_dec) or "0",
                "off_cadence_hold": True,
            }
        else:
            for t_ms in pending_times:
                bars_by_sym: dict[str, BarFeaturesInput] = {}
                for sym in m.symbols:
                    bar = bar_maps[sym].get(t_ms)
                    if bar is None:
                        continue
                    avail_flags = frame.availability_mask.get(sym)
                    frame_avail = (
                        True if avail_flags is None else bool(avail_flags.get("1h", True))
                    )
                    bars_5m = frame.bars.get(sym, {}).get("5m", ())
                    bars_by_sym[sym] = _extract_bar_features(
                        bar,
                        frame_available=frame_avail,
                        bars_5m=bars_5m,
                        sym_state=st["sym"][sym],
                    )
                target_weights, diag = self._engine.step_bar(
                    st,
                    t_ms,
                    bars_by_sym,
                    s2_snapshot=s2_snapshot,
                    ref_cap_usdt=eq_dec,
                    filter_specs=clean_filters,
                )

        stops = self._compute_catastrophe_stops(target_weights, st)
        diag["active_symbols"] = [s for s in m.symbols if target_weights[s] != ZERO]
        diag["n_stops"] = len(stops)

        next_state = cur_state.with_payload(
            self._engine.serialize_state(st),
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
            diagnostics=diag,
        )


__all__ = ["SP2PortfolioPlugin"]
