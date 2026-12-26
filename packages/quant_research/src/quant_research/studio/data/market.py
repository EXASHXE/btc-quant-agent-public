"""Bounded Arrow readers. Historical panels are admitted by their frozen content identity."""

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pyarrow as pa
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
from .digest import read_verified_bytes, reject_json_constant, sha256_bytes, sha256_json

PANEL_KEY = "72e27692238e82f290da878c4b288504d9cb1e61961b0bd99d78415dab575c15"
PANEL_SHA = "b53db7b85aac2acc39cf26d3b7fd831204ddde7b94fc4e6e043111f41c0b517f"
_PINNED_PANEL_SHA = PANEL_SHA
PANEL_V1_MANIFEST = "44850fa232f5e9125224c3b4425584424f51bc1ad1315d562a4015cf8476ea7c"
PANEL_V1_META_SHA = "6c25169733bed1916e7810dd5194c9f2c8891a36fba25a76cbef4a9bac315341"
PANEL_V1_BREADTH_SHA = "5d1c1da836f085eab2d531af88b9b05440a8c6d464f66559bdce197dce41884b"
PANEL_V2_KEY = "46943fb195866ad0fcf7d93766337ca07e68e9087078a02b20381f83fcef064f"
PANEL_V2_SHA = "e6f3fe1644627aca74ce2c693eee8ced54b4c11c90c2ece37cfbfc37bb43425b"
_PINNED_PANEL_V2_SHA = PANEL_V2_SHA
PANEL_V2_MANIFEST = "3934179918db7921b4bfcf5b1e6087756978e9187bb420f95701f6e16648243c"
PANEL_V2_META_SHA = "cb8fd4aab04a2f5ed61a760f6a3b7b8cfe04defada73557be6e7c6369a2ac6dc"
PANEL_V2_BREADTH_SHA = "deae93679235cc8dce881072246f073996ba568bc38da9a235764bd78b3eb8fe"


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
    all_metas = sorted(root.glob("shared_panel_meta_*.json"))
    if all_metas != [found[0][3]]:
        raise ValueError(f"ambiguous reference panel metadata files in {root}")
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
    if path.is_symlink() or path.resolve() != path or path.resolve().parent != root or file_hash(path) != digest:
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


def _panel_columns(rotation=False, *, extended=False, swarm=False):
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
    return cols


def _validate_panel_envelope(envelope, panel_key, expected_manifest, panel_sha, *, require_payload_binding=False):
    if not isinstance(envelope, dict):
        raise ValueError("reference panel metadata envelope missing or invalid")  # noqa: TRY004
    panel_manifest = envelope.get("manifest_sha256")
    if not isinstance(panel_manifest, str) or panel_manifest != expected_manifest:
        raise ValueError(
            "reference panel manifest binding missing or invalid: "
            f"panel={panel_manifest!r} expected={expected_manifest[:16]}"
        )
    if envelope.get("cache_key") != panel_key:
        raise ValueError("reference panel manifest, cache key, or panel hash mismatch")
    meta = envelope.get("payload")
    if not isinstance(meta, dict):
        raise ValueError("reference panel metadata payload missing or invalid")  # noqa: TRY004
    if (
        meta.get("cache_key") != panel_key
        or meta.get("panel_parquet_sha256") != panel_sha
    ):
        raise ValueError("reference panel manifest, cache key, or panel hash mismatch")
    if (require_payload_binding or panel_key == PANEL_V2_KEY or "manifest_sha256" in meta) and (
        meta.get("manifest_sha256") != expected_manifest
    ):
        raise ValueError("reference panel manifest, cache key, or panel hash mismatch")
    start_ms = meta.get("start_ms")
    end_ms = meta.get("end_ms")
    syms = meta.get("symbols")
    if (
        type(start_ms) is not int
        or type(end_ms) is not int
        or not isinstance(syms, list)
        or start_ms > DEV[0]
        or end_ms < DEV[1]
        or sorted(syms) != sorted(DEV_24_SYMBOLS)
    ):
        raise ValueError("cache binding mismatch")
    return meta


def reference_panel_and_breadth(
    root,
    symbols,
    window,
    *,
    rotation=False,
    extended=False,
    swarm=False,
    expected_meta_sha=None,
    expected_breadth_sha=None,
    panel_columns=None,
    breadth_columns=None,
):
    """Authenticate manifest, metadata, panel, and breadth byte streams before decoding either."""
    root = admit(symbols, window, root)
    panel_key, panel_sha, expected_manifest, index = _resolve_admitted_panel(root)
    active_manifest = get_manifest_digest()
    if active_manifest != expected_manifest:
        raise ValueError(
            f"signal/execution manifest mismatch: expected={expected_manifest[:16]} active={active_manifest[:16]}"
        )
    if panel_key == PANEL_V2_KEY:
        if expected_meta_sha is not None and expected_meta_sha != PANEL_V2_META_SHA:
            raise ValueError(
                f"expected_meta_sha override mismatch against pinned PANEL_V2_META_SHA: "
                f"got={expected_meta_sha!r} pinned={PANEL_V2_META_SHA[:16]}"
            )
        if expected_breadth_sha is not None and expected_breadth_sha != PANEL_V2_BREADTH_SHA:
            raise ValueError(
                f"expected_breadth_sha override mismatch against pinned PANEL_V2_BREADTH_SHA: "
                f"got={expected_breadth_sha!r} pinned={PANEL_V2_BREADTH_SHA[:16]}"
            )
        meta_sha = PANEL_V2_META_SHA
        pinned_breadth_sha = PANEL_V2_BREADTH_SHA
    elif panel_key == PANEL_KEY and panel_sha == _PINNED_PANEL_SHA:
        if expected_meta_sha is not None and expected_meta_sha != PANEL_V1_META_SHA:
            raise ValueError(
                f"expected_meta_sha override mismatch against pinned PANEL_V1_META_SHA: "
                f"got={expected_meta_sha!r} pinned={PANEL_V1_META_SHA[:16]}"
            )
        if expected_breadth_sha is not None and expected_breadth_sha != PANEL_V1_BREADTH_SHA:
            raise ValueError(
                f"expected_breadth_sha override mismatch against pinned PANEL_V1_BREADTH_SHA: "
                f"got={expected_breadth_sha!r} pinned={PANEL_V1_BREADTH_SHA[:16]}"
            )
        meta_sha = PANEL_V1_META_SHA
        pinned_breadth_sha = PANEL_V1_BREADTH_SHA
    else:
        meta_sha = expected_meta_sha
        pinned_breadth_sha = expected_breadth_sha
    if meta_sha is None:
        raise ValueError(f"missing pinned metadata sha256 for panel key {panel_key}")
    meta_bytes = read_verified_bytes(root, "shared_panel_meta_*.json", index.name, meta_sha)
    envelope = json.loads(meta_bytes, parse_constant=reject_json_constant)
    meta = _validate_panel_envelope(
        envelope,
        panel_key,
        expected_manifest,
        panel_sha,
        require_payload_binding=(panel_key == PANEL_V2_KEY),
    )
    panel_name = meta.get("panel_parquet")
    breadth_name = meta.get("breadth_parquet")
    breadth_sha = meta.get("breadth_parquet_sha256")
    if pinned_breadth_sha is not None and breadth_sha != pinned_breadth_sha:
        raise ValueError(
            f"breadth hash binding mismatch: meta={breadth_sha!r} pinned={pinned_breadth_sha[:16]}"
        )
    if (
        panel_name != f"shared_panel_1h_{panel_key}.parquet"
        or breadth_name != f"shared_breadth_1h_{panel_key}.parquet"
        or not breadth_sha
    ):
        raise ValueError("missing or invalid panel/breadth filename or hash in reference metadata")
    # Authenticate both parquet byte streams completely before decoding either one.
    panel_bytes = read_verified_bytes(root, "shared_panel_1h_*.parquet", panel_name, panel_sha)
    breadth_bytes = read_verified_bytes(root, "shared_breadth_1h_*.parquet", breadth_name, breadth_sha)
    cols = (
        list(panel_columns)
        if panel_columns is not None
        else _panel_columns(rotation=rotation, extended=extended, swarm=swarm)
    )
    if FORBIDDEN_CAUSAL_COLS & set(cols):
        raise ValueError("forbidden execution column requested from reference panel")
    panel_df = pq.read_table(
        pa.BufferReader(panel_bytes),
        columns=cols,
        filters=[
            ("symbol", "in", list(DEV_24_SYMBOLS if rotation else symbols)),
            ("decision_ms", "<", window[1]),
        ],
        use_threads=False,
    ).to_pandas(split_blocks=True, self_destruct=True)
    breadth_df = pq.read_table(
        pa.BufferReader(breadth_bytes),
        columns=list(breadth_columns) if breadth_columns is not None else None,
        filters=[("decision_ms", "<", window[1])],
        use_threads=False,
    ).to_pandas(split_blocks=True, self_destruct=True)
    seal = {
        "cache_key": panel_key,
        "manifest_sha256": active_manifest,
        "meta_sha256": meta_sha,
        "panel_sha256": panel_sha,
        "breadth_sha256": breadth_sha,
    }
    return panel_df, breadth_df, seal


def reference_panel(root, symbols, window, rotation=False, *, extended=False, swarm=False):
    root = admit(symbols, window, root)
    panel_key, panel_sha, expected_manifest, index = _resolve_admitted_panel(root)
    if index.is_symlink() or index.resolve() != index:
        raise ValueError("metadata link")
    active_manifest = get_manifest_digest()
    if active_manifest != expected_manifest:
        raise ValueError(
            f"signal/execution manifest mismatch: expected={expected_manifest[:16]} active={active_manifest[:16]}"
        )
    if panel_key == PANEL_V2_KEY and panel_sha == _PINNED_PANEL_V2_SHA:
        meta_bytes = read_verified_bytes(root, "shared_panel_meta_*.json", index.name, PANEL_V2_META_SHA)
    elif panel_key == PANEL_KEY and panel_sha == _PINNED_PANEL_SHA:
        meta_bytes = read_verified_bytes(root, "shared_panel_meta_*.json", index.name, PANEL_V1_META_SHA)
    else:
        meta_bytes = index.read_bytes()
    envelope = json.loads(meta_bytes, parse_constant=reject_json_constant)
    meta = _validate_panel_envelope(envelope, panel_key, expected_manifest, panel_sha)
    a, b = check_window((meta["start_ms"], meta["end_ms"]))
    if not (a <= window[0] < window[1] <= b):
        raise ValueError("cache binding mismatch")
    panel_name = meta.get("panel_parquet", f"shared_panel_1h_{panel_key}.parquet")
    if panel_name != f"shared_panel_1h_{panel_key}.parquet":
        raise ValueError("cache binding mismatch")
    panel_bytes = read_verified_bytes(root, "shared_panel_1h_*.parquet", panel_name, panel_sha)
    cols = _panel_columns(rotation=rotation, extended=extended, swarm=swarm)
    return pq.read_table(
        pa.BufferReader(panel_bytes),
        columns=cols,
        filters=[
            ("symbol", "in", list(DEV_24_SYMBOLS if rotation else symbols)),
            ("decision_ms", "<", window[1]),
        ],
        use_threads=False,
    ).to_pandas(split_blocks=True, self_destruct=True)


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
    if index.is_symlink() or index.resolve() != index:
        raise ValueError("cache metadata link")
    meta = json.loads(index.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
    if not isinstance(meta, dict):
        raise ValueError("cache metadata drift")  # noqa: TRY004
    for k, v in binding.items():
        if k not in meta or sha256_json(meta[k]) != sha256_json(v):
            raise ValueError("cache metadata drift")
    path = root / (key + ".feather")
    a, b = check_window((meta["start_ms"], meta["end_ms"]))
    if not (
        a <= window[0] < window[1] <= b
        and sorted(meta["symbols"]) == sorted([sym])
        and meta.get("cache_key") == key
        and isinstance(meta.get("sha256"), str)
    ):
        raise ValueError("cache binding mismatch")
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        raise ValueError("cache integrity")
    data = path.read_bytes()
    if sha256_bytes(data) != meta["sha256"]:
        raise ValueError("cache integrity")
    return feather.read_table(pa.BufferReader(data), memory_map=False, use_threads=False).to_pandas(
        split_blocks=True
    )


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
