"""Bounded Arrow readers. Historical panels are admitted by their frozen content identity."""

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pyarrow.parquet as pq
from pyarrow import feather

from ...step4.dev_loader import (
    canonical_schema_registry_digest,
    get_manifest_digest,
    load_scoped_dev_dataset,
)
from ...step4.lanes.common import HOUR_MS, FundingCoverageSpec, build_funding_ledger_v2
from ...step4.universe import DEV_24_SYMBOLS, assert_dev_24_symbol
from ...step4.workbench.panel_store import DEV, check_window, scoped
from .digest import sha256_json

PANEL_KEY = "72e27692238e82f290da878c4b288504d9cb1e61961b0bd99d78415dab575c15"
PANEL_SHA = "b53db7b85aac2acc39cf26d3b7fd831204ddde7b94fc4e6e043111f41c0b517f"
PANEL_V1_MANIFEST = "44850fa232f5e9125224c3b4425584424f51bc1ad1315d562a4015cf8476ea7c"
PANEL_V2_KEY = "46943fb195866ad0fcf7d93766337ca07e68e9087078a02b20381f83fcef064f"
PANEL_V2_SHA = "e6f3fe1644627aca74ce2c693eee8ced54b4c11c90c2ece37cfbfc37bb43425b"
PANEL_V2_MANIFEST = "3934179918db7921b4bfcf5b1e6087756978e9187bb420f95701f6e16648243c"


def active_panel_sha() -> str:
    """Return the admitted reference panel SHA-256 bound to the active DEV manifest."""
    active_manifest = get_manifest_digest()
    if active_manifest == PANEL_V2_MANIFEST:
        return PANEL_V2_SHA
    if active_manifest == PANEL_V1_MANIFEST:
        return PANEL_SHA
    return f"unadmitted:{active_manifest}"


def _resolve_admitted_panel(root: Path) -> tuple[str, str, str, Path]:
    candidates = [
        (PANEL_KEY, PANEL_SHA, PANEL_V1_MANIFEST, root / f"shared_panel_meta_{PANEL_KEY}.json"),
        (
            PANEL_V2_KEY,
            PANEL_V2_SHA,
            PANEL_V2_MANIFEST,
            root / f"shared_panel_meta_{PANEL_V2_KEY}.json",
        ),
    ]
    found = [(k, sha, mf, idx) for k, sha, mf, idx in candidates if idx.exists() or idx.is_symlink()]
    if len(found) != 1:
        raise ValueError(f"expected exactly 1 admitted reference panel metadata in {root}, found {len(found)}")
    return found[0]
BAR = ["open_ms", "close_ms", "open", "high", "low", "close"]
FUNDS = ["funding_time_ms", "funding_rate", "interval_hours", "available_ms"]
DAY = 24 * HOUR_MS


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def admit(symbols, window, root=None):
    check_window(window)
    if not symbols or len(set(symbols)) != len(symbols) or any(type(t) is not int for t in window):
        raise ValueError("invalid DEV selection")
    for s in symbols:
        assert_dev_24_symbol(s)
    if root is not None:
        p = Path(root).absolute()
        if p.resolve() != p or p.is_symlink():
            raise ValueError("unsafe cache root")
        return p


def payload(root, name, meta, symbols, window, key, digest):
    root = admit(symbols, window, root)
    a, b = check_window((meta["start_ms"], meta["end_ms"]))
    if not (
        a <= window[0] < window[1] <= b
        and sorted(meta["symbols"]) == sorted(symbols)
        and meta["cache_key"] == key
        and Path(name).name == name
    ):
        raise ValueError("cache binding mismatch")
    path = root / name
    if path.is_symlink() or path.resolve().parent != root or file_hash(path) != digest:
        raise ValueError("cache integrity")
    return path


EXTENDED_CAUSAL_COLS = (
    "open",
    "high",
    "low",
    "quote_volume",
    "taker_buy_volume",
    "taker_sell_volume",
    "rv_5m",
    "gk_5m",
    "mark_ready",
    "prem_mean",
    "funding_rate_hour",
)
SWARM_CAUSAL_COLS = (
    "up_rv_5m",
    "dn_rv_5m",
    "spot_taker_buy_volume",
    "spot_taker_sell_volume",
    "spot_ready",
)
FORBIDDEN_CAUSAL_COLS = frozenset(
    {"next_5m_open", "next_5m_vol", "next_5m_avail_ms", "v2_fill_valid", "v2_fill_slot_ms"}
)


def reference_panel(root, symbols, window, rotation=False, *, extended=False, swarm=False):
    root = admit(symbols, window, root)
    panel_key, panel_sha, expected_manifest, index = _resolve_admitted_panel(root)
    if index.is_symlink():
        raise ValueError("metadata link")
    envelope = json.loads(index.read_text())
    panel_manifest = envelope.get("manifest_sha256")
    if not isinstance(panel_manifest, str) or panel_manifest != expected_manifest:
        raise ValueError(
            "reference panel manifest binding missing or invalid: "
            f"panel={panel_manifest!r} expected={expected_manifest[:16]}"
        )
    active_manifest = get_manifest_digest()
    if active_manifest != expected_manifest:
        raise ValueError(
            f"signal/execution manifest mismatch: panel={panel_manifest[:16]} active={active_manifest[:16]}"
        )
    meta = envelope["payload"]
    path = payload(
        root,
        f"shared_panel_1h_{panel_key}.parquet",
        meta,
        DEV_24_SYMBOLS,
        DEV,
        panel_key,
        panel_sha,
    )
    cols = ["decision_ms", "symbol", "close", "venue_tradable", "bar_valid", "hard_ceiling_vetoed"]
    if swarm:
        cols += list(EXTENDED_CAUSAL_COLS) + list(SWARM_CAUSAL_COLS)
    elif extended:
        cols += list(EXTENDED_CAUSAL_COLS)
    else:
        cols += (
            ["mark_ready", "prem_mean"]
            if rotation
            else ["high", "low", "rv_5m", "gk_5m", "funding_rate_hour"]
        )
    if FORBIDDEN_CAUSAL_COLS & set(cols):
        raise ValueError("forbidden execution column requested from reference panel")
    return pq.read_table(
        path,
        columns=cols,
        filters=[
            ("symbol", "in", list(DEV_24_SYMBOLS if rotation else symbols)),
            ("decision_ms", "<", window[1]),
        ],
        use_threads=False,
    ).to_pandas(split_blocks=True)


@contextmanager
def cache_writer(root):
    """Serialize cold cache publication across siblings inside the R5 grant."""
    if root is None:
        yield
        return
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _cached(root, sym, window, feed, load):
    if root is None:
        return load()
    binding = {
        "symbols": [sym],
        "start_ms": window[0],
        "end_ms": window[1],
        "feed": feed,
        "manifest": get_manifest_digest(),
        "schema": canonical_schema_registry_digest(),
        "version": 2,
    }
    key = sha256_json(binding)
    root.mkdir(parents=True, exist_ok=True)
    index = root / (key + ".json")
    if not index.exists() and not index.is_symlink():
        with cache_writer(root):
            if not index.exists() and not index.is_symlink():
                frame = load()
                with tempfile.NamedTemporaryFile(dir=root, delete=False) as f:
                    feather.write_feather(
                        frame, f, compression="uncompressed", chunksize=max(1, len(frame))
                    )
                tmp = Path(f.name)
                meta = dict(binding, cache_key=key, sha256=file_hash(tmp))
                os.replace(tmp, root / (key + ".feather"))
                tmp.write_text(json.dumps(meta))
                os.replace(tmp, index)
                return frame
    if index.is_symlink():
        raise ValueError("cache metadata link")
    meta = json.loads(index.read_text())
    if any(meta[k] != v for k, v in binding.items()):
        raise ValueError("cache metadata drift")
    path = payload(root, key + ".feather", meta, [sym], window, key, meta["sha256"])
    return feather.read_table(path, memory_map=True, use_threads=False).to_pandas(split_blocks=True)


def funding_ledger(sym, raw, marks, span):
    if raw.empty:
        return build_funding_ledger_v2(raw, marks, symbol=sym)
    if (
        not set(FUNDS) <= set(raw)
        or not raw.interval_hours.isin([1, 2, 4, 8]).all()
        or raw.available_ms.isna().any()
        or (raw.available_ms < raw.funding_time_ms).any()
    ):
        raise ValueError("missing or invalid raw funding cadence/publication")
    first, last = raw.iloc[0], raw.iloc[-1]
    a = max(span[0], int(first.funding_time_ms) - int(first.interval_hours) * HOUR_MS)
    b = min(span[1], int(last.funding_time_ms) + int(last.interval_hours) * HOUR_MS)
    cov = FundingCoverageSpec(sym, a, b, "EVIDENCED_COMPLETE", source_hash=get_manifest_digest())
    ledger = build_funding_ledger_v2(raw, marks, symbol=sym, coverage_spec=cov)
    # Retain publication provenance even when policy feature release is unverified.
    pubs = raw.drop_duplicates("funding_time_ms").set_index("funding_time_ms").available_ms
    ledger.df["available_ms"] = ledger.df.funding_time_ms.map(pubs)
    return ledger


def inputs(symbols, window, cache=None):
    root = admit(symbols, window, cache)
    span = (max(DEV[0], window[0] - DAY), window[1])
    scope = scoped(symbols, span)
    perp, mark, fund = {}, {}, {}
    for sym in symbols:

        def read(feed, cols, sym=sym):
            def load():
                kind = "settlement" if feed == "funding" else "5m"
                df = load_scoped_dev_dataset(scope, sym, feed, frame=kind, columns=cols)
                ts = "funding_time_ms" if feed == "funding" else "open_ms"
                return df.loc[df[ts].between(*span, inclusive="left")].reset_index(drop=True)

            return _cached(root, sym, span, feed, load)

        p = read("klines", BAR + ["volume"])
        if p.empty:
            continue
        perp[sym] = p
        mark[sym] = read("mark_klines", BAR)
        fund[sym] = funding_ledger(sym, read("funding", FUNDS[:-1]), mark[sym], span)
    if not perp:
        raise ValueError("no admitted bars")
    return {
        "raw_5m_perp_by_symbol": perp,
        "raw_5m_mark_by_symbol": mark,
        "funding_by_symbol": fund,
        "data_digest": sha256_json([scope.scope_digest(), span, get_manifest_digest()]),
    }
