"""Targeted regressions for PKG-V15-V6-MOBILE-VISUAL-REMEDIATION-20261207.

Verifies Mobile Compact V6 layout hierarchy, exact price endpoint preservation,
long/short semantic header & palette contrast (light + dark), MTF 5-row ladder
with separate quote field, Risk Center deduplication & unit labeling, optional
icon registry binding, and offline enabled/disabled interaction contracts.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from decimal import Decimal

import pytest
from test_v15_client05_premium import _assert_native
from test_v15_client05_sol import (
    NOW,
    _bind,
    _buttons,
    _illustration,
    _overview,
    _overview_cards,
    _qualified_candidate,
    _render_scenario,
    _text,
)
from test_v15_client06c_release import _assert_budget
from test_v15_v6_integrated_terminal import _fresh_account, _pos
from test_v15_v6_visual_integration import _plain_text_leaks

from quant_agent_bridge import native_card_ui as ui
from quant_agent_bridge.client05_cards import render_overview
from quant_agent_bridge.client05_interaction import overview_binding
from quant_agent_bridge.mtf_regime_view import build_mtf_regime_view, render_mtf_regime_card
from quant_agent_bridge.opportunity_center import OpportunityEntry, render_center
from quant_agent_bridge.risk_center import build_risk_center_view, render_risk_center
from quant_core.account_context import OpenOrdersSnapshotV1
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.portfolio_risk import OwnerRiskPolicy


def _luminance(rgba: str) -> float:
    rgb = [int(ch) / 255 for ch in rgba[5:-3].split(",")]
    linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
    return sum(v * w for v, w in zip(linear, (0.2126, 0.7152, 0.0722), strict=True))


def _contrast(fg: str, bg: str) -> float:
    hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_light_and_dark_palette_tokens_meet_wcag_aa_contrast():
    card_bg = {"light": "rgba(255,255,255,1)", "dark": "rgba(21,28,38,1)"}
    pairs = (
        ("primary", "neutral"),
        ("secondary", "neutral"),
        ("stop", "stop_bg"),
        ("gain", "gain_bg"),
        ("warn", "warn_bg"),
        ("short", "short_bg"),
        ("ai", "neutral"),
    )
    for fg_name, bg_name in pairs:
        _, fg_light, fg_dark = ui._PALETTE[fg_name]
        _, bg_light, bg_dark = ui._PALETTE[bg_name]
        assert _contrast(fg_light, bg_light) >= 4.5, (fg_name, bg_name, "light")
        assert _contrast(fg_dark, bg_dark) >= 4.5, (fg_name, bg_name, "dark")
        assert _contrast(fg_light, card_bg["light"]) >= 4.5, (fg_name, "card_light")
        assert _contrast(fg_dark, card_bg["dark"]) >= 4.5, (fg_name, "card_dark")


def test_long_and_short_opportunity_distinct_semantic_headers_and_full_width_entry():
    long_card = _render_scenario(_illustration("LONG"))
    short_card = _render_scenario(_illustration("SHORT"))

    assert long_card["header"]["template"] == "green"
    assert short_card["header"]["template"] == "red"
    assert short_card["header"]["template"] != "green"
    assert long_card["header"]["icon"]["color"] == ui.color_token("gain")
    assert short_card["header"]["icon"]["color"] == ui.color_token("short")
    assert long_card["header"]["icon"]["color"] != short_card["header"]["icon"]["color"]

    for card, expected_range in (
        (long_card, "43,425.10–43,555.60"),
        (short_card, "43,444.40–43,574.90"),
    ):
        _assert_budget(card)
        assert not list(_plain_text_leaks(card))
        # Entry range sits in a single full-width column (never half-width 2-col tile).
        entry_block = next(
            el for el in card["body"]["elements"]
            if el.get("tag") == "column_set" and expected_range in str(el)
        )
        assert len(entry_block["columns"]) == 1
        # Conflict comes before entry range; actions come before collapsed panels.
        body = card["body"]["elements"]
        idx_conflict = next(i for i, el in enumerate(body) if "方向冲突" in str(el))
        idx_entry = next(i for i, el in enumerate(body) if expected_range in str(el))
        idx_first_panel = next(i for i, el in enumerate(body) if el.get("tag") == "collapsible_panel")
        idx_actions = next(i for i, el in enumerate(body) if "AI研判" in str(el) and el.get("tag") == "column_set")
        assert idx_conflict < idx_entry < idx_actions < idx_first_panel
        compact = _text(card, expanded=False)
        assert all(label in compact for label in ("TP1", "TP2", "TP3", "分批止盈"))
        assert all(label in compact for label in ("50%", "30%", "20%"))
        for target in _illustration("LONG" if expected_range.startswith("43,425") else "SHORT")["plan"]["targets"]:
            from quant_agent_bridge.client05_cards import _price
            assert _price(target["price"]) in compact


@pytest.mark.parametrize(("low", "high", "mark", "stop", "tp1"), [
    ("999999123.45", "999999876.55", "999999500.00", "998000000.00", "1002000000.00"),
    ("0.00001234", "0.00001289", "0.00001260", "0.00001180", "0.00001390"),
])
def test_opportunity_large_and_low_exact_price_endpoints_intact(low, high, mark, stop, tp1):
    source = _illustration("LONG")
    source["plan"].update(
        entry_low=low, entry_high=high, entry_fill=mark, hard_stop=stop,
        targets=[{"label": "TP1", "price": tp1, "net_r": "1.20", "exit_fraction": "1.0"}],
    )
    source["card_context"]["mark"]["values"]["markPrice"] = mark
    card = _render_scenario(source)
    _assert_budget(card)
    compact = _text(card, expanded=False)
    full = _text(card, expanded=True)
    # Exact unrounded endpoints preserved in full audit and visible entry strip without loss.
    assert low in full and high in full
    assert any(
        el.get("tag") == "column_set" and len(el["columns"]) == 1 and "计划入场区间" in str(el)
        for el in card["body"]["elements"]
    )
    assert "计划入场区间" in compact
    assert "TP2" not in compact and "TP3" not in compact


def test_overview_five_symbols_compact_before_fold_and_distinguishes_missing_regime():
    cards = _overview_cards()
    view = _overview(cards)
    action = _bind("overview", overview_binding(view), "BTCUSDT")
    sim_card = render_overview(view, selected="BTCUSDT", action=action)
    live_card = render_overview(replace(view, evidence_lane="GENUINE"), selected="BTCUSDT", action=action)

    for card in (sim_card, live_card):
        _assert_budget(card)
        assert not list(_plain_text_leaks(card))
        assert card["header"]["template"] == "grey"
        body = card["body"]["elements"]
        first_panel = next(i for i, el in enumerate(body) if el.get("tag") == "collapsible_panel")
        select_idx = next(i for i, el in enumerate(body) if "select_static" in str(el))
        assert select_idx < first_panel
        compact = _text(card, expanded=False)
        # All 5 symbols visible before fold; H3 research matrix folded into strategy_matrix panel.
        for sym in ("BTC", "ETH", "SOL", "HYPE", "LINK"):
            assert sym in compact
        assert "体制缺测 5/5" in compact
        assert "影子研究" not in compact
        assert "影子研究" in _text(card, expanded=True)

    # Offline signed controls enabled on live card, strictly disabled on simulation fixture.
    assert not _buttons(sim_card)
    assert set(_buttons(live_card)) == {"select", "inspect", "market_ai", "refresh"}


def test_opportunity_center_no_duplicate_counts_and_chinese_labels():
    long_card = _illustration("LONG")
    entry = OpportunityEntry(
        long_card.get("episode_id") or long_card["card_id"], long_card,
        "OBSERVING", None, NOW, "UNTRACKED",
    )
    card = render_center(
        (entry,),
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT"),
        action=_bind("center", "c" * 64, None),
        simulation=True,
        v6_nav=True,
    )
    _assert_budget(card)
    assert not list(_plain_text_leaks(card))
    compact = _text(card, expanded=False)
    assert card["header"]["template"] == "wathet"
    assert compact.count("观察 1") == 1
    assert "趋势回踩" in compact and "日内" in compact
    assert "TREND_PULLBACK" not in compact and "INTRADAY" not in compact
    # Full-width entry row has 1 column so short Chinese status badge never splits vertically.
    entry_blocks = [
        el for el in card["body"]["elements"]
        if el.get("tag") == "column_set" and "BTCUSDT · 做多" in str(el)
    ]
    assert len(entry_blocks) == 1 and len(entry_blocks[0]["columns"]) == 1


def test_risk_center_deduplicated_partial_variable_budget_and_no_account():
    # Variable risk budget (3% / 8%) with partial order visibility.
    v_partial = build_risk_center_view(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=1, equity="10000", leverage="0.5"),
        positions=(_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="45000"),),
        open_orders=OpenOrdersSnapshotV1(utc_timestamp(NOW), "UNAVAILABLE", "UNAVAILABLE", ()),
        owner_policy=OwnerRiskPolicy(per_trade_risk_pct=Decimal("0.03"), max_portfolio_risk_pct=Decimal("0.08")),
    )
    c_partial = render_risk_center(v_partial, simulation=True)
    _assert_budget(c_partial)
    assert not list(_plain_text_leaks(c_partial))
    compact = _text(c_partial, expanded=False)
    # Unit lives in label so KPI value does not wrap 'USDT' onto a second line.
    assert "总权益 (USDT)" in compact and "10,000.00" in compact
    assert "3% / 8%" in compact and "300.00 / 800.00 USDT" in compact
    # Deduplicated: UNAVAILABLE raw enum not spammed twice above the fold.
    assert "UNAVAILABLE" not in compact
    assert "UNAVAILABLE" in _text(c_partial, expanded=True)
    assert "PROTECTION_UNKNOWN" in _text(c_partial, expanded=True)

    # No account / unavailable must never claim 0 positions or healthy protection.
    v_none = build_risk_center_view(now_ms=NOW, account=None, positions=(), open_orders=None, owner_policy=None)
    c_none = render_risk_center(v_none, simulation=True)
    _assert_budget(c_none)
    none_compact = _text(c_none, expanded=False)
    assert "绝不按空仓或正常处理" in none_compact
    assert "未知" in none_compact and "已保护 0" not in none_compact


def test_mtf_ladder_five_clean_frames_separate_quote_and_conflict_full_states():
    card, ctx = _qualified_candidate()
    # 1. Combined-only 1D/4H + missing 1H + 15m confirmed + 5m closed / unknown quote.
    v_comb = build_mtf_regime_view(card, market_context=ctx, now_ms=NOW)
    c_comb = render_mtf_regime_card(v_comb, simulation=True)
    _assert_budget(c_comb)
    assert not list(_plain_text_leaks(c_comb))
    compact = _text(c_comb, expanded=False)
    assert c_comb["header"]["template"] in ("wathet", "orange")
    assert "`" not in _text(c_comb, expanded=True)
    assert "5m/Quote" not in compact
    assert "盘口" in compact and "时间未知" in compact
    # Combined tag shown once in top summary rather than repeated twice in 1D & 4H rows.
    assert compact.count("1D\\_UP|4H\\_RANGE") == 1
    assert "独立 1D 未拆分" in compact and "独立 4H 未拆分" in compact

    # 2. Independent conflict state (1D ABOVE_EMA vs 4H DOWN).
    conflict_card = copy.deepcopy(card)
    conflict_card["features_view"] = {
        "background_1d": {"tone": "ABOVE_EMA", "latest_end_ms": NOW - 3_600_000},
        "screen": "TREND_PULLBACK",
    }
    conflict_card["current_regime_4h"] = {"state": "DOWN", "structure": "LL_LH", "latest_end_ms": NOW - 600_000}
    v_conf = build_mtf_regime_view(conflict_card, market_context=ctx, now_ms=NOW)
    assert v_conf.alignment_state == "CONFLICT"
    c_conf = render_mtf_regime_card(v_conf, simulation=True)
    _assert_budget(c_conf)
    assert c_conf["header"]["template"] == "orange"
    assert "结构冲突" in _text(c_conf, expanded=False)

    # 3. Full aligned state (1D ABOVE_EMA + 4H UP + 1H screen + 15m confirmed + fresh quote).
    full_card = copy.deepcopy(conflict_card)
    full_card["current_regime_4h"] = {"state": "UP", "structure": "HH_HL", "latest_end_ms": NOW - 600_000}
    full_card["card_context"]["quote"]["event_ms"] = NOW - 5_000
    v_full = build_mtf_regime_view(full_card, market_context=ctx, now_ms=NOW)
    assert v_full.alignment_state == "ALIGNED"
    c_full = render_mtf_regime_card(v_full, simulation=True)
    _assert_budget(c_full)
    assert "结构一致" in _text(c_full, expanded=False)
    assert "实时 (" in _text(c_full, expanded=False)


def test_optional_icon_registry_binding_env_override_and_fail_closed(monkeypatch, tmp_path):
    for env_name in ui._IMAGE_ENV.values():
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv(ui.ICON_REGISTRY_ENV, raising=False)

    # Unprovisioned defaults strictly to native standard_icon fallback.
    status_default = ui.icon_registry_status()
    assert all(row["mode"] == "NATIVE_STANDARD_FALLBACK" for row in status_default.values())

    reg = tmp_path / "icons.json"
    key_long = "img_v3_00000000-0000-4000-8000-000000000101"
    key_short = "img_v3_00000000-0000-4000-8000-000000000102"
    key_ai = "img_v3_00000000-0000-4000-8000-000000000103"
    reg.write_text(json.dumps({
        "icons": {
            "long": {"img_key": key_long},
            "short": key_short,
            "ai": "https://invalid-url.example/brain.png",
        },
    }), encoding="utf-8")
    monkeypatch.setenv(ui.ICON_REGISTRY_ENV, str(reg))

    assert ui.semantic_icon("long") == {"tag": "custom_icon", "img_key": key_long}
    assert ui.semantic_icon("short") == {"tag": "custom_icon", "img_key": key_short}
    # Invalid URL rejected fail-closed back to standard_icon.
    assert ui.semantic_icon("ai")["tag"] == "standard_icon"

    # Environment variable overrides registry file.
    monkeypatch.setenv(ui._IMAGE_ENV["ai"], key_ai)
    assert ui.semantic_icon("ai") == {"tag": "custom_icon", "img_key": key_ai}
    status_bound = ui.icon_registry_status()
    assert status_bound["long"]["source"] == "registry"
    assert status_bound["ai"]["source"] == "env"

    # Duplicate key across roles rejected fail-closed.
    monkeypatch.setenv(ui._IMAGE_ENV["long"], key_short)
    assert ui.semantic_icon("long")["tag"] == "standard_icon"
    assert ui.semantic_icon("short")["tag"] == "standard_icon"


def test_azrael_visual_test_prefix_is_short_and_absent_in_production():
    import azrael_visual_acceptance as az

    cards = list(az.cards_for_live_visual())
    assert len(cards) == 6
    for index, (_, card) in enumerate(cards, 1):
        title = card["header"]["title"]["content"]
        assert title.startswith(f"[测{index}/6] ")
        assert "V6 UI测试" not in title
        _assert_native(card)

    # Production overview never emits any test prefix.
    prod = render_overview(replace(_overview(_overview_cards()), evidence_lane="GENUINE"))
    assert "[测" not in _text(prod) and "UI测试" not in _text(prod)
