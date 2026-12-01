"""Offline tests for C03 (schema/security/atomicity), C04 (grid/PIT/retention), C05 (crash/concurrency/oracle)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path

import pytest

from quant_core.rolling_cache import (
    APP_ID,
    CLOSE_GRACE_MS,
    FRAMES_MS,
    MAX_VERSIONS_PER_KEY,
    RETENTION_OPENS,
    USER_VERSION,
    CachedBar,
    CacheError,
    RollingCache,
    Window,
    WriteBar,
)

D = Decimal
T0 = 1_735_689_600_000  # 2025-01-01 00:00:00 UTC (divisible by 1d, 4h, 1h, 15m, 5m)
_DEF_OPEN = D("100.00")
_DEF_HIGH = D("105.00")
_DEF_LOW = D("95.00")
_DEF_CLOSE = D("102.50")
_DEF_VOL = D("10.000")
_DEF_QVOL = D("1010.000")
_DEF_TBV = D("6.000")
_DEF_TBQV = D("606.000")


def _sha(label: str) -> str:
    return sha256(label.encode("utf-8")).hexdigest()


def _row_sha(
    o: Decimal,
    h: Decimal,
    l: Decimal,
    c: Decimal,
    v: Decimal,
    qv: Decimal | None,
    tc: int | None,
    tbv: Decimal | None,
    tbqv: Decimal | None,
) -> str:
    arr = [
        format(o, "f"),
        format(h, "f"),
        format(l, "f"),
        format(c, "f"),
        format(v, "f"),
        None if qv is None else format(qv, "f"),
        tc,
        None if tbv is None else format(tbv, "f"),
        None if tbqv is None else format(tbqv, "f"),
    ]
    return sha256(
        json.dumps(arr, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    ).hexdigest()


def _make_bar(
    symbol: str = "BTCUSDT",
    frame: str = "5m",
    open_ms: int = T0,
    *,
    basis: str = "ARCHIVE_FINAL_BAR",
    available_ms: int | None = None,
    receipt_ms: int | None = None,
    open_: Decimal = _DEF_OPEN,
    high: Decimal = _DEF_HIGH,
    low: Decimal = _DEF_LOW,
    close: Decimal = _DEF_CLOSE,
    volume: Decimal = _DEF_VOL,
    quote_volume: Decimal | None = _DEF_QVOL,
    trade_count: int | None = 42,
    taker_buy_volume: Decimal | None = _DEF_TBV,
    taker_buy_quote_volume: Decimal | None = _DEF_TBQV,
    source_sha: str | None = None,
    row_sha: str | None = None,
) -> WriteBar:
    width = FRAMES_MS[frame]
    close_ms = open_ms + width
    if basis == "DURABLE_PUBLICATION":
        rec = close_ms + CLOSE_GRACE_MS if receipt_ms is None else receipt_ms
        avail = max(close_ms, rec) if available_ms is None else available_ms
    else:
        rec = receipt_ms
        avail = close_ms if available_ms is None else available_ms
    rsha = row_sha or _row_sha(
        open_, high, low, close, volume, quote_volume, trade_count, taker_buy_volume, taker_buy_quote_volume
    )
    ssha = source_sha or _sha(f"src:{symbol}:{frame}:{open_ms}:{avail}:{rsha}")
    return WriteBar(
        symbol=symbol,
        frame=frame,
        open_ms=open_ms,
        close_ms=close_ms,
        available_ms=avail,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        quote_volume=quote_volume,
        trade_count=trade_count,
        taker_buy_volume=taker_buy_volume,
        taker_buy_quote_volume=taker_buy_quote_volume,
        basis=basis,
        receipt_ms=rec,
        source_sha=ssha,
        row_sha=rsha,
    )


def _private_root(tmp_path: Path, name: str = "state") -> Path:
    root = tmp_path / name
    root.mkdir(mode=0o700)
    return root


# ---------------------------------------------------------------------------
# C03: Schema identity, security/permissions, basis/namespace, Decimal, atomicity
# ---------------------------------------------------------------------------


def test_c03_schema_identity_and_sqlite_structure(tmp_path: Path) -> None:
    root = _private_root(tmp_path)
    cache = RollingCache(root, "RESEARCH_OFFLINE", create=True)
    expected_db = root / "radar-v2" / "research_offline" / "bars.sqlite"
    assert cache.path == expected_db
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(expected_db.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(expected_db.stat().st_mode) == 0o600

    # Opening directly by full bars.sqlite path works and verifies identity
    reopened = RollingCache(expected_db, "RESEARCH_OFFLINE", create=False)
    assert reopened.path == expected_db

    with sqlite3.connect(expected_db.as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        assert db.execute("PRAGMA application_id").fetchone()[0] == APP_ID
        assert db.execute("PRAGMA user_version").fetchone()[0] == USER_VERSION
        assert db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        tlist = {r["name"]: dict(r) for r in db.execute("PRAGMA table_list").fetchall()}
        assert tlist["versions"]["wr"] == 1
        meta_row = db.execute("SELECT id, namespace, generation FROM meta").fetchone()
        assert tuple(meta_row) == (1, "RESEARCH_OFFLINE", 0)


def test_c03_security_hardening_rejects_symlinks_hardlinks_perms_and_forbidden_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Relative and forbidden operator paths
    with pytest.raises(CacheError, match="INVALID_STATE_PATH"):
        RollingCache(Path("relative/state"), "RESEARCH_OFFLINE", create=True)
    with pytest.raises(CacheError, match="FORBIDDEN_STATE_PATH"):
        RollingCache(tmp_path / ".quant-v080" / "cache", "RESEARCH_OFFLINE", create=True)
    with pytest.raises(CacheError, match="FORBIDDEN_STATE_PATH"):
        RollingCache(tmp_path / "final_holdout_mirror", "RESEARCH_OFFLINE", create=True)

    # Path inside a git checkout rejected without touching real repo
    git_root = _private_root(tmp_path, "fake_repo")
    (git_root / ".git").mkdir(mode=0o700)
    with pytest.raises(CacheError, match="FORBIDDEN_GIT_CHECKOUT"):
        RollingCache(git_root / "sub", "RESEARCH_OFFLINE", create=True)

    # Operator journal co-location rejected
    op_root = _private_root(tmp_path, "op_state")
    (op_root / "decision.sqlite").touch(mode=0o600)
    with pytest.raises(CacheError, match="OPERATOR_JOURNAL_CONFLICT"):
        RollingCache(op_root, "RESEARCH_OFFLINE", create=True)

    # Namespace mismatch on explicit file path
    root = _private_root(tmp_path, "clean_root")
    RollingCache(root, "RESEARCH_OFFLINE", create=True)
    with pytest.raises(CacheError, match="NAMESPACE_PATH_MISMATCH"):
        RollingCache(root / "radar-v2" / "research_offline" / "bars.sqlite", "LIVE_PUBLIC", create=False)

    # Symlink rejections (root, db file, journal sidecar)
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(root)
    with pytest.raises(CacheError, match="SYMLINK_REJECTED"):
        RollingCache(sym_root, "RESEARCH_OFFLINE", create=False)

    db_file = root / "radar-v2" / "research_offline" / "bars.sqlite"
    db_backup = tmp_path / "db_backup.sqlite"
    db_file.rename(db_backup)
    db_file.symlink_to(db_backup)
    try:
        with pytest.raises(CacheError, match="SYMLINK_REJECTED"):
            RollingCache(root, "RESEARCH_OFFLINE", create=False)
    finally:
        db_file.unlink()
        db_backup.rename(db_file)

    sym_journal = db_file.with_name("bars.sqlite-journal")
    sym_journal.symlink_to(db_file)
    try:
        with pytest.raises(CacheError, match="SYMLINK_REJECTED"):
            RollingCache(root, "RESEARCH_OFFLINE", create=False)
    finally:
        sym_journal.unlink()

    hardlink = tmp_path / "hardlink.sqlite"
    os.link(db_file, hardlink)
    try:
        with pytest.raises(CacheError, match="INSECURE_FILE_PERMISSIONS"):
            RollingCache(root, "RESEARCH_OFFLINE", create=False)
    finally:
        hardlink.unlink()

    # Broad permissions on file and dir
    db_file.chmod(0o644)
    with pytest.raises(CacheError, match="INSECURE_FILE_PERMISSIONS"):
        RollingCache(root, "RESEARCH_OFFLINE", create=False)
    db_file.chmod(0o700)
    with pytest.raises(CacheError, match="INSECURE_FILE_PERMISSIONS"):
        RollingCache(root, "RESEARCH_OFFLINE", create=False)
    db_file.chmod(0o600)

    root.chmod(0o750)
    with pytest.raises(CacheError, match="INSECURE_DIRECTORY_PERMISSIONS"):
        RollingCache(root, "RESEARCH_OFFLINE", create=False)
    root.chmod(0o700)

    # Wrong owner check
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    with pytest.raises(CacheError, match="INSECURE_DIRECTORY_PERMISSIONS"):
        RollingCache(root, "RESEARCH_OFFLINE", create=False)
    monkeypatch.undo()

    # WAL sidecar / mode rejected
    wal_sidecar = db_file.with_name("bars.sqlite-wal")
    wal_sidecar.touch(mode=0o600)
    with pytest.raises(CacheError, match="UNSUPPORTED_JOURNAL_MODE"):
        RollingCache(root, "RESEARCH_OFFLINE", create=False)
    wal_sidecar.unlink()

    # Tampered meta namespace / application_id rejected
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA application_id=999")
    with pytest.raises(CacheError, match="INVALID_CACHE_SCHEMA_IDENTITY"):
        RollingCache(root, "RESEARCH_OFFLINE", create=False)


def test_c03_namespace_basis_pinning_decimal_scale_and_atomicity(tmp_path: Path) -> None:
    root = _private_root(tmp_path)
    live = RollingCache(root, "LIVE_PUBLIC", create=True)
    off_arch = RollingCache(root, "RESEARCH_OFFLINE", create=True)
    off_syn = RollingCache(_private_root(tmp_path, "syn_root"), "RESEARCH_OFFLINE", create=True)

    # Archive cannot be imported into LIVE_PUBLIC
    arch_bar = _make_bar(basis="ARCHIVE_FINAL_BAR")
    with pytest.raises(CacheError, match="BASIS_NAMESPACE_MISMATCH"):
        live.ingest((arch_bar,))

    # Synthetic cannot be mixed with Archive in same RESEARCH_OFFLINE store
    assert off_arch.ingest((arch_bar,)) == 1
    syn_bar = _make_bar(open_ms=T0 + 300_000, basis="SYNTHETIC")
    with pytest.raises(CacheError, match="BASIS_MISMATCH"):
        off_arch.ingest((syn_bar,))
    assert off_syn.ingest((syn_bar,)) == 1

    # LIVE_PUBLIC admits DURABLE_PUBLICATION with receipt_ms and finality grace
    live_bar = _make_bar(
        basis="DURABLE_PUBLICATION",
        quote_volume=None,
        trade_count=None,
        taker_buy_volume=None,
        taker_buy_quote_volume=None,
    )
    assert live.ingest((live_bar,)) == 1
    got = live.window("BTCUSDT", "5m", end_ms=T0 + 300_000, count=1, as_of_ms=live_bar.available_ms)
    assert got.status == "OK"
    assert isinstance(got.bars[0], CachedBar)
    assert got.bars[0].quote_volume is None

    # Exact Decimal scale preservation & 40-digit fixed-point boundary under low ambient precision
    d40_int = D("1" + "0" * 39 + "." + "2" + "0" * 39)
    d40_high = D("1" + "0" * 39 + "." + "5" + "0" * 39)
    d40_low = D("1" + "0" * 39 + "." + "1" + "0" * 39)
    prec_bar = _make_bar(
        open_ms=T0,
        basis="SYNTHETIC",
        open_=d40_int,
        high=d40_high,
        low=d40_low,
        close=D("1" + "0" * 39 + ".3000"),
        volume=D("0.0000"),
        quote_volume=D("0.000"),
        taker_buy_volume=D("0.0000"),
        taker_buy_quote_volume=D("0.000"),
    )
    with localcontext() as ctx:
        ctx.prec = 6
        assert off_syn.ingest((prec_bar,)) >= 1
        win = off_syn.window("BTCUSDT", "5m", end_ms=T0 + 300_000, count=1, as_of_ms=T0 + 300_000)
        assert format(win.bars[0].open, "f") == format(d40_int, "f")
        assert format(win.bars[0].close, "f") == format(D("1" + "0" * 39 + ".3000"), "f")
        assert format(win.bars[0].volume, "f") == "0.0000"

    # 41 digits, negative, -0.0, NaN, OHLC inversion, taker > volume, bad hashes rejected
    invalid_bars = [
        _make_bar(open_ms=T0 + 600_000, basis="SYNTHETIC", open_=D("1" + "0" * 40)),
        _make_bar(open_ms=T0 + 600_000, basis="SYNTHETIC", open_=D("1." + "0" * 41)),
        _make_bar(open_ms=T0 + 600_000, basis="SYNTHETIC", open_=D("-1")),
        _make_bar(open_ms=T0 + 600_000, basis="SYNTHETIC", volume=D("-0.0")),
        _make_bar(open_ms=T0 + 600_000, basis="SYNTHETIC", open_=D("NaN"), row_sha="a" * 64),
        _make_bar(open_ms=T0 + 600_000, basis="SYNTHETIC", low=D("103.00"), close=D("102.00")),
        _make_bar(open_ms=T0 + 600_000, basis="SYNTHETIC", volume=D("5"), taker_buy_volume=D("6")),
        _make_bar(open_ms=T0 + 600_000, basis="SYNTHETIC", quote_volume=D("5"), taker_buy_quote_volume=D("6")),
        _make_bar(open_ms=T0 + 600_000, basis="SYNTHETIC", source_sha="XYZ" + "0" * 61),
    ]
    for bad in invalid_bars:
        with pytest.raises(CacheError):
            off_syn.ingest((bad,))

    # Same row_sha with inconsistent payload fails integrity
    colliding = replace(_make_bar(open_ms=T0, basis="ARCHIVE_FINAL_BAR", close=D("103.00")), row_sha=arch_bar.row_sha)
    with pytest.raises(CacheError, match="ROW_SHA_PAYLOAD_MISMATCH"):
        off_arch.ingest((colliding,))

    # Single-symbol batch atomicity & ordering rules
    b_eth = _make_bar(symbol="ETHUSDT", open_ms=T0 + 300_000, basis="ARCHIVE_FINAL_BAR")
    b_btc1 = _make_bar(symbol="BTCUSDT", open_ms=T0 + 300_000, basis="ARCHIVE_FINAL_BAR")
    b_btc2 = _make_bar(symbol="BTCUSDT", open_ms=T0 + 600_000, basis="ARCHIVE_FINAL_BAR")
    before_bytes = off_arch.path.read_bytes()
    with pytest.raises(CacheError, match="MIXED_SYMBOL_BATCH"):
        off_arch.ingest((b_btc1, b_eth))
    with pytest.raises(CacheError, match="DUPLICATE_KEY_IN_BATCH"):
        off_arch.ingest((b_btc1, b_btc1))
    with pytest.raises(CacheError, match="REORDERED_KEY_IN_BATCH"):
        off_arch.ingest((b_btc2, b_btc1))
    assert off_arch.path.read_bytes() == before_bytes

    # Multi-frame single-symbol batch commits atomically with one generation
    b_btc_1h = _make_bar(symbol="BTCUSDT", frame="1h", open_ms=T0, basis="ARCHIVE_FINAL_BAR")
    gen = off_arch.ingest((b_btc1, b_btc_1h))
    assert gen == 2

    # Equal-content retry is byte-stable and preserves first visibility
    bytes_before_retry = off_arch.path.read_bytes()
    assert off_arch.ingest((b_btc1, b_btc_1h)) == 2
    retry_later_stamp = replace(b_btc1, available_ms=T0 + 999_999, source_sha=_sha("later-same-payload"))
    assert off_arch.ingest((retry_later_stamp,)) == 2
    assert off_arch.path.read_bytes() == bytes_before_retry


# ---------------------------------------------------------------------------
# C04: Grid, warm-up vs gaps, causality clocks, retention, snapshot/version_refs
# ---------------------------------------------------------------------------


def test_c04_warmup_vs_gaps_missing_and_causality_boundaries(tmp_path: Path) -> None:
    root = _private_root(tmp_path)
    live = RollingCache(root, "LIVE_PUBLIC", create=True)
    w = FRAMES_MS["5m"]

    # Empty store -> WARMUP, plus grid and count validation
    empty = live.window("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=4, as_of_ms=T0 + 4 * w)
    assert empty == Window("WARMUP", "FEATURE_WARMUP:5m", 0, 4, 0, None, ())
    with pytest.raises(CacheError, match="UNALIGNED_OPEN_MS"):
        live.ingest((_make_bar(open_ms=T0 + 1, basis="DURABLE_PUBLICATION", receipt_ms=T0 + 2 * w),))
    with pytest.raises(CacheError, match="UNALIGNED_END_MS"):
        live.window("BTCUSDT", "5m", end_ms=T0 + 4 * w + 1, count=4, as_of_ms=T0 + 5 * w)
    for bad_count in (0, RETENTION_OPENS["5m"] + 1):
        with pytest.raises(CacheError, match="INVALID_COUNT"):
            live.window("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=bad_count, as_of_ms=T0 + 4 * w)

    # LIVE_PUBLIC finality grace boundary: close_ms + 1999 rejected, close_ms + 2000 accepted
    bad_live = _make_bar(open_ms=T0 + 2 * w, basis="DURABLE_PUBLICATION", receipt_ms=T0 + 3 * w + 1999)
    with pytest.raises(CacheError, match="FINALITY_GRACE_VIOLATION"):
        live.ingest((bad_live,))

    b2 = _make_bar(
        open_ms=T0 + 2 * w,
        basis="DURABLE_PUBLICATION",
        receipt_ms=T0 + 3 * w + 2000,
        available_ms=T0 + 4 * w + 1000,
    )
    b3 = _make_bar(
        open_ms=T0 + 3 * w,
        basis="DURABLE_PUBLICATION",
        receipt_ms=T0 + 4 * w + 2000,
        available_ms=T0 + 4 * w + 5000,
    )
    live.ingest((b2, b3))

    # Before b2/b3 publication visibility -> still WARMUP
    w_before = live.window("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=4, as_of_ms=T0 + 4 * w)
    assert w_before == Window("WARMUP", "FEATURE_WARMUP:5m", 0, 4, 0, None, ())

    # At b2 visibility, b3 not yet visible -> b3 missing after observed b2 -> DATA_GAP
    w_mid = live.window("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=4, as_of_ms=b2.available_ms)
    assert w_mid == Window("DATA_GAP", "DATA_GAP:5m", 1, 4, 1, None, ())

    # At b3 visibility -> contiguous suffix [2w, 4w) with earlier [0, 2w) absent -> WARMUP
    w_suffix = live.window("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=4, as_of_ms=b3.available_ms)
    assert w_suffix == Window("WARMUP", "FEATURE_WARMUP:5m", 1, 4, 2, None, ())
    assert live.missing("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=4, as_of_ms=b3.available_ms) == (
        (T0, T0 + 2 * w),
    )

    # Shorter subwindow over contiguous suffix succeeds OK
    sub = live.window("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=2, as_of_ms=b3.available_ms)
    assert sub.status == "OK"
    assert sub.watermark_ms == T0 + 4 * w
    assert [b.open_ms for b in sub.bars] == [T0 + 2 * w, T0 + 3 * w]

    # Backfill b0 (leaving b1 absent -> internal hole)
    b0 = _make_bar(open_ms=T0, basis="DURABLE_PUBLICATION", receipt_ms=T0 + 5 * w, available_ms=T0 + 5 * w)
    live.ingest((b0,))
    hole = live.window("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=4, as_of_ms=b0.available_ms)
    assert hole == Window("DATA_GAP", "DATA_GAP:5m", 2, 4, 3, T0 + w, ())

    # Tail gap after earlier history: query [4w, 6w) when b0..b3 exist -> DATA_GAP (not WARMUP)
    tail_gap = live.window("BTCUSDT", "5m", end_ms=T0 + 6 * w, count=2, as_of_ms=T0 + 6 * w)
    assert tail_gap == Window("DATA_GAP", "DATA_GAP:5m", 0, 2, 0, None, ())

    # Cross-lane isolation: RESEARCH_OFFLINE remains independent (empty WARMUP)
    offline = RollingCache(root, "RESEARCH_OFFLINE", create=True)
    assert offline.window("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=4, as_of_ms=T0 + 5 * w).status == "WARMUP"


@pytest.mark.parametrize("frame", tuple(RETENTION_OPENS))
def test_c04_retention_pruning_and_inclusive_boundary(tmp_path: Path, frame: str) -> None:
    root = _private_root(tmp_path)
    cache = RollingCache(root, "RESEARCH_OFFLINE", create=True)
    width = FRAMES_MS[frame]
    cap = RETENTION_OPENS[frame]

    bars = tuple(_make_bar(frame=frame, open_ms=T0 + i * width, basis="ARCHIVE_FINAL_BAR") for i in range(cap))
    cache.ingest(bars)

    # Exact cap query succeeds
    ok = cache.window("BTCUSDT", frame, end_ms=T0 + cap * width, count=cap, as_of_ms=T0 + cap * width)
    assert ok.status == "OK" and ok.observed == cap

    # Add 1 newer bar -> shifts floor from T0 to T0 + width, pruning T0
    newer = _make_bar(frame=frame, open_ms=T0 + cap * width, basis="ARCHIVE_FINAL_BAR")
    cache.ingest((newer,))

    # Inclusive floor T0 + width succeeds
    ok2 = cache.window(
        "BTCUSDT", frame, end_ms=T0 + (cap + 1) * width, count=cap, as_of_ms=T0 + (cap + 1) * width
    )
    assert ok2.status == "OK" and ok2.bars[0].open_ms == T0 + width

    # Predating floor (start_ms = T0) raises exact ValueError("OUT_OF_RETENTION")
    with pytest.raises(ValueError, match="^OUT_OF_RETENTION$") as q_exc:
        cache.window("BTCUSDT", frame, end_ms=T0 + cap * width, count=cap, as_of_ms=T0 + cap * width)
    assert type(q_exc.value) is ValueError

    # Writing predating floor raises exact ValueError("OUT_OF_RETENTION")
    with pytest.raises(ValueError, match="^OUT_OF_RETENTION$") as w_exc:
        cache.ingest((_make_bar(frame=frame, open_ms=T0, basis="ARCHIVE_FINAL_BAR"),))
    assert type(w_exc.value) is ValueError


def test_c04_snapshot_isolation_and_version_refs(tmp_path: Path) -> None:
    root = _private_root(tmp_path)
    cache = RollingCache(root, "RESEARCH_OFFLINE", create=True)
    w = FRAMES_MS["5m"]
    b0 = _make_bar(open_ms=T0, basis="ARCHIVE_FINAL_BAR")
    b1 = _make_bar(open_ms=T0 + w, basis="ARCHIVE_FINAL_BAR")
    cache.ingest((b0,))

    with cache.snapshot() as reader:
        assert reader.window("BTCUSDT", "5m", end_ms=T0 + 2 * w, count=2, as_of_ms=T0 + 2 * w).observed == 1
        assert reader.missing("BTCUSDT", "5m", end_ms=T0 + 2 * w, count=2, as_of_ms=T0 + 2 * w) == (
            (T0 + w, T0 + 2 * w),
        )
        refs = reader.version_refs("BTCUSDT", "5m", end_ms=T0 + 2 * w, count=2, as_of_ms=T0 + 2 * w)
        assert refs == ((T0, 1, "ACCEPT", b0.row_sha, b0.source_sha, b0.source_sha),)
        # Second writer commits while snapshot open; reader cannot see uncommitted/later state
        # (writer waits on SQLite busy_timeout until snapshot releases)
        writer_done = threading.Event()
        writer_err: list[BaseException] = []

        def _bg_write() -> None:
            try:
                RollingCache(root, "RESEARCH_OFFLINE").ingest((b1,))
            except (CacheError, sqlite3.Error, OSError, ValueError) as exc:
                writer_err.append(exc)
            finally:
                writer_done.set()

        t = threading.Thread(target=_bg_write)
        t.start()
        assert not writer_done.wait(timeout=0.05)
        assert reader.window("BTCUSDT", "5m", end_ms=T0 + 2 * w, count=2, as_of_ms=T0 + 2 * w).observed == 1

    t.join(timeout=5)
    assert writer_done.is_set() and not writer_err
    assert cache.window("BTCUSDT", "5m", end_ms=T0 + 2 * w, count=2, as_of_ms=T0 + 2 * w).observed == 2
    with pytest.raises(CacheError, match="SNAPSHOT_CLOSED"):
        reader.window("BTCUSDT", "5m", end_ms=T0 + 2 * w, count=2, as_of_ms=T0 + 2 * w)


# ---------------------------------------------------------------------------
# C05: Concurrency, crash/hot-journal recovery, conflict/resolve/audit, oracle
# ---------------------------------------------------------------------------


def test_c05_concurrent_two_readers_and_two_writers(tmp_path: Path) -> None:
    root = _private_root(tmp_path)
    RollingCache(root, "RESEARCH_OFFLINE", create=True)
    w = FRAMES_MS["5m"]

    def _writer(sym: str) -> int:
        c = RollingCache(root, "RESEARCH_OFFLINE")
        last = 0
        for i in range(10):
            last = c.ingest((_make_bar(symbol=sym, open_ms=T0 + i * w, basis="ARCHIVE_FINAL_BAR"),))
        return last

    def _reader(sym: str) -> int:
        c = RollingCache(root, "RESEARCH_OFFLINE")
        max_obs = 0
        for _ in range(15):
            win = c.window(sym, "5m", end_ms=T0 + 10 * w, count=10, as_of_ms=T0 + 10 * w)
            assert win.status in {"WARMUP", "DATA_GAP", "OK"}
            max_obs = max(max_obs, win.observed)
        return max_obs

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(_writer, "BTCUSDT"),
            pool.submit(_writer, "ETHUSDT"),
            pool.submit(_reader, "BTCUSDT"),
            pool.submit(_reader, "ETHUSDT"),
        ]
        results = [f.result() for f in futs]
    assert min(results[:2]) >= 10


def test_c05_crash_hot_journal_recovery_and_corrupt_fail_closed(tmp_path: Path) -> None:
    root = _private_root(tmp_path)
    cache = RollingCache(root, "RESEARCH_OFFLINE", create=True)
    w = FRAMES_MS["5m"]
    seed_bars = tuple(_make_bar(open_ms=T0 + i * w, basis="ARCHIVE_FINAL_BAR") for i in range(40))
    assert cache.ingest(seed_bars) == 1

    # Pre-commit Python exception rollback leaves DB generation and rows untouched
    bar_40 = _make_bar(open_ms=T0 + 40 * w, basis="ARCHIVE_FINAL_BAR")
    with (
        pytest.raises(RuntimeError, match="simulated precommit abort"),
        cache._write_connection() as db,
    ):
        db.execute(
            "INSERT INTO versions(symbol,frame,open_ms,rev,close_ms,available_ms,"
            "receipt_ms,generation,action,basis,source_sha,row_sha,payload,"
            "chosen_rev,evidence_sha) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "BTCUSDT", "5m", bar_40.open_ms, 1, bar_40.close_ms, bar_40.available_ms,
                None, 99, "ACCEPT", "ARCHIVE_FINAL_BAR", bar_40.source_sha, bar_40.row_sha,
                '["100","105","95","102","10",null,null,null,null]', None, bar_40.source_sha,
            ),
        )
        db.execute("UPDATE meta SET generation=99 WHERE id=1")
        raise RuntimeError("simulated precommit abort")
    pre_win = cache.window("BTCUSDT", "5m", end_ms=T0 + 41 * w, count=41, as_of_ms=T0 + 41 * w)
    assert pre_win.status == "DATA_GAP" and pre_win.generation == 1 and pre_win.observed == 40

    # Child process loss before commit leaves zero partial writes
    pid_pre = os.fork()
    if pid_pre == 0:
        conn = sqlite3.connect(cache.path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE meta SET generation=77 WHERE id=1")
        os._exit(41)
    _, st_pre = os.waitpid(pid_pre, 0)
    assert os.waitstatus_to_exitcode(st_pre) == 41
    assert cache.window("BTCUSDT", "5m", end_ms=T0 + 40 * w, count=40, as_of_ms=T0 + 40 * w).generation == 1

    # Child process loss immediately after commit preserves committed state
    pid_post = os.fork()
    if pid_post == 0:
        RollingCache(root, "RESEARCH_OFFLINE").ingest((bar_40,))
        os._exit(42)
    _, st_post = os.waitpid(pid_post, 0)
    assert os.waitstatus_to_exitcode(st_post) == 42
    post_win = cache.window("BTCUSDT", "5m", end_ms=T0 + 41 * w, count=41, as_of_ms=T0 + 41 * w)
    assert post_win.status == "OK" and post_win.generation == 2 and post_win.observed == 41

    # Genuine hot-journal creation via spilled dirty page + abrupt process exit
    pid_hot = os.fork()
    if pid_hot == 0:
        conn = sqlite3.connect(cache.path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE versions SET payload=? WHERE symbol='BTCUSDT' AND frame='5m'",
            ('["99","99","99","99","1",null,null,null,null]',),
        )
        os._exit(91)
    _, st_hot = os.waitpid(pid_hot, 0)
    assert os.waitstatus_to_exitcode(st_hot) == 91

    journal_path = cache.path.with_name("bars.sqlite-journal")
    assert journal_path.exists()

    # Read-only open/snapshot fails SOURCE_UNAVAILABLE without deleting hot journal
    with pytest.raises(CacheError, match="SOURCE_UNAVAILABLE"):
        RollingCache(root, "RESEARCH_OFFLINE", create=False)
    assert journal_path.exists()
    with pytest.raises(CacheError, match="SOURCE_UNAVAILABLE"):
        cache.window("BTCUSDT", "5m", end_ms=T0 + 41 * w, count=41, as_of_ms=T0 + 41 * w)
    assert journal_path.exists()

    # Normal writer open recovers hot journal, verifies quick_check, restores clean state
    recovered = RollingCache(root, "RESEARCH_OFFLINE", create=True)
    assert not journal_path.exists()
    win = recovered.window("BTCUSDT", "5m", end_ms=T0 + 41 * w, count=41, as_of_ms=T0 + 41 * w)
    assert win.status == "OK" and win.generation == 2 and win.observed == 41
    assert win.bars[0].open == D("100.00")

    # Corrupt database header & B-tree payload bytes fail closed without deleting or recreating
    bad_root = _private_root(tmp_path, "corrupt_state")
    bad_cache = RollingCache(bad_root, "RESEARCH_OFFLINE", create=True)
    bad_cache.ingest((_make_bar(open_ms=T0, basis="ARCHIVE_FINAL_BAR"),))
    raw_orig = bad_cache.path.read_bytes()

    raw_payload = bytearray(raw_orig)
    raw_payload[-120:-20] = b"\xff" * 100
    bad_cache.path.write_bytes(bytes(raw_payload))
    with pytest.raises(CacheError, match="CACHE_CORRUPT"):
        bad_cache.window("BTCUSDT", "5m", end_ms=T0 + w, count=1, as_of_ms=T0 + w)
    assert bad_cache.path.read_bytes() == bytes(raw_payload)

    raw_hdr = bytearray(raw_orig)
    raw_hdr[0:16] = b"BAD_SQLITE_HDR!\x00"
    bad_cache.path.write_bytes(bytes(raw_hdr))
    with pytest.raises(CacheError, match="CACHE_CORRUPT"):
        RollingCache(bad_root, "RESEARCH_OFFLINE", create=False)
    with pytest.raises(CacheError, match="CACHE_CORRUPT"):
        RollingCache(bad_root, "RESEARCH_OFFLINE", create=True)
    assert bad_cache.path.read_bytes() == bytes(raw_hdr)


def test_c05_conflict_resolve_audit_16_cap_and_pit_event_oracle(tmp_path: Path) -> None:
    root = _private_root(tmp_path)
    cache = RollingCache(root, "RESEARCH_OFFLINE", create=True)
    w = FRAMES_MS["5m"]

    # Pure-Python event-log oracle modeling every committed version entry
    oracle_log: list[dict[str, object]] = []

    def _oracle_select(end_ms: int, count: int, as_of_ms: int) -> tuple[int, dict[int, dict[str, object]]]:
        start_ms = end_ms - count * w
        selected: dict[int, dict[str, object]] = {}
        for ev in oracle_log:
            if ev["open_ms"] >= start_ms and ev["open_ms"] < end_ms and ev["available_ms"] <= as_of_ms:  # type: ignore[operator]
                k = int(ev["open_ms"])  # type: ignore[arg-type]
                if k not in selected or (ev["available_ms"], ev["rev"]) >= (selected[k]["available_ms"], selected[k]["rev"]):  # type: ignore[operator]
                    selected[k] = ev
        return start_ms, selected

    def _oracle_window(end_ms: int, count: int, as_of_ms: int) -> tuple[str, int, int, int | None, tuple[Decimal, ...]]:
        start_ms, selected = _oracle_select(end_ms, count, as_of_ms)
        gen = max((int(v["generation"]) for v in selected.values()), default=0)  # type: ignore[arg-type]
        obs = sum(1 for v in selected.values() if v["action"] == "ACCEPT")
        wm: int | None = None
        cur = start_ms
        while cur < end_ms:
            v = selected.get(cur)
            if v is None or v["action"] != "ACCEPT":
                break
            wm = cur + w
            cur += w
        if any(v["action"] != "ACCEPT" for v in selected.values()):
            return ("DATA_GAP", gen, obs, wm, ())
        if obs == count:
            closes = tuple(selected[k]["close"] for k in range(start_ms, end_ms, w))  # type: ignore[misc]
            return ("OK", gen, obs, wm, closes)  # type: ignore[return-value]
        suffix_start = end_ms - obs * w
        is_suffix = obs == 0 or min(selected) == suffix_start
        has_earlier = any(
            int(ev["open_ms"]) < start_ms and int(ev["available_ms"]) <= as_of_ms  # type: ignore[arg-type]
            for ev in oracle_log
        )
        status = "WARMUP" if (is_suffix and not has_earlier) else "DATA_GAP"
        return (status, gen, obs, wm, ())

    def _oracle_missing(end_ms: int, count: int, as_of_ms: int) -> tuple[tuple[int, int], ...]:
        start_ms, selected = _oracle_select(end_ms, count, as_of_ms)
        spans: list[tuple[int, int]] = []
        run_start: int | None = None
        for cur in range(start_ms, end_ms, w):
            if cur not in selected:
                if run_start is None:
                    run_start = cur
            elif run_start is not None:
                spans.append((run_start, cur))
                run_start = None
        if run_start is not None:
            spans.append((run_start, end_ms))
        return tuple(spans)

    def _oracle_version_refs(
        end_ms: int, count: int, as_of_ms: int
    ) -> tuple[tuple[int, int, str, str, str, str], ...]:
        _, selected = _oracle_select(end_ms, count, as_of_ms)
        return tuple(
            (
                int(v["open_ms"]),  # type: ignore[arg-type]
                int(v["rev"]),  # type: ignore[arg-type]
                str(v["action"]),
                str(v["row_sha"]),
                str(v["source_sha"]),
                str(v["evidence_sha"]),
            )
            for k in sorted(selected)
            for v in (selected[k],)
        )

    def _record_ingest(
        bar: WriteBar, gen: int, rev: int, action: str, *, evidence_sha: str | None = None
    ) -> None:
        oracle_log.append({
            "open_ms": bar.open_ms,
            "rev": rev,
            "available_ms": bar.available_ms,
            "generation": gen,
            "action": action,
            "close": bar.close,
            "row_sha": bar.row_sha,
            "source_sha": bar.source_sha,
            "evidence_sha": bar.source_sha if evidence_sha is None else evidence_sha,
        })

    # Gen 1: ingest 3 bars [0, 3w)
    b0 = _make_bar(open_ms=T0, close=D("101.00"))
    b1 = _make_bar(open_ms=T0 + w, close=D("102.00"), available_ms=T0 + 2 * w + 10_000)
    b2 = _make_bar(open_ms=T0 + 2 * w, close=D("103.00"))
    assert cache.ingest((b0, b1, b2)) == 1
    for b in (b0, b1, b2):
        _record_ingest(b, 1, 1, "ACCEPT")

    # Out-of-order conflict (< head.available_ms while still >= close_ms) rejected
    b1_oob = _make_bar(open_ms=T0 + w, close=D("102.50"), available_ms=b1.available_ms - 1)
    with pytest.raises(CacheError, match="OUT_OF_ORDER_AVAILABLE_MS"):
        cache.ingest((b1_oob,))

    # Gen 2: conflict on b1 at same timestamp tie (rev=2), plus repeat conflict no-op
    b1_conf = _make_bar(open_ms=T0 + w, close=D("102.50"), available_ms=b1.available_ms)
    assert cache.ingest((b1_conf,)) == 2
    _record_ingest(b1_conf, 2, 2, "CONFLICT")
    assert cache.ingest((b1_conf,)) == 2  # repeat conflict no-op

    # missing() excludes CONFLICT key!
    assert cache.missing("BTCUSDT", "5m", end_ms=T0 + 4 * w, count=4, as_of_ms=T0 + 4 * w) == (
        (T0 + 3 * w, T0 + 4 * w),
    )

    # REVISION_RACE and invalid audit_ms / choose_rev rejections
    audit_restore = _sha("audit-restore-1")
    with pytest.raises(CacheError, match="REVISION_RACE"):
        cache.resolve("BTCUSDT", "5m", T0 + w, expected_rev=1, choose_rev=1, audit_ms=T0 + 10 * w, evidence_sha=audit_restore)
    with pytest.raises(CacheError, match="INVALID_AUDIT_MS"):
        cache.resolve("BTCUSDT", "5m", T0 + w, expected_rev=2, choose_rev=1, audit_ms=b1_conf.available_ms, evidence_sha=audit_restore)

    # Gen 3: resolve b1 -> choose rev=1 (restore original close 102.00)
    t_res1 = T0 + 10 * w
    assert cache.resolve("BTCUSDT", "5m", T0 + w, expected_rev=2, choose_rev=1, audit_ms=t_res1, evidence_sha=audit_restore) == 3
    _record_ingest(replace(b1, available_ms=t_res1), 3, 3, "ACCEPT", evidence_sha=audit_restore)

    # Idempotent audit replay returns 3 without writing; conflicting params fail AUDIT_DIGEST_CONFLICT
    bytes_after_res1 = cache.path.read_bytes()
    assert cache.resolve("BTCUSDT", "5m", T0 + w, expected_rev=2, choose_rev=1, audit_ms=t_res1, evidence_sha=audit_restore) == 3
    assert cache.path.read_bytes() == bytes_after_res1
    with pytest.raises(CacheError, match="AUDIT_DIGEST_CONFLICT"):
        cache.resolve("BTCUSDT", "5m", T0 + w, expected_rev=2, choose_rev=2, audit_ms=t_res1, evidence_sha=audit_restore)

    # Replaying previously ingested original conflict evidence (b1_conf) after resolution is a no-op!
    assert cache.ingest((b1_conf,)) == 3
    assert cache.path.read_bytes() == bytes_after_res1

    # Gen 4: invalidate b1 (cannot choose_rev=3 since 3 is derived resolve)
    t_inv = T0 + 12 * w
    audit_inv = _sha("audit-invalidate")
    with pytest.raises(CacheError, match="INVALID_CHOOSE_REV"):
        cache.resolve("BTCUSDT", "5m", T0 + w, expected_rev=3, choose_rev=3, audit_ms=t_inv, evidence_sha=_sha("bad-rev"))
    assert cache.resolve("BTCUSDT", "5m", T0 + w, expected_rev=3, choose_rev=None, audit_ms=t_inv, evidence_sha=audit_inv) == 4
    _record_ingest(replace(b1, available_ms=t_inv), 4, 4, "INVALIDATE", evidence_sha=audit_inv)

    # Repeating b1 or b1_conf while invalidated is a no-op; key remains invalid
    assert cache.ingest((b1,)) == 4
    assert cache.ingest((b1_conf,)) == 4

    # Gen 5: restore b1 to rev=2 (102.50) via new audit
    t_res2 = T0 + 14 * w
    audit_res2 = _sha("audit-restore-2")
    assert cache.resolve("BTCUSDT", "5m", T0 + w, expected_rev=4, choose_rev=2, audit_ms=t_res2, evidence_sha=audit_res2) == 5
    _record_ingest(replace(b1_conf, available_ms=t_res2), 5, 5, "ACCEPT", evidence_sha=audit_res2)

    # Gen 6: distinct subsequent evidence showing a reversion to 101.80 -> goes to conflict review
    t_rev = T0 + 16 * w
    b1_reversion = _make_bar(open_ms=T0 + w, close=D("101.80"), available_ms=t_rev, source_sha=_sha("reversion-src"))
    assert cache.ingest((b1_reversion,)) == 6
    _record_ingest(b1_reversion, 6, 6, "CONFLICT")

    # Compare cache against event-log oracle across all key PIT boundaries and subwindows
    pit_times = (
        b1.close_ms,
        b1.available_ms - 1,
        b1.available_ms,
        T0 + 3 * w,
        t_res1 - 1,
        t_res1,
        t_inv - 1,
        t_inv,
        t_res2 - 1,
        t_res2,
        t_rev - 1,
        t_rev,
    )
    for t in pit_times:
        for start_idx, end_idx in ((0, 3), (0, 2), (2, 3), (0, 1)):
            end_ms = T0 + end_idx * w
            if t < end_ms:
                with pytest.raises(CacheError, match="AS_OF_BEFORE_END"):
                    cache.window("BTCUSDT", "5m", end_ms=end_ms, count=end_idx - start_idx, as_of_ms=t)
                continue
            win = cache.window(
                "BTCUSDT", "5m", end_ms=end_ms, count=end_idx - start_idx, as_of_ms=t
            )
            o_status, o_gen, o_obs, o_wm, o_closes = _oracle_window(
                end_ms, end_idx - start_idx, t
            )
            assert (win.status, win.generation, win.observed, win.watermark_ms) == (
                o_status,
                o_gen,
                o_obs,
                o_wm,
            ), (t, start_idx, end_idx, win)
            assert tuple(b.close for b in win.bars) == o_closes
            assert cache.missing(
                "BTCUSDT", "5m", end_ms=end_ms, count=end_idx - start_idx, as_of_ms=t
            ) == _oracle_missing(end_ms, end_idx - start_idx, t)
            assert cache.version_refs(
                "BTCUSDT", "5m", end_ms=end_ms, count=end_idx - start_idx, as_of_ms=t
            ) == _oracle_version_refs(end_ms, end_idx - start_idx, t)

    # 16-version cap per key
    cur_t = t_rev
    for rev in range(7, MAX_VERSIONS_PER_KEY + 1):
        cur_t += 1000
        nxt = _make_bar(open_ms=T0 + w, close=D(f"101.{rev:02d}"), available_ms=cur_t)
        cache.ingest((nxt,))
    with pytest.raises(CacheError, match="MAX_VERSIONS_EXCEEDED"):
        cache.ingest((_make_bar(open_ms=T0 + w, close=D("101.99"), available_ms=cur_t + 1000),))
    with pytest.raises(CacheError, match="MAX_VERSIONS_EXCEEDED"):
        cache.resolve(
            "BTCUSDT", "5m", T0 + w, expected_rev=MAX_VERSIONS_PER_KEY, choose_rev=1,
            audit_ms=cur_t + 1000, evidence_sha=_sha("overflow-resolve"),
        )
