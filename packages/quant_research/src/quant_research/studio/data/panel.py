"""Decision-only, release-aligned panels. Execution prices never join the SDK mapping."""

from dataclasses import replace
from types import MappingProxyType

import numpy as np

from ...step4.dev_loader import (
    CANONICAL_SCHEMA_BINDINGS,
    get_manifest_digest,
    load_scoped_dev_dataset,
)
from ...step4.universe import hard_ceiling_for_symbol
from ...step4.workbench.panel_store import CausalPanel as MarketPanel
from ...step4.workbench.panel_store import load_panel as base_panel
from ...step4.workbench.panel_store import scoped
from .digest import sha256_json
from .exogenous import load_exogenous_bundle
from .market import _cached, admit, cache_writer

# (dataset, market_type, frame, physical_col, schema_binding_key)
FEED_SPECS = MappingProxyType(
    {
        "mark": ("mark_klines", "perp", "5m", "close", "perp_mark_klines_5m"),
        "spot": ("klines", "spot", "5m", "close", "spot_klines_5m"),
        "oi": ("oi_metrics", "perp", "5m", "sum_open_interest", "perp_oi_metrics_5m"),
        "funding": ("funding", "perp", "settlement", "funding_rate", "perp_funding_settlement"),
        # Light S1 opt-in exposure of existing local Binance fields admitted by dev_loader.py
        "taker_buy_volume": ("klines", "perp", "5m", "taker_buy_volume", "perp_klines_5m"),
        "taker_sell_volume": ("klines", "perp", "5m", "taker_sell_volume", "perp_klines_5m"),
        "spot_taker_buy_volume": ("klines", "spot", "5m", "taker_buy_volume", "spot_klines_5m"),
        "spot_taker_sell_volume": ("klines", "spot", "5m", "taker_sell_volume", "spot_klines_5m"),
        "prem_mean": ("premium_klines", "perp", "5m", "close", "perp_premium_klines_5m"),
        "oi_value_usdt": (
            "oi_metrics",
            "perp",
            "5m",
            "sum_open_interest_value",
            "perp_oi_metrics_5m",
        ),
        "count_long_short_ratio": (
            "oi_metrics",
            "perp",
            "5m",
            "count_long_short_ratio",
            "perp_oi_metrics_5m",
        ),
        "taker_ls_vol_ratio": (
            "oi_metrics",
            "perp",
            "5m",
            "sum_taker_long_short_vol_ratio",
            "perp_oi_metrics_5m",
        ),
    }
)


def feed_provenance(feeds=()):
    """Return immutable provenance flags (including unverified_latency) for requested feeds."""
    out = {}
    for feed in feeds:
        dataset, market, frame, col, schema_key = FEED_SPECS[feed]
        binding = CANONICAL_SCHEMA_BINDINGS[schema_key]
        verified = bool(binding.signal_release_verified)
        out[feed] = MappingProxyType(
            {
                "dataset": dataset,
                "market_type": market,
                "frame": frame,
                "column": col,
                "schema_key": schema_key,
                "avail_semantics": binding.avail_semantics,
                "signal_release_verified": verified,
                "unverified_latency": not verified,
            }
        )
    return MappingProxyType(out)


def load_panel(
    symbols,
    clock,
    window,
    cache=None,
    feeds=(),
    *,
    exogenous_root=None,
    exogenous_series=(),
    include_calendar=False,
    exogenous_max_staleness_hours=None,
):
    root = admit(symbols, window, cache)
    bound = scoped(symbols, window)
    with cache_writer(root):
        panel = base_panel(symbols, clock, window, cache_dir=cache)
    exog = None
    if exogenous_series or include_calendar:
        exog = load_exogenous_bundle(
            panel.decision_ms,
            exogenous_root=exogenous_root,
            series=tuple(exogenous_series),
            include_calendar=include_calendar,
            max_staleness_hours=exogenous_max_staleness_hours,
        )
    decision = {}
    for sym, raw in panel.decision.items():
        d = dict(raw)
        ceiling = hard_ceiling_for_symbol(sym)
        d["tradable"] = np.isfinite(d["close"]) & (d["close"] > 0)
        if ceiling is not None:
            d["tradable"] &= panel.decision_ms < ceiling
        for feed in feeds:
            dataset, market, frame, value, _ = FEED_SPECS[feed]

            def load(sym=sym, dataset=dataset, market=market, frame=frame, value=value):
                return load_scoped_dev_dataset(
                    bound, sym, dataset, market_type=market, frame=frame, columns=[value]
                )

            src = _cached(root, sym, (bound.start_ms, bound.end_ms), "panel_" + feed, load)
            src = src.sort_values("available_ms").drop_duplicates("available_ms", keep=False)
            idx = src.available_ms.searchsorted(panel.decision_ms, side="right") - 1
            d[feed] = np.full(len(idx), np.nan)
            valid = idx >= 0
            d[feed][valid] = src[value].to_numpy()[idx[valid]]
        if exog is not None:
            for name, bundle in exog["series"].items():
                d[f"exog_{name}"] = bundle["value"]
                d[f"exog_{name}_age_h"] = bundle["age_hours"]
                d[f"exog_{name}_avail"] = bundle["available"]
            for cname, arr in exog["calendar"].items():
                d[f"cal_{cname}"] = arr
        for a in d.values():
            a.flags.writeable = False
        decision[sym] = MappingProxyType(d)
    fp = (
        sha256_json([panel.fingerprint, feeds, exog["fingerprint"]])
        if exog is not None
        else sha256_json([panel.fingerprint, feeds])
    )
    out = replace(panel, decision=MappingProxyType(decision), fingerprint=fp)
    object.__setattr__(out, "feed_provenance", feed_provenance(feeds))
    object.__setattr__(out, "manifest_sha256", get_manifest_digest())
    if exog is not None:
        object.__setattr__(out, "exogenous_provenance", exog["provenance"])
    return out


__all__ = ["FEED_SPECS", "MarketPanel", "feed_provenance", "load_panel"]
