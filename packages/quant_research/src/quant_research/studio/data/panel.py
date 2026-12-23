"""Decision-only, release-aligned panels. Execution prices never join the SDK mapping."""

from dataclasses import replace
from types import MappingProxyType

import numpy as np

from ...step4.dev_loader import load_scoped_dev_dataset
from ...step4.universe import hard_ceiling_for_symbol
from ...step4.workbench.panel_store import CausalPanel as MarketPanel
from ...step4.workbench.panel_store import load_panel as base_panel
from ...step4.workbench.panel_store import scoped
from . import sha256_json
from .market import _cached, admit


def load_panel(symbols, clock, window, cache=None, feeds=()):
    root = admit(symbols, window, cache)
    bound = scoped(symbols, window)
    panel = base_panel(symbols, clock, window, cache_dir=cache)
    decision = {}
    for sym, raw in panel.decision.items():
        d = dict(raw)
        ceiling = hard_ceiling_for_symbol(sym)
        d["tradable"] = np.isfinite(d["close"]) & (d["close"] > 0)
        if ceiling is not None:
            d["tradable"] &= panel.decision_ms < ceiling
        for feed in feeds:
            dataset, market, frame, value = {
                "mark": ("mark_klines", "perp", "5m", "close"),
                "spot": ("klines", "spot", "5m", "close"),
                "oi": ("oi_metrics", "perp", "5m", "sum_open_interest"),
                "funding": ("funding", "perp", "settlement", "funding_rate"),
            }[feed]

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
        for a in d.values():
            a.flags.writeable = False
        decision[sym] = MappingProxyType(d)
    return replace(
        panel,
        decision=MappingProxyType(decision),
        fingerprint=sha256_json([panel.fingerprint, feeds]),
    )


__all__ = ["MarketPanel", "load_panel"]
