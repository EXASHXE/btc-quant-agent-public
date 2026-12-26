"""Causal warmup hydration from local HourlyFeatureCacheV2 + S2 cache (zero cold starts)."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.manifest_loader import LoadedPortfolioPlugin
from quant_core.plugins.composite import CompositePortfolioPlugin
from quant_core.portfolio_v2 import EXOGENOUS_S2_CONTEXT_KEY
from quant_core.strategy_contracts import HOUR_MS, StrategyContractError
from quant_core.strategy_v2 import CrossAssetFrameV2, StrategyStateV2

from ..exogenous_feed import CACHE_REL_PATH, load_exogenous_cache

FEATURE_CACHE_DB = "market_features_v2.sqlite"


class WarmupInsufficientError(StrategyContractError):
    """Fail-closed error raised when local cache lacks required contiguous warmup bars."""


def _child_bar_count(child_state: StrategyStateV2 | None) -> int:
    if child_state is None:
        return 0
    raw = child_state.payload.get("bar_count")
    return int(raw) if isinstance(raw, int) else 0


def _hydrate_single_child(
    *,
    state_root: Path,
    child: LoadedPortfolioPlugin,
    child_state: StrategyStateV2 | None,
    cutoff_ms: int,
    filter_specs: Mapping[str, Mapping[str, Decimal]] | None = None,
) -> tuple[StrategyStateV2, int, bool]:
    req_1h = int(child.manifest.warmup_bars.get("1h", 0))
    existing = _child_bar_count(child_state)
    if child_state is not None and existing >= req_1h:
        return child_state, existing, False
    if req_1h <= 0:
        st = child_state or child.plugin.initial_state(cutoff_ms)
        return st, existing, False

    db_path = Path(state_root) / FEATURE_CACHE_DB
    if not db_path.is_file():
        raise WarmupInsufficientError(
            "WARMUP_INSUFFICIENT",
            f"{child.strategy_id}: missing {FEATURE_CACHE_DB}",
        )
    start_open_ms = cutoff_ms - req_1h * HOUR_MS
    if start_open_ms < 0:
        raise WarmupInsufficientError(
            "WARMUP_INSUFFICIENT",
            f"{child.strategy_id}: invalid warmup window before epoch",
        )
    from ..feed_v2.store import HourlyFeatureCacheV2

    cache = HourlyFeatureCacheV2(db_path)
    bars_by_sym_map = cache.load_range_batch(child.manifest.symbols, start_open_ms, cutoff_ms)
    bars_input: dict[str, dict[str, tuple[Any, ...]]] = {}
    avail_mask: dict[str, dict[str, bool]] = {}
    for sym in child.manifest.symbols:
        sym_map = bars_by_sym_map.get(sym, {})
        window = cache._contiguous_window_from_map(
            sym_map, start_open_ms, req_1h, require_features=False
        )
        if window is None:
            raise WarmupInsufficientError(
                "WARMUP_INSUFFICIENT",
                f"{child.strategy_id}:{sym} has {len(sym_map)}/{req_1h} contiguous 1h bars ending {cutoff_ms}",
            )
        bars_input[sym] = {"1h": window}
        avail_mask[sym] = {"1h": True}

    init_state = child_state or child.plugin.initial_state(0)
    if child.manifest.required_s2_series:
        # Step bar-by-bar so every historical bar sees a strictly causal S2 snapshot (as_of_ms <= bar_end_ms).
        cache_path = Path(state_root) / CACHE_REL_PATH
        cache_doc = load_exogenous_cache(cache_path) if cache_path.is_file() else None
        from ..feed_v2.s2_binder import build_s2_snapshot_from_cache

        cur_state = init_state
        for bar_idx in range(req_1h):
            bar_end_ms = start_open_ms + (bar_idx + 1) * HOUR_MS
            s2_snap, _ = build_s2_snapshot_from_cache(
                cache_doc,
                as_of_ms=bar_end_ms,
                required_series=child.manifest.required_s2_series,
                max_staleness_ms=child.manifest.s2_max_staleness_ms,
            )
            step_bars = {
                sym: {"1h": (bars_input[sym]["1h"][bar_idx],)} for sym in child.manifest.symbols
            }
            step_frame = CrossAssetFrameV2(
                generation_id="0" * 64,
                cycle_ms=bar_end_ms,
                bar_cutoff_ms=bar_end_ms,
                symbols=tuple(child.manifest.symbols),
                evidence_lane="LOCAL_CACHE_WARMUP",
                source_origin=FEATURE_CACHE_DB,
                source_publication_sha256="0" * 64,
                bars=step_bars,
                availability_mask=avail_mask,
                context={EXOGENOUS_S2_CONTEXT_KEY: s2_snap.to_context_payload()},
            )
            decision = child.plugin.evaluate_portfolio_v2(
                step_frame,
                state=cur_state,
                positions=None,
                equity_usdt=None,
                filter_specs=filter_specs,
            )
            cur_state = decision.next_state or cur_state
        next_state = cur_state
    else:
        warmup_frame = CrossAssetFrameV2(
            generation_id="0" * 64,
            cycle_ms=cutoff_ms,
            bar_cutoff_ms=cutoff_ms,
            symbols=tuple(child.manifest.symbols),
            evidence_lane="LOCAL_CACHE_WARMUP",
            source_origin=FEATURE_CACHE_DB,
            source_publication_sha256="0" * 64,
            bars=bars_input,
            availability_mask=avail_mask,
            context={},
        )
        decision = child.plugin.evaluate_portfolio_v2(
            warmup_frame,
            state=init_state,
            positions=None,
            equity_usdt=None,
            filter_specs=filter_specs,
        )
        next_state = decision.next_state or init_state
    return next_state, max(req_1h, _child_bar_count(next_state)), True


def hydrate_active_plugin_warmup(
    *,
    state_root: Path,
    loaded: LoadedPortfolioPlugin,
    state: StrategyStateV2 | None,
    as_of_ms: int,
    filter_specs: Mapping[str, Mapping[str, Decimal]] | None = None,
) -> tuple[StrategyStateV2, dict[str, Any]]:
    """Hydrate any cold active child causally from local feature + S2 caches over [as_of-warmup, as_of)."""
    cutoff_ms = (int(as_of_ms) // HOUR_MS) * HOUR_MS
    if cutoff_ms < HOUR_MS:
        raise WarmupInsufficientError("WARMUP_INSUFFICIENT", f"invalid cutoff_ms={cutoff_ms}")

    plugin = loaded.plugin
    if isinstance(plugin, CompositePortfolioPlugin):
        cur_state = state or plugin.initial_state(0)
        child_states, _vw, _modes, child_counts = plugin._decode_state(cur_state)
        report: dict[str, Any] = {}
        updated_state = cur_state
        for child in plugin.children:
            sid = child.loaded.strategy_id
            req_1h = int(child.loaded.manifest.warmup_bars.get("1h", 0))
            cs = child_states[sid]
            have_bars = max(child_counts.get(sid, 0), _child_bar_count(cs))
            if have_bars >= req_1h:
                report[sid] = {"hydrated": False, "bars": have_bars, "required": req_1h}
                continue
            warm_cs, new_bars, did_hydrate = _hydrate_single_child(
                state_root=state_root,
                child=child.loaded,
                child_state=cs,
                cutoff_ms=cutoff_ms,
                filter_specs=(
                    {
                        s: filter_specs[s]
                        for s in child.loaded.manifest.symbols
                        if s in filter_specs
                    }
                    if filter_specs is not None
                    else None
                ),
            )
            updated_state = plugin.hydrate_child_state(
                updated_state,
                sid,
                warm_cs,
                bar_count=new_bars,
                updated_ms=cutoff_ms,
            )
            report[sid] = {"hydrated": did_hydrate, "bars": new_bars, "required": req_1h}
        return updated_state, report

    req_1h = int(loaded.manifest.warmup_bars.get("1h", 0))
    warm_state, new_bars, did_hydrate = _hydrate_single_child(
        state_root=state_root,
        child=loaded,
        child_state=state,
        cutoff_ms=cutoff_ms,
        filter_specs=filter_specs,
    )
    return warm_state, {
        loaded.strategy_id: {"hydrated": did_hydrate, "bars": new_bars, "required": req_1h}
    }


def latest_cached_cutoff_ms(state_root: Path, *, max_ms: int | None = None) -> int | None:
    """Return latest completed hourly bar end_ms present in local HourlyFeatureCacheV2."""
    from ..feed_v2.store import HourlyFeatureCacheV2

    db_path = Path(state_root) / FEATURE_CACHE_DB
    if not db_path.is_file():
        return None
    cache = HourlyFeatureCacheV2(db_path)
    with cache.read_session() as db:
        if max_ms is not None:
            row = db.execute(
                "SELECT max(end_ms) FROM hourly_feature_bars_v2 WHERE end_ms <= ?",
                (int(max_ms),),
            ).fetchone()
        else:
            row = db.execute("SELECT max(end_ms) FROM hourly_feature_bars_v2").fetchone()
    return int(row[0]) if row and row[0] is not None else None


def plugin_needs_warmup(
    loaded: LoadedPortfolioPlugin,
    state: StrategyStateV2 | None,
    *,
    hydrated_single_spec: str | None = None,
) -> bool:
    plugin = loaded.plugin
    if isinstance(plugin, CompositePortfolioPlugin):
        cur_state = state or plugin.initial_state(0)
        child_states, _vw, _modes, child_counts = plugin._decode_state(cur_state)
        for child in plugin.children:
            sid = child.loaded.strategy_id
            req_1h = int(child.loaded.manifest.warmup_bars.get("1h", 0))
            if max(child_counts.get(sid, 0), _child_bar_count(child_states[sid])) < req_1h:
                return True
        return False
    if hydrated_single_spec == loaded.spec_sha256 and state is not None:
        return False
    req_1h = int(loaded.manifest.warmup_bars.get("1h", 0))
    return _child_bar_count(state) < req_1h


__all__ = [
    "FEATURE_CACHE_DB",
    "WarmupInsufficientError",
    "hydrate_active_plugin_warmup",
    "latest_cached_cutoff_ms",
    "plugin_needs_warmup",
]
