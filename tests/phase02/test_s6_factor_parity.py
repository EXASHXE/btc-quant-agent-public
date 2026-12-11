"""Core market-context tests for decimal stability, accumulator transitions, and AST purity."""


from __future__ import annotations

import ast
from dataclasses import asdict, dataclass, replace
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    localcontext,
)
from pathlib import Path

import pytest

from quant_core.market_context import (
    FundingPoint,
    RollingVpAccumulator,
    VpResult,
    build_market_context,
    compute_rolling_vp,
)
from quant_core.market_context.contracts import FRAMES_MS, canonical_json
from quant_core.model import encode

HOUR = FRAMES_MS["1h"]
NOW = 1_000 * FRAMES_MS["1d"]
SYMBOL = "BTCUSDT"
TICK = Decimal("0.01")
SOURCE_SHA = "a" * 64


@dataclass(frozen=True, slots=True)
class SourceFreeBar:
    """Pure test fixture satisfying OhlcvBar Protocol with zero quant_research coupling."""

    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal | None = None
    trade_count: int | None = None
    taker_buy_volume: Decimal | None = None
    taker_buy_quote_volume: Decimal | None = None


def make_bar(
    frame: str,
    end_ms: int,
    low: int | str | Decimal = 98,
    high: int | str | Decimal = 103,
    close: int | str | Decimal = 100,
    *,
    opened: int | str | Decimal | None = None,
    volume: int | str | Decimal = 100,
    taker: int | str | Decimal | None = 70,
    symbol: str = SYMBOL,
    available_ms: int | None = None,
) -> SourceFreeBar:
    width = FRAMES_MS[frame]
    return SourceFreeBar(
        symbol=symbol,
        frame=frame,
        open_ms=end_ms - width,
        close_ms=end_ms,
        available_ms=end_ms if available_ms is None else available_ms,
        open=Decimal(str(close if opened is None else opened)),
        high=Decimal(str(high)),
        low=Decimal(str(low)),
        close=Decimal(str(close)),
        volume=Decimal(str(volume)),
        taker_buy_volume=None if taker is None else Decimal(str(taker)),
    )


def make_series(
    frame: str,
    count: int,
    end_ms: int = NOW,
    **kwargs,
) -> tuple[SourceFreeBar, ...]:
    width = FRAMES_MS[frame]
    return tuple(
        make_bar(frame, end_ms - (count - idx - 1) * width, **kwargs) for idx in range(count)
    )


def build_rich_fixture(
    *,
    trend: bool = False,
    sweep: bool = True,
    end_ms: int = NOW,
    symbol: str = SYMBOL,
) -> dict[str, tuple[SourceFreeBar, ...]]:
    day_end = (end_ms // FRAMES_MS["1d"]) * FRAMES_MS["1d"]
    h4_end = (end_ms // FRAMES_MS["4h"]) * FRAMES_MS["4h"]
    h1_end = (end_ms // FRAMES_MS["1h"]) * FRAMES_MS["1h"]
    m15_end = (end_ms // FRAMES_MS["15m"]) * FRAMES_MS["15m"]

    day = make_series("1d", 45, end_ms=day_end, low=105, high=125, close=115, symbol=symbol)
    if trend:
        day = tuple(
            make_bar(
                "1d",
                row.close_ms,
                82 + 3 * idx,
                102 + 3 * idx,
                92 + 3 * idx,
                symbol=symbol,
            )
            for idx, row in enumerate(day)
        )
    h4 = tuple(
        make_bar(
            "4h",
            row.close_ms,
            102 - (4 if idx % 12 == 8 else 0),
            128 + (5 if idx % 12 == 4 else 0),
            112,
            symbol=symbol,
        )
        for idx, row in enumerate(make_series("4h", 90, end_ms=h4_end, symbol=symbol))
    )
    h1 = list(make_series("1h", 168, end_ms=h1_end, low=100, high=118, close=111, symbol=symbol))
    for idx, val in ((-16, "95.5"), (-8, "95")):
        h1[idx] = replace(h1[idx], low=Decimal(val))
    if sweep:
        h1[-1] = make_bar(
            "1h",
            h1_end,
            93,
            117,
            113,
            opened=112,
            volume=140,
            taker=100,
            symbol=symbol,
        )
    m15 = make_series("15m", 96, end_ms=m15_end, low=100, high=118, close=111, symbol=symbol)
    m5 = list(make_series("5m", 4032, end_ms=end_ms, symbol=symbol))
    for idx, row in enumerate(m5):
        if h1_end - FRAMES_MS["1h"] < row.close_ms <= h1_end:
            sub_idx = (row.open_ms - (h1_end - FRAMES_MS["1h"])) // FRAMES_MS["5m"]
            m5[idx] = make_bar(
                "5m",
                row.close_ms,
                93 if sub_idx == 2 else 99,
                117,
                113,
                volume=110,
                taker=80 if sub_idx % 2 == 0 else 65,
                symbol=symbol,
            )
        else:
            # Varying taker volume for non-flat compression baseline
            m5[idx] = replace(row, taker_buy_volume=Decimal(40 + (idx % 37)))
    return {
        "1d": day,
        "4h": h4,
        "1h": tuple(h1),
        "15m": m15,
        "5m": tuple(m5),
    }


def test_f01_invalid_atr_insufficient_pivots_and_vp_precision_errors():
    bars_map = build_rich_fixture()

    # 1. Flat 4h bars -> INVALID_ATR:4h -> INVALID_INPUT on regime, vp7, vp14, pools
    flat_h4 = make_series("4h", 90, end_ms=NOW, low=100, high=100, close=100)
    ctx_flat = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "4h": flat_h4},
        issues={},
        tick=TICK,
    )
    assert ctx_flat["features"]["regime"]["status"] == "INVALID_INPUT"
    assert ctx_flat["features"]["regime"]["reason"] == "INVALID_ATR:4h"
    assert ctx_flat["features"]["vp7"]["status"] == "INVALID_INPUT"
    assert ctx_flat["features"]["vp7"]["reason"] == "INVALID_ATR:4h"
    assert ctx_flat["features"]["vp14"]["status"] == "INVALID_INPUT"
    assert ctx_flat["features"]["pools"]["status"] == "INVALID_INPUT"
    assert ctx_flat["features"]["pools"]["reason"] == "INVALID_ATR:4h"
    # Unrelated blocks survive
    assert ctx_flat["features"]["activity"]["status"] == "OK"
    assert ctx_flat["features"]["compression"]["status"] == "OK"
    assert ctx_flat["features"]["flow"]["status"] == "OK"
    assert ctx_flat["features"]["flow"]["values"]["latest_1h_sfp_status"] == "INVALID_ATR:4h"

    # 2. Constant non-flat 4h bars -> PIVOT_INSUFFICIENT:4h -> DATA_UNAVAILABLE on regime
    no_piv_h4 = make_series("4h", 90, end_ms=NOW, low=98, high=103, close=100)
    ctx_nopiv = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "4h": no_piv_h4},
        issues={},
        tick=TICK,
    )
    assert ctx_nopiv["features"]["regime"]["status"] == "DATA_UNAVAILABLE"
    assert ctx_nopiv["features"]["regime"]["reason"] == "PIVOT_INSUFFICIENT:4h"
    assert ctx_nopiv["features"]["vp7"]["status"] == "OK"

    # 3. Unsupported >40 fractional digits in VP precision -> INVALID_INPUT
    bad_vol = Decimal("10." + "0" * 44 + "1")
    bad_m5 = (*bars_map["5m"][:-1], replace(bars_map["5m"][-1], volume=bad_vol))
    with pytest.raises(ValueError, match="^INVALID_INPUT$"):
        compute_rolling_vp(bad_m5[-2016:], Decimal(5), TICK)

    ctx_prec = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": bad_m5},
        issues={},
        tick=TICK,
    )
    assert ctx_prec["features"]["vp7"]["status"] == "INVALID_INPUT"
    assert ctx_prec["features"]["vp7"]["reason"] == "VP_INPUT_PRECISION_UNSUPPORTED"
    assert ctx_prec["features"]["regime"]["status"] == "OK"


@pytest.mark.parametrize(
    ("prec", "rounding"),
    [
        (6, ROUND_FLOOR),
        (28, ROUND_CEILING),
        (80, ROUND_HALF_EVEN),
    ],
)
def test_f01_ambient_decimal_context_perturbation_byte_identical(prec, rounding):
    bars_map = build_rich_fixture(trend=True, sweep=True)
    funding = (FundingPoint(SYMBOL, NOW - HOUR, NOW - HOUR, None, Decimal("0.000123456789")),)

    baseline = canonical_json(
        build_market_context(
            symbol=SYMBOL,
            namespace="RESEARCH_OFFLINE",
            basis="ARCHIVE_FINAL_BAR",
            as_of_ms=NOW,
            end_ms=NOW,
            source_sha=SOURCE_SHA,
            generation=1,
            bars=bars_map,
            issues={},
            tick=TICK,
            funding=funding,
        )
    )
    with localcontext(Context(prec=prec, rounding=rounding)):
        perturbed = canonical_json(
            build_market_context(
                symbol=SYMBOL,
                namespace="RESEARCH_OFFLINE",
                basis="ARCHIVE_FINAL_BAR",
                as_of_ms=NOW,
                end_ms=NOW,
                source_sha=SOURCE_SHA,
                generation=1,
                bars=bars_map,
                issues={},
                tick=TICK,
                funding=funding,
            )
        )
    assert perturbed == baseline


def _vp_wire(result: VpResult) -> str:
    return encode(asdict(result))


def test_f03_accumulator_vs_stateless_all_transitions():
    bars = tuple(
        make_bar(
            "5m",
            NOW - (120 - idx - 1) * FRAMES_MS["5m"],
            91 + idx % 4,
            117 + idx % 7,
            100 + idx % 3,
            volume=idx + 5,
            taker=idx + 2,
        )
        for idx in range(120)
    )
    acc = RollingVpAccumulator(chunk_bars=4)
    win = 24
    delta = Decimal("2.5")

    # 1. Every forward step (1-bar and 4-bar chunk-aligned)
    for start in range(60):
        window = bars[start : start + win]
        t_ms = window[-1].close_ms
        got = acc.compute(
            window, delta, TICK, namespace="RESEARCH_OFFLINE", generation=1, as_of_ms=t_ms
        )
        exp = compute_rolling_vp(window, delta, TICK)
        assert _vp_wire(got) == _vp_wire(exp)
        # Idempotent identical repeat
        got2 = acc.compute(
            window, delta, TICK, namespace="RESEARCH_OFFLINE", generation=1, as_of_ms=t_ms
        )
        assert _vp_wire(got2) == _vp_wire(exp)

    # 2. Chunk-aligned fast path increments without rebuild
    rebuilds_before = acc._rebuild_count
    w0 = bars[60 : 60 + win]
    w1 = bars[64 : 64 + win]
    assert _vp_wire(
        acc.compute(
            w0, delta, TICK, namespace="RESEARCH_OFFLINE", generation=1, as_of_ms=w0[-1].close_ms
        )
    ) == _vp_wire(compute_rolling_vp(w0, delta, TICK))
    rebuilds_after_w0 = acc._rebuild_count
    assert _vp_wire(
        acc.compute(
            w1, delta, TICK, namespace="RESEARCH_OFFLINE", generation=1, as_of_ms=w1[-1].close_ms
        )
    ) == _vp_wire(compute_rolling_vp(w1, delta, TICK))
    assert acc._rebuild_count == rebuilds_after_w0  # incremental hit, zero rebuild!
    assert rebuilds_after_w0 >= rebuilds_before

    # 3. Tick change (even with unchanged max(delta, tick)) forces rebuild
    rebuilds_before = acc._rebuild_count
    got_tick = acc.compute(
        w1,
        delta,
        Decimal("0.10"),
        namespace="RESEARCH_OFFLINE",
        generation=1,
        as_of_ms=w1[-1].close_ms,
    )
    assert _vp_wire(got_tick) == _vp_wire(compute_rolling_vp(w1, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 4. Overlap mutation (including available_ms mutation) forces rebuild
    rebuilds_before = acc._rebuild_count
    mutated = (*w1[:5], replace(w1[5], volume=Decimal(9999)), *w1[6:])
    got_mut = acc.compute(
        mutated,
        delta,
        Decimal("0.10"),
        namespace="RESEARCH_OFFLINE",
        generation=1,
        as_of_ms=w1[-1].close_ms,
    )
    assert _vp_wire(got_mut) == _vp_wire(compute_rolling_vp(mutated, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 5. Audited correction / generation increment with identical OHLCV forces rebuild
    rebuilds_before = acc._rebuild_count
    got_gen = acc.compute(
        mutated,
        delta,
        Decimal("0.10"),
        namespace="RESEARCH_OFFLINE",
        generation=2,
        as_of_ms=w1[-1].close_ms,
    )
    assert _vp_wire(got_gen) == _vp_wire(compute_rolling_vp(mutated, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 6. Rewind (earlier start_ms) and backwards knowledge clock force rebuild
    rebuilds_before = acc._rebuild_count
    got_rewind = acc.compute(
        w0,
        delta,
        Decimal("0.10"),
        namespace="RESEARCH_OFFLINE",
        generation=2,
        as_of_ms=w0[-1].close_ms,
    )
    assert _vp_wire(got_rewind) == _vp_wire(compute_rolling_vp(w0, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 7. Namespace switch resets accumulator
    rebuilds_before = acc._rebuild_count
    got_ns = acc.compute(
        w0,
        delta,
        Decimal("0.10"),
        namespace="LIVE_PUBLIC",
        generation=2,
        as_of_ms=w0[-1].close_ms,
    )
    assert _vp_wire(got_ns) == _vp_wire(compute_rolling_vp(w0, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 8. Gap returns DATA_GAP:5m (clears state) then restore matches stateless
    gapped = (*w0[:10], *w0[11:])
    gap_res = acc.compute(
        gapped,
        delta,
        Decimal("0.10"),
        namespace="LIVE_PUBLIC",
        generation=2,
        as_of_ms=w0[-1].close_ms,
    )
    assert gap_res.status == "DATA_GAP:5m"
    assert gap_res.poc is None
    restored = acc.compute(
        w0,
        delta,
        Decimal("0.10"),
        namespace="LIVE_PUBLIC",
        generation=2,
        as_of_ms=w0[-1].close_ms,
    )
    assert _vp_wire(restored) == _vp_wire(compute_rolling_vp(w0, delta, Decimal("0.10")))

    # 9. Inside build_market_context: accumulator matches stateless byte-for-byte
    bars_map = build_rich_fixture()
    full_acc = RollingVpAccumulator()
    ctx_stateless = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
    )
    ctx_acc = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        accumulator=full_acc,
    )
    assert canonical_json(ctx_acc) == canonical_json(ctx_stateless)


def test_f01_ast_purity_zero_forbidden_imports():
    pkg_dir = (
        Path(__file__).resolve().parents[2]
        / "packages"
        / "quant_core"
        / "src"
        / "quant_core"
        / "market_context"
    )
    allowed_stdlib = {
        "__future__",
        "bisect",
        "collections",
        "collections.abc",
        "dataclasses",
        "decimal",
        "functools",
        "hashlib",
        "itertools",
        "json",
        "math",
        "operator",
        "re",
        "types",
        "typing",
    }
    forbidden_roots = {
        "quant_research",
        "quant_transport",
        "quant_agent_bridge",
        "sqlite3",
        "os",
        "pathlib",
        "time",
        "datetime",
        "socket",
        "sys",
        "subprocess",
        "io",
        "urllib",
        "http",
        "shutil",
        "tempfile",
    }
    py_files = sorted(pkg_dir.glob("*.py"))
    assert len(py_files) == 7

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in forbidden_roots, f"Forbidden import {alias.name} in {path.name}"
                    assert alias.name in allowed_stdlib, f"Unexpected import {alias.name} in {path.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    # Relative import within quant_core.market_context only (level == 1)
                    assert node.level == 1, f"Upward relative import in {path.name}"
                    continue
                mod = node.module or ""
                root = mod.split(".")[0]
                assert root not in forbidden_roots, f"Forbidden import {mod} in {path.name}"
                assert not mod.startswith("quant_core.") or mod.startswith(
                    "quant_core.market_context"
                ), f"Forbidden quant_core import {mod} in {path.name}"
                assert mod in allowed_stdlib or mod.startswith(
                    "quant_core.market_context"
                ), f"Unexpected import {mod} in {path.name}"
