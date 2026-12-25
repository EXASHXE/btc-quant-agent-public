"""Completed UTC bars and isolated, ex-post execution labels."""

import hashlib
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType as proxy

import numpy as np
import pandas as pd

from ..dev_loader import (
    AuthorizedCacheGate,
    ConsumedDevScope,
    canonical_schema_registry_digest,
    compute_panel_cache_key,
    get_manifest_digest,
    load_scoped_dev_dataset,
)
from ..lanes.common.eval_harness import (
    V2_BAR_FRAMES_MS,
    build_causal_bars_v2,
    build_funding_ledger_v2,
)
from ..universe import assert_dev_24_symbol
from .hygiene import digest

CLOCK_MS = V2_BAR_FRAMES_MS
DEV = (1638316800000, 1775001600000)
STEP = 300000


def check_window(window):
    if not DEV[0] <= window[0] < window[1] <= DEV[1]:
        raise ValueError("outside safe DEV")
    return window


def _freeze(mapping):
    for row in mapping.values():
        for a in row.values():
            a.flags.writeable = False
    return proxy({s: proxy(row) for s, row in mapping.items()})


def _hash(frame):
    return hashlib.sha256(
        pd.util.hash_pandas_object(frame, index=False).values.tobytes()
        + str(tuple(frame.columns)).encode()
    ).hexdigest()


@dataclass(frozen=True)
class CausalPanel:
    decision: dict
    execution: dict
    clock: str
    fingerprint: str
    decision_ms: np.ndarray
    window: tuple

    @classmethod
    def from_frames(
        cls, frames, decision_clock="1h", window=DEV, *, funding=None, premiums=None, cache_dir=None
    ):
        start, end = check_window(window)
        step = CLOCK_MS[decision_clock]
        axis = np.arange(-(-start // step) * step, end, step, dtype=np.int64)
        if not len(axis) or not frames:
            raise ValueError("empty panel")
        if cache_dir and Path(cache_dir).is_symlink():
            raise ValueError("symlink cache root")
        axis.flags.writeable = False
        keys = []
        for sym, raw in frames.items():
            assert_dev_24_symbol(sym)
            if (raw.open_ms >= DEV[1]).any() or ("symbol" in raw and not raw.symbol.eq(sym).all()):
                raise ValueError("invalid source scope")
            for feed, ts in ((funding, "funding_time_ms"), (premiums, "open_ms")):
                frame = (feed or {}).get(sym)
                if (
                    frame is not None
                    and not frame.empty
                    and (
                        (ts in frame and (frame[ts] >= DEV[1]).any())
                        or ("available_ms" in frame and (frame.available_ms >= 1777593600000).any())
                    )
                ):
                    raise ValueError("invalid auxiliary feed scope")
            keys.append(
                (
                    sym,
                    _hash(raw),
                    _hash((funding or {}).get(sym, pd.DataFrame())),
                    _hash((premiums or {}).get(sym, pd.DataFrame())),
                )
            )
        fingerprint = digest([_hash_code(), keys, window, decision_clock])
        root = Path(cache_dir) / fingerprint if cache_dir else None
        if root and root.is_dir():
            return cls._read(root, frames, decision_clock, window)
        decision, execution = {}, {}
        for sym, raw in frames.items():
            bars = build_causal_bars_v2(raw, decision_clock)
            valid = bars.bar_valid.eq(True) & (bars.available_ms <= bars.close_ms)
            b = bars.loc[valid].set_index("close_ms").reindex(axis)
            d = {
                k: b[k].to_numpy(dtype=float)
                for k in ("open", "high", "low", "close", "volume", "available_ms")
                if k in b
            }
            c = pd.Series(d["close"])
            h, l = pd.Series(d["high"]), pd.Series(d["low"])
            o = pd.Series(d["open"])
            for n in (1, 4, 24, 96):
                d[f"ret_{n}"] = c.pct_change(n, fill_method=None).to_numpy()
            d["rv_24"] = pd.Series(d["ret_1"]).rolling(24).std().to_numpy()
            d["gk_vol"] = np.sqrt(
                (0.5 * np.log(h / l) ** 2 - (2 * np.log(2) - 1) * np.log(c / o) ** 2)
                .rolling(24)
                .mean()
                .clip(lower=0)
            ).to_numpy()
            d["atr_14"] = (
                (np.maximum(h, c.shift()) - np.minimum(l, c.shift())).rolling(14).mean().to_numpy()
            )
            d["er"] = (
                c.diff(24).abs() / c.diff().abs().rolling(24).sum().replace(0, np.nan)
            ).to_numpy()
            d["clv"] = ((2 * c - h - l) / (h - l).replace(0, np.nan)).to_numpy()
            d["decision_ms"] = axis
            premium = (premiums or {}).get(sym)
            d["premium_24h"] = np.full(len(axis), np.nan)
            if premium is not None and len(premium):
                pub = premium.available_ms.clip(lower=premium.close_ms)
                series = pd.Series(
                    premium.close.to_numpy(), index=pd.to_datetime(pub, unit="ms")
                ).sort_index()
                idx = pd.to_datetime(axis, unit="ms")
                series = series[~series.index.duplicated(keep=False)]
                d["premium_24h"] = (
                    series.reindex(series.index.union(idx))
                    .rolling("24h")
                    .mean()
                    .reindex(idx)
                    .to_numpy()
                )
            decision[sym] = d
            x = (
                raw.loc[~raw.open_ms.duplicated(keep=False)]
                .set_index("open_ms")
                .reindex(axis + STEP)
            )
            x.loc[axis + STEP >= end, ["open", "volume"]] = np.nan
            f = (funding or {}).get(sym)
            rates = np.zeros(len(axis))
            if f is not None and len(f):
                i = np.searchsorted(axis + STEP, f.funding_time_ms, side="left") - 1
                ok = (i >= 0) & (f.funding_time_ms.to_numpy() < end)
                np.add.at(rates, i[ok], f.funding_rate.to_numpy()[ok])
            execution[sym] = {
                "next_5m_open": x.open.to_numpy(float),
                "next_5m_vol": x.volume.to_numpy(float),
                "funding": rates,
            }
        rs = pd.DataFrame({s: d["ret_1"] for s, d in decision.items()})
        btc = rs.get("BTCUSDT", pd.Series(np.nan, index=rs.index))
        breadth = (rs.gt(0).where(rs.notna()).mean(axis=1)).to_numpy(float)
        for s, d in decision.items():
            beta = rs[s].rolling(96).cov(btc) / btc.rolling(96).var().replace(0, np.nan)
            d.update(
                beta=beta.to_numpy(), residual=(rs[s] - beta * btc).to_numpy(), breadth=breadth
            )
        if root:
            root.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
                for kind, tbl in (("d", decision), ("x", execution)):
                    for sym, row in tbl.items():
                        for name, a in row.items():
                            np.save(Path(tmp) / f"{sym}.{kind}.{name}.npy", a, allow_pickle=False)
                if not root.exists():
                    os.rename(tmp, root)
            return cls._read(root, frames, decision_clock, window)
        return cls(_freeze(decision), _freeze(execution), decision_clock, fingerprint, axis, window)

    @classmethod
    def _read(cls, root, symbols, clock, window):
        if root.is_symlink() or any(p.is_symlink() for p in root.iterdir()):
            raise ValueError("symlink in panel cache")

        def read(kind):
            return _freeze(
                {
                    s: {
                        p.name.split(".")[2]: np.load(p, mmap_mode="r", allow_pickle=False)
                        for p in root.glob(f"{s}.{kind}.*.npy")
                    }
                    for s in symbols
                }
            )

        d = read("d")
        return cls(d, read("x"), clock, root.name, next(iter(d.values()))["decision_ms"], window)


def _hash_code():
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def scoped(symbols, window, scope=None):
    start, end = check_window(window)
    scope = scope or ConsumedDevScope.default_full_consumed_dev(symbols=symbols)
    if start < scope.start_ms or end > scope.end_ms:
        raise ValueError("scope mismatch")
    if not scope.strict_partition_avail_lt_wall:
        raise ValueError("strict scope required")
    for sym in symbols:
        scope.assert_symbol_allowed(sym)
    # Loader authorizes whole monthly partitions before clipping.
    lo = pd.Timestamp(start, unit="ms").to_period("M").start_time
    hi = pd.Timestamp(end - 1, unit="ms").to_period("M").end_time
    return replace(
        scope,
        start_ms=max(scope.start_ms, lo.value // 1000000),
        end_ms=min(scope.end_ms, DEV[1], hi.value // 1000000 + 1),
    )


def load_auxiliary(symbol, feed, window=DEV, scope=None):
    bound = scoped([symbol], window, scope)
    if feed not in ("spot", "oi_metrics"):
        raise ValueError("unauthorized feed")
    f = load_scoped_dev_dataset(
        bound,
        symbol,
        "klines" if feed == "spot" else feed,
        market_type="spot" if feed == "spot" else "perp",
    )
    f = f.loc[f.available_ms.between(*window, inclusive="left")].copy()
    f.attrs["unverified_latency"] = feed == "oi_metrics"
    return f


def load_v2_inputs(symbols, window=DEV, scope=None):
    bound = scoped(symbols, window, scope)
    p, m, f = {}, {}, {}
    for sym in symbols:
        p[sym] = load_scoped_dev_dataset(bound, sym, "klines").select_dtypes("number")
        m[sym] = load_scoped_dev_dataset(bound, sym, "mark_klines").select_dtypes("number")
        funding = load_scoped_dev_dataset(bound, sym, "funding", frame="settlement")
        f[sym] = build_funding_ledger_v2(funding, m[sym], symbol=sym)
    return {"raw_5m_perp_by_symbol": p, "raw_5m_mark_by_symbol": m, "funding_by_symbol": f}


def load_panel(symbols, clock="1h", window=DEV, *, scope=None, cache_dir=None):
    bound = scoped(symbols, window, scope)
    if cache_dir:
        digests = {
            "manifest_sha256": get_manifest_digest(),
            "schema_digest": canonical_schema_registry_digest(),
            "rules_digest": "completed-v2",
            "code_digest": _hash_code(),
        }
        gate = AuthorizedCacheGate(cache_dir, **digests)
        args = {"clocks": [clock], "extra": {"window": list(window), "symbols": list(symbols)}}
        key = compute_panel_cache_key(bound, **digests, **args)
        index = Path(cache_dir) / f"{key}.json"
        auth = {"scope": bound, "expected_key": key, **args}
        try:
            fingerprint = gate.read_json(index, **auth)["fingerprint"]
        except FileNotFoundError:
            pass
        else:
            if len(fingerprint) != 64 or not all(c in "0123456789abcdef" for c in fingerprint):
                raise ValueError("invalid panel fingerprint")
            return CausalPanel._read(Path(cache_dir) / fingerprint, symbols, clock, window)
    cols = ("open_ms", "close_ms", "open", "high", "low", "close", "volume", "quote_volume")
    frames = {s: load_scoped_dev_dataset(bound, s, columns=cols) for s in symbols}
    funding = {s: load_scoped_dev_dataset(bound, s, "funding", frame="settlement") for s in symbols}
    premiums = {
        s: load_scoped_dev_dataset(bound, s, "premium_klines", columns=("close_ms", "close"))
        for s in symbols
    }
    panel = CausalPanel.from_frames(
        frames, clock, window, funding=funding, premiums=premiums, cache_dir=cache_dir
    )
    if cache_dir:
        gate.write_json(index, {"fingerprint": panel.fingerprint}, **auth)
    return panel
