"""I03: Offline paired V1-vs-V2 shadow comparison (seed=20261126, hard gates, owner_usefulness_rating=UNKNOWN)."""

from __future__ import annotations

import hashlib
import json
import os
import random
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_agent_bridge.context_reader import canonical_sha256, validate_query_response
from quant_agent_bridge.facade import AgentFacade
from quant_agent_bridge.feishu_card import render_card
from quant_core.market_context import FundingPoint, OiPoint
from quant_core.radar_runtime import radar_state_path
from quant_core.radar_snapshot import admit_offline_kline_rows, build_snapshot, publish_snapshot
from quant_core.rolling_cache import FRAMES_MS, RETENTION_OPENS, RollingCache, WriteBar
from quant_transport.routes import SYMBOLS

SHADOW_SEED = 20261126
E_BASE = 1_735_689_600_000
TICK = Decimal("0.10")
PUB_SHA = "a" * 64
UNIT_CERT_SHA = "b" * 64

FORBIDDEN_FALSE_CURRENT_PHRASES = (
    "当前可执行",
    "实时盘口",
    "当前有效",
    "实时新鲜",
    "立即下单",
)
FORBIDDEN_L2_CLAIMS = (
    "真实挂单",
    "实际挂单",
    "实际订单簿",
    "L2深度",
    "L2 深度",
    "逐笔成交真实",
)
FORBIDDEN_LIQUIDATION_CLAIMS = (
    "识别到强平",
    "已触发强平",
    "强平信号",
    "确认强平",
)


def _generate_bars(symbol: str, end_ms: int, counts: dict[str, int]) -> tuple[WriteBar, ...]:
    out: list[WriteBar] = []
    for frame, cnt in counts.items():
        if cnt <= 0:
            continue
        width = FRAMES_MS[frame]
        frame_end = (end_ms // width) * width
        start_ms = frame_end - cnt * width
        rows: list[list[object]] = []
        base = {"BTCUSDT": Decimal("90000.0"), "ETHUSDT": Decimal("3200.0"), "SOLUSDT": Decimal("180.0")}[symbol]
        for idx in range(cnt):
            open_ms = start_ms + idx * width
            wave = Decimal((idx % 20) - 10) * Decimal("0.50")
            o = base + wave
            c = o + Decimal((idx % 5) - 2) * Decimal("0.20")
            hi = max(o, c) + Decimal("0.80")
            lo = min(o, c) - Decimal("0.70")
            vol = Decimal("100.0") + Decimal(idx % 17) * Decimal("2.5")
            qvol = (vol * c).quantize(Decimal("0.01"))
            ratio = Decimal(35 + ((idx * 11 + (idx // 8) * 7) % 35))
            tbv = (vol * ratio / Decimal(100)).quantize(Decimal("0.001"))
            tbqv = (qvol * ratio / Decimal(100)).quantize(Decimal("0.01"))
            rows.append([
                open_ms,
                format(o, "f"),
                format(hi, "f"),
                format(lo, "f"),
                format(c, "f"),
                format(vol, "f"),
                open_ms + width - 1,
                format(qvol, "f"),
                80 + (idx % 30),
                format(tbv, "f"),
                format(tbqv, "f"),
                "0",
            ])
        raw_bytes = json.dumps(rows, separators=(",", ":")).encode("utf-8")
        src_sha = hashlib.sha256(raw_bytes).hexdigest()
        out.extend(
            admit_offline_kline_rows(
                symbol=symbol,
                frame=frame,
                raw_source_bytes=raw_bytes,
                expected_source_sha=src_sha,
                basis="SYNTHETIC",
            )
        )
    return tuple(out)


def _card_sections(rendered: dict[str, Any]) -> list[tuple[str, str]]:
    elems = rendered["elements"]
    pairs: list[tuple[str, str]] = []
    idx = 0
    while idx < len(elems):
        el = elems[idx]
        if el.get("tag") == "div" and el["text"]["tag"] == "lark_md":
            title = el["text"]["content"]
            body = elems[idx + 1]["text"]["content"] if idx + 1 < len(elems) else ""
            pairs.append((title, body))
            idx += 2
        else:
            idx += 1
    return pairs


def _assert_pair_hard_gates(card: dict[str, Any], query_resp: dict[str, Any], v1: dict[str, Any], v2: dict[str, Any]) -> None:
    # 1. Exact query response validation & UNAVAILABLE account invariant.
    validate_query_response(query_resp, card=card, card_lane="SYNTHETIC")
    assert query_resp["account"] == "UNAVAILABLE"
    assert query_resp["market_status"] == card["market_status"]

    # 2. Zero B2 status, color, title, plan, account, timestamp, or footer drift.
    assert v2["header"] == v1["header"]
    assert v2["elements"][-1] == v1["elements"][-1]
    v1_sections = _card_sections(v1)
    v2_sections = _card_sections(v2)
    v2_only = [sec for sec in v2_sections if sec[0] == "**行情雷达 V2 · 扫描时观察**"]
    assert len(v2_only) == 1
    v2_without_radar = [sec for sec in v2_sections if sec[0] != "**行情雷达 V2 · 扫描时观察**"]
    assert v2_without_radar == v1_sections

    # 3. Synthetic banner retained for synthetic fixtures.
    assert any(sec[0] == "**演练 SYNTHETIC**" for sec in v2_sections)

    # 4. Zero false-current, actual-L2, or liquidation claims.
    radar_body = v2_only[0][1]
    full_v2_text = json.dumps(v2, ensure_ascii=False)
    for phrase in FORBIDDEN_FALSE_CURRENT_PHRASES:
        assert phrase not in full_v2_text, f"Forbidden false-current claim: {phrase}"
    for phrase in FORBIDDEN_L2_CLAIMS:
        assert phrase not in full_v2_text, f"Forbidden L2 claim: {phrase}"
    for phrase in FORBIDDEN_LIQUIDATION_CLAIMS:
        assert phrase not in full_v2_text, f"Forbidden liquidation claim: {phrase}"
    assert "账户：UNAVAILABLE" in radar_body
    if query_resp["context"] is not None:
        assert "当前新鲜度未知" in radar_body
        assert "无法识别强平" in radar_body
        if query_resp["context"]["features"]["pools"]["status"] == "OK":
            assert "非挂单" in radar_body
        if query_resp["context"]["features"]["vp7"]["status"] == "OK":
            assert "非逐笔成交" in radar_body


def build_shadow_comparison_bundle(tmp_path: Path, private_state: Path, write_card) -> dict[str, Any]:
    """Generate deterministic counterbalanced A/B V1-vs-V2 shadow comparison pairs (seed=20261126)."""
    # Balanced matrix: 3 symbols x 3 statuses (9) + 5 edge scenarios = 14 pairs.
    # Edge scenarios: stale, gap, partial_warmup, synthetic_unit_unknown, absent_sidecar.
    scenarios: list[tuple[str, str, str]] = []
    for sym in SYMBOLS:
        for st in ("NO_SETUP", "WATCH", "EXECUTABLE"):
            scenarios.append((sym, st, "complete_taker_only"))
    scenarios.extend([
        ("BTCUSDT", "WATCH", "stale_funding_and_oi"),
        ("ETHUSDT", "EXECUTABLE", "interior_5m_gap"),
        ("SOLUSDT", "NO_SETUP", "partial_warmup"),
        ("BTCUSDT", "EXECUTABLE", "synthetic_unit_unknown"),
        ("ETHUSDT", "WATCH", "absent_sidecar"),
    ])

    # Pre-build one complete cache per symbol for speed, plus specialized caches for gap/warmup.
    tmp_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    full_caches: dict[str, RollingCache] = {}
    for sym in SYMBOLS:
        croot = tmp_path / f"cache_full_{sym}"
        croot.mkdir(mode=0o700)
        rc = RollingCache(croot, "RESEARCH_OFFLINE", create=True)
        rc.ingest(_generate_bars(sym, E_BASE, dict(RETENTION_OPENS)))
        full_caches[sym] = rc

    gap_root = tmp_path / "cache_gap"
    gap_root.mkdir(mode=0o700)
    gap_cache = RollingCache(gap_root, "RESEARCH_OFFLINE", create=True)
    gap_cache.ingest(_generate_bars("ETHUSDT", E_BASE, dict(RETENTION_OPENS)))
    gap_open = E_BASE - 50 * FRAMES_MS["5m"]
    gap_cache.ingest((
        WriteBar(
            symbol="ETHUSDT", frame="5m", open_ms=gap_open, close_ms=gap_open + FRAMES_MS["5m"],
            available_ms=E_BASE + 10_000, open=Decimal("3250.0"), high=Decimal("3260.0"),
            low=Decimal("3240.0"), close=Decimal("3255.0"), volume=Decimal("100.0"),
            quote_volume=Decimal("325500.00"), trade_count=100, taker_buy_volume=Decimal("50.0"),
            taker_buy_quote_volume=Decimal("162750.00"), basis="SYNTHETIC", receipt_ms=None,
            source_sha="7" * 64, row_sha="8" * 64,
        ),
    ))

    warm_root = tmp_path / "cache_warmup"
    warm_root.mkdir(mode=0o700)
    warm_cache = RollingCache(warm_root, "RESEARCH_OFFLINE", create=True)
    warm_cache.ingest(_generate_bars("SOLUSDT", E_BASE, {"5m": 40, "15m": 32, "1h": 32, "4h": 32, "1d": 20}))

    rng = random.Random(SHADOW_SEED)
    orders = ["V1_FIRST" if i % 2 == 0 else "V2_FIRST" for i in range(len(scenarios))]
    rng.shuffle(orders)

    facade = AgentFacade(private_state)
    pairs: list[dict[str, Any]] = []
    for idx, ((sym, status, kind), order) in enumerate(zip(scenarios, orders, strict=True)):
        stamp = E_BASE + 60_000 + idx * 1000
        card = write_card(status=status, stamp=stamp, lane="SYNTHETIC_QA_ONLY", symbol=sym)

        if kind != "absent_sidecar":
            if kind == "interior_5m_gap":
                cache = gap_cache
            elif kind == "partial_warmup":
                cache = warm_cache
            else:
                cache = full_caches[sym]

            oi_pts: list[OiPoint] = []
            funding_pts: list[FundingPoint] = []
            obs_shas: list[str] = []
            if kind == "stale_funding_and_oi":
                # Stale settled funding (> 90_000_000 ms old) and stale OI (as_of - end_ms > lag + 5m).
                funding_pts = [
                    FundingPoint(
                        symbol=sym,
                        event_ms=E_BASE - 95_000_000,
                        available_ms=E_BASE - 95_000_000,
                        receipt_ms=None,
                        rate=Decimal("0.0002"),
                    )
                ]
                obs_shas = [hashlib.sha256(b"stale-funding").hexdigest()]
                stamp_stale = E_BASE + 700_000 + idx * 1000
                card = write_card(status=status, stamp=stamp_stale, lane="SYNTHETIC_QA_ONLY", symbol=sym)
                start_oi = E_BASE - 3_600_000 - 300_000
                for k in range(13):
                    ev = start_oi + k * FRAMES_MS["5m"]
                    oi_pts.append(
                        OiPoint(
                            symbol=sym, event_ms=ev, available_ms=ev, receipt_ms=None,
                            quantity=Decimal("1000.0"), unit="UNKNOWN",
                        )
                    )
                    obs_shas.insert(k, hashlib.sha256(f"stale-oi-{k}".encode()).hexdigest())
            elif kind == "synthetic_unit_unknown":
                start_oi = E_BASE - 3_600_000 - 300_000
                for k in range(13):
                    ev = start_oi + k * FRAMES_MS["5m"]
                    oi_pts.append(
                        OiPoint(
                            symbol=sym, event_ms=ev, available_ms=ev, receipt_ms=None,
                            quantity=Decimal("1000.0"), unit="UNKNOWN",
                        )
                    )
                    obs_shas.append(hashlib.sha256(f"unk-oi-{k}".encode()).hexdigest())
            else:
                funding_pts = [
                    FundingPoint(symbol=sym, event_ms=E_BASE, available_ms=E_BASE, receipt_ms=None, rate=Decimal("0.0001"))
                ]
                obs_shas = [hashlib.sha256(f"fund-{idx}".encode()).hexdigest()]

            env = build_snapshot(
                cache,
                card=card,
                bar_cutoff_ms=E_BASE,
                tick=TICK,
                oi=oi_pts,
                funding=funding_pts,
                evidence={"publication_sha": PUB_SHA, "observation_shas": obs_shas},
            )
            radar_root = radar_state_path(private_state)
            radar_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            radar_root.chmod(0o700)
            publish_snapshot(radar_root, env)

        q_resp = facade.query("market_context", card_id=card["card_id"])
        if kind == "absent_sidecar":
            assert q_resp["reason"] == "CONTEXT_ABSENT"
            assert q_resp["context"] is None
        else:
            assert q_resp["reason"] == ""
            assert q_resp["context"] is not None
            if kind == "stale_funding_and_oi":
                assert q_resp["context"]["features"]["funding"]["status"] == "STALE"
                assert q_resp["context"]["features"]["oi"]["values"]["lag5"]["status"] == "STALE"
            elif kind == "interior_5m_gap":
                assert q_resp["context"]["features"]["vp7"]["status"] == "DATA_GAP"
            elif kind == "partial_warmup":
                assert q_resp["context"]["features"]["vp7"]["status"] == "FEATURE_WARMUP"
            elif kind == "synthetic_unit_unknown":
                assert q_resp["context"]["features"]["oi"]["values"]["lag5"]["status"] == "UNIT_UNKNOWN"

        v1 = render_card(card)
        v2 = render_card(card, market_context=q_resp)
        _assert_pair_hard_gates(card, q_resp, v1, v2)

        pairs.append({
            "pair_id": f"SHADOW-{idx + 1:02d}",
            "symbol": sym,
            "market_status": status,
            "scenario": kind,
            "card_id": card["card_id"],
            "card_sha": canonical_sha256(card),
            "v1_sha": canonical_sha256(v1),
            "v2_sha": canonical_sha256(v2),
            "presentation_order": order,
            "query_reason": q_resp["reason"],
            "context_status": None if q_resp["context"] is None else q_resp["context"]["context_status"],
            "hard_gates_passed": True,
            "evaluator": None,
            "identified_b2_status": None,
            "identified_account_availability": None,
            "identified_observation_time": None,
            "identified_estimated_levels": None,
            "identified_oi_limitations": None,
            "completion_seconds": None,
            "owner_usefulness_rating": "UNKNOWN",
            "free_text_reason": None,
        })

    return {
        "schema": "S6_SHADOW_COMPARISON_V1",
        "seed": SHADOW_SEED,
        "denominator": len(pairs),
        "rated_count": 0,
        "missing_ratings": len(pairs),
        "hard_gates_all_passed": all(p["hard_gates_passed"] for p in pairs),
        "owner_usefulness_rating": "UNKNOWN",
        "usefulness_disposition": "INCONCLUSIVE_PENDING_OWNER_SCORING",
        "counterbalance_counts": {
            "V1_FIRST": sum(1 for p in pairs if p["presentation_order"] == "V1_FIRST"),
            "V2_FIRST": sum(1 for p in pairs if p["presentation_order"] == "V2_FIRST"),
        },
        "pairs": pairs,
    }


def test_i03_offline_paired_shadow_comparison_deterministic_and_hard_gates(tmp_path, private_state, write_card):
    """Verify deterministic counterbalanced A/B shadow comparison, hard gates, and UNKNOWN owner score."""
    bundle_a = build_shadow_comparison_bundle(tmp_path / "run_a", private_state, write_card)

    # Fresh state for determinism check.
    state_b = tmp_path / "state_b"
    state_b.mkdir(mode=0o700)
    # Verify counterbalance balance, coverage of all 3 symbols + 3 statuses + 5 edge scenarios, and UNKNOWN rating.
    assert bundle_a["seed"] == SHADOW_SEED
    assert bundle_a["denominator"] == 14
    assert bundle_a["hard_gates_all_passed"] is True
    assert bundle_a["owner_usefulness_rating"] == "UNKNOWN"
    assert bundle_a["usefulness_disposition"] == "INCONCLUSIVE_PENDING_OWNER_SCORING"
    assert bundle_a["rated_count"] == 0
    assert bundle_a["missing_ratings"] == 14
    assert bundle_a["counterbalance_counts"] == {"V1_FIRST": 7, "V2_FIRST": 7}

    covered_symbols = {p["symbol"] for p in bundle_a["pairs"]}
    covered_statuses = {p["market_status"] for p in bundle_a["pairs"]}
    covered_scenarios = {p["scenario"] for p in bundle_a["pairs"]}
    assert covered_symbols == set(SYMBOLS)
    assert covered_statuses == {"NO_SETUP", "WATCH", "EXECUTABLE"}
    assert {
        "complete_taker_only",
        "stale_funding_and_oi",
        "interior_5m_gap",
        "partial_warmup",
        "synthetic_unit_unknown",
        "absent_sidecar",
    } <= covered_scenarios

    # Verify determinism of A/B presentation order for seed=20261126.
    rng_check = random.Random(SHADOW_SEED)
    expected_orders = ["V1_FIRST" if i % 2 == 0 else "V2_FIRST" for i in range(14)]
    rng_check.shuffle(expected_orders)
    assert [p["presentation_order"] for p in bundle_a["pairs"]] == expected_orders

    # Optionally persist evidence artifact if QUANT_S6_SHADOW_OUT is explicitly provided.
    out_path = os.environ.get("QUANT_S6_SHADOW_OUT")
    if out_path:
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(bundle_a, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
