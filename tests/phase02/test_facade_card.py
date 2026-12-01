import json
import os
import sqlite3
import subprocess
import sys
from copy import deepcopy
from decimal import ROUND_DOWN, Context, localcontext
from pathlib import Path

import pytest

from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.feishu_card import render_card
from quant_core.journal import B2_APP_ID
from quant_core.model import DecisionError


def call_bridge(*args, ok=True):
    executable = Path(sys.executable).with_name("quant-bridge")
    result = subprocess.run(
        [str(executable), *map(str, args)], check=False, capture_output=True, text=True, timeout=15
    )
    assert (result.returncode == 0) == ok, (result.stdout, result.stderr)
    return json.loads(result.stdout if ok else result.stderr)


def test_queries_use_real_core_fixture_and_replay_read_only(core_state):
    state, scan, cards = core_state
    path = state / "decision.sqlite"
    source = state / "market_evidence.sqlite"
    before = (path.read_bytes(), source.read_bytes(), sorted(os.listdir(state)))
    facade = AgentFacade(state)
    latest = facade.latest_cards()
    assert sorted(card["symbol"] for card in latest) == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    target = latest[0]
    assert facade.latest_cards("BTCUSDT") == [target]
    assert facade.card_detail(target["card_id"]) == target
    assert facade.recent_events(limit=2) == facade.reader.events()[-2:]
    assert facade.health_summary() == {
        "journal_integrity": "OK", "latest_scan_ms": scan["as_of_ms"],
        "card_counts_by_status": {status: sum(card["market_status"] == status for card in cards)
                                  for status in {card["market_status"] for card in cards}},
    }
    assert facade.verify_replay(card_id=target["card_id"]) == {
        "card_id": target["card_id"], "symbol": "BTCUSDT", "status": "REPLAY_MATCH"}
    assert facade.verify_replay(symbol="BTCUSDT")["status"] == "REPLAY_MATCH"
    assert call_bridge("query", "--kind", "replay", "--state", state, "--symbol", "BTCUSDT")["status"] == "REPLAY_MATCH"
    assert call_bridge("query", "--kind", "latest", "--state", state) == latest
    assert len(call_bridge("render", "--state", state)) == 3
    assert all(row["status"] == "DRY_RUN" for row in call_bridge("send", "--state", state))
    assert not (state / "bridge_outbox.sqlite").exists()
    assert before == (path.read_bytes(), source.read_bytes(), sorted(os.listdir(state)))


def test_episode_history_pagination_and_exact_detail(private_state, write_card):
    episode = {"episode_id": "episode-1", "group_id": "group-1", "symbol": "BTCUSDT"}
    first = write_card(episode=episode)
    second = write_card(episode=episode, stamp=first["evaluated_ms"] + 1)
    facade = AgentFacade(private_state)
    assert facade.episode_history("episode-1") == [first, second]
    assert facade.episode_history("episode-1", limit=1) == [second]
    assert facade.episode_history("episode-1", before_ms=second["evaluated_ms"]) == [first]
    assert call_bridge("query", "--kind", "episode", "--episode-id", "episode-1", "--state", private_state) == [first, second]
    assert facade.latest_cards() == [second]
    assert facade.card_detail(first["card_id"]) == first


@pytest.mark.parametrize("action", ["WATCH", "SKIP", "INTENDED_ACTION", "NOTE"])
def test_manual_feedback_only_appends_and_is_idempotent(private_state, write_card, action):
    card = write_card()
    card_id, stamp = card["card_id"], card["evaluated_ms"] + 1
    facade = AgentFacade(private_state)
    before = facade.recent_events()
    result = facade.record_manual_feedback(card_id, "my-event-1", action, stamp, note="人工复核")
    assert facade.record_manual_feedback(card_id, "my-event-1", action, stamp, note="人工复核") == result
    assert result["action"] == action and result["exchange_fill_status"] == "UNKNOWN"
    assert len(facade.recent_events()) == len(before) + 1
    assert facade.recent_events()[-1]["evidence"] == "OWNER_ENTERED"
    assert facade.card_detail(card_id) == card and card["market_status"] == "WATCH"
    with pytest.raises(BridgeError, match="^INVALID_ARGUMENT$"):
        facade.record_manual_feedback(card_id, "bad-event", "EXECUTABLE", stamp)
    with pytest.raises(DecisionError, match="^OPERATOR_IDEMPOTENCY_CONFLICT$"):
        facade.record_manual_feedback(card_id, "my-event-1", action, stamp, note="changed")
    assert len(facade.recent_events()) == len(before) + 1
    db = sqlite3.connect((private_state / "decision.sqlite").as_uri() + "?mode=ro", uri=True)
    try:
        assert db.execute("PRAGMA application_id").fetchone() == (B2_APP_ID,)
    finally:
        db.close()


def test_feedback_cli_and_json_invalid_argument(private_state, write_card):
    card = write_card()
    args = ["feedback", "--state", private_state, "--card-id", card["card_id"], "--operator-id", "owner-event",
            "--time-ms", card["evaluated_ms"] + 1, "--action"]
    result = call_bridge(*args, "NOTE", "--note", "仅作记录")
    assert result["note"] == "仅作记录"
    rejected = call_bridge(*args, "EXECUTABLE", ok=False)
    assert rejected == {"error": "INVALID_ARGUMENT"}
    assert call_bridge("query", "--kind", "events", "--limit", 50, "--state", private_state)[-1]["kind"] == "MANUAL"


def test_health_missing_and_corrupt_are_explicit(private_state):
    facade = AgentFacade(private_state)
    assert facade.health_summary()["journal_integrity"] == "SOURCE_UNAVAILABLE"
    facade.reader.path.write_bytes(b"not a journal")
    assert facade.health_summary()["journal_integrity"] == "INTEGRITY_FAILURE"
    with pytest.raises(DecisionError, match="^JOURNAL_INTEGRITY_FAILURE"):
        facade.latest_cards()


@pytest.mark.parametrize(("status", "color"), [
    ("NO_SETUP", "grey"), ("WATCH", "orange"), ("EXECUTABLE", "green"),
    ("INVALID", "red"), ("SOURCE_BLOCKED", "blue"), ("NOT_EVALUATED", "blue"),
])
def test_render_simplified_chinese_preserves_core_fields(private_state, write_card, status, color):
    card = write_card(status=status)
    original = deepcopy(card)
    rendered = render_card(card)
    texts = "\n".join(item["text"]["content"] for item in rendered["elements"] if item["tag"] == "div")
    title = rendered["header"]["title"]["content"]
    footer = rendered["elements"][-1]["elements"][0]["content"]
    assert rendered["header"]["template"] == color
    assert title.startswith("演练 · BTCUSDT") and title.endswith(status)
    if status == "EXECUTABLE":
        assert "行情侧合格候选" in title
    for fragment in ("演练 SYNTHETIC", "NOT_A_REAL_TRADE_SIGNAL", "速览 · 扫描时观测", "UTC+8", "+08:00",
                     "98.9800", "99.0000", "98.9900", "-0.0013000%", "1D 背景", "4H 状态",
                     "结构：UNAVAILABLE", "1H 形态：UNAVAILABLE", "15m 触发：UNAVAILABLE",
                     "5m 可执行性：", "FIRST_REASON、SECOND_REASON",
                     "报价 1200 ms · 标记价 1300 ms · 深度 UNAVAILABLE", "当前新鲜度／可执行性：UNKNOWN"):
        assert fragment in texts
    for fragment in (card["card_id"], card["card_id"][:12], card["strategy"],
                     "账户风控未接入（UNAVAILABLE）", "TRADE DISABLED",
                     "零自动下单", "请人工核对敞口"):
        assert fragment in footer
    if card["plan"]:
        for fragment in ("入场：99.000000000001 – 99.0700", "硬止损：93.9900", "TP1", "TP2", "TP3",
                         "净R 1.10000000000000000001", "障碍：首 120.2300（4h）", "首障碍净R 2.0500"):
            assert fragment in texts
    else:
        assert "入场：" not in texts
    assert render_card(card) == rendered and card == original


def test_render_blocks_evidence_relabelling(write_card):
    card = write_card()
    card["evidence"] = "PERSONAL_PUBLIC_MARKET_GENUINE"
    with pytest.raises(BridgeError, match="^CARD_EVIDENCE_UNVERIFIED$"):
        render_card(card)


def test_verified_journal_with_unrecognized_evidence_fails_closed(private_state, write_card):
    card = write_card(lane="UNRECOGNIZED")
    facade = AgentFacade(private_state)
    with pytest.raises(BridgeError, match="^CARD_EVIDENCE_UNVERIFIED$"):
        facade.latest_cards()
    with pytest.raises(BridgeError, match="^CARD_EVIDENCE_UNVERIFIED$"):
        facade.card_detail(card["card_id"])



def test_render_genuine_missing_context_is_distinct_from_synthetic(write_card):
    card = write_card(status="EXECUTABLE", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    card["card_context"] = {"quote": None, "mark": {"values": {"lastFundingRate": "not-a-rate"}},
                            "depth": {"age_ms": 0}}
    card["features_view"] = None
    card["episode"] = {"direction": "SHORT"}
    rendered = render_card(card)
    texts = "\n".join(element["text"]["content"] for element in rendered["elements"] if element["tag"] == "div")
    footer = rendered["elements"][-1]["elements"][0]["content"]
    assert rendered["header"]["title"]["content"] == "BTCUSDT · 行情侧合格候选 · EXECUTABLE"
    assert "真实行情 GENUINE" in footer and "SYNTHETIC" not in footer
    assert "买一：UNAVAILABLE · 卖一：UNAVAILABLE" in texts
    assert "资金费率：UNAVAILABLE" in texts
    assert "方向：空" in texts and "深度 0 ms" in texts


@pytest.mark.parametrize(("direction", "status", "lane"), [
    ("LONG", "WATCH", "SYNTHETIC_QA_ONLY"),
    ("SHORT", "WATCH", "SYNTHETIC_QA_ONLY"),
    ("LONG", "EXECUTABLE", "PERSONAL_PUBLIC_MARKET_GENUINE"),
    ("SHORT", "EXECUTABLE", "PERSONAL_PUBLIC_MARKET_GENUINE"),
])
def test_render_mtf_hierarchy_long_short_watch_and_executable(write_card, direction, status, lane):
    card = write_card(status=status, lane=lane)
    stamp = card["evaluated_ms"]
    card["episode_id"] = "ep-mtf-01"
    card["episode"] = {
        "episode_id": "ep-mtf-01",
        "direction": direction,
        "family": "TREND_PULLBACK" if direction == "LONG" else "EARLY_CONTINUATION",
        "expires_at_ms": stamp + 3_600_000,
    }
    card["plan"]["direction"] = direction
    card["plan"]["unit_stop_loss_usdt"] = "12.3450"
    card["plan"]["five_minute_directional_displacement_usdt"] = "-1.25" if status == "WATCH" else "2.50"
    card["features_view"] = {
        "background_1d": {"tone": "ABOVE_EMA" if direction == "LONG" else "AT_OR_BELOW_EMA"},
        "regime_4h": {
            "state": "UP" if direction == "LONG" else "DOWN",
            "structure": "HIGHER_SWINGS" if direction == "LONG" else "LOWER_SWINGS",
        },
        "screen": "SETUP_FOUND",
    }
    if status == "WATCH":
        card["reasons"] = ["INDEPENDENT_15M_PENDING", "FIVE_MINUTE_ADVERSE_MOMENTUM"]
        card["watch_proximity_usdt"] = "0.7500"
    else:
        card["trigger"] = {"end_ms": stamp - 60_000}
        card["reasons"] = ["MARKET_SIDE_ELIGIBLE_GENUINE"]

    original = deepcopy(card)
    rendered = render_card(card)
    assert card == original
    assert len(rendered["elements"]) <= (11 if lane == "SYNTHETIC_QA_ONLY" else 9)
    assert all(el.get("tag") not in {"action", "button"} for el in rendered["elements"])

    mtf_idx = next(
        idx + 1 for idx, el in enumerate(rendered["elements"])
        if el["tag"] == "div" and el["text"]["content"] == "**多周期结构**"
    )
    mtf_lines = rendered["elements"][mtf_idx]["text"]["content"].splitlines()
    assert [line.split("：", 1)[0] for line in mtf_lines] == [
        "1D 背景", "4H 状态", "1H 形态", "15m 触发", "5m 可执行性"
    ]
    if status == "WATCH":
        assert "待独立15m收盘确认（INDEPENDENT_15M_PENDING）" in mtf_lines[3]
        assert "距确认线 0.7500" in mtf_lines[3]
        assert "未达合格（WATCH，观察/受阻）" in mtf_lines[4]
        assert "5m反向动量受阻（FIVE_MINUTE_ADVERSE_MOMENTUM）" in mtf_lines[4]
    else:
        assert mtf_lines[3].startswith("15m 触发：已确认（") and "+08:00" in mtf_lines[3]
        assert "扫描时行情侧合格（EXECUTABLE；非自动下单）" in mtf_lines[4]
    assert "5m位移 " in mtf_lines[4]

    full_text = json.dumps(rendered, ensure_ascii=False)
    for forbidden in ("当前可执行", "实时盘口", "当前有效", "实时新鲜", "立即下单"):
        assert forbidden not in full_text
    assert "单位风险：12.3450 USDT" in full_text
    assert "候选截止（UTC+8）：" in full_text
    assert "事件ID：ep-mtf-01" in rendered["elements"][-1]["elements"][0]["content"]


def test_render_fail_closed_unknown_status_malformed_card_and_escaped_text(write_card):
    card = write_card(status="WATCH", lane="SYNTHETIC_QA_ONLY")
    bad_status = deepcopy(card)
    bad_status["market_status"] = "UPGRADED_LIVE"
    with pytest.raises(BridgeError, match="^INVALID_CARD_STATUS$"):
        render_card(bad_status)

    bad_plan = deepcopy(card)
    bad_plan["plan"] = "not-a-dict"
    with pytest.raises(BridgeError, match="^INVALID_CARD_SCHEMA$"):
        render_card(bad_plan)

    with pytest.raises(BridgeError, match="^INVALID_CARD_SCHEMA$"):
        render_card("not-a-dict")

    adversarial = "**bold** <at id=all> [link](https://evil) `code` ~~x~~\nEXECUTABLE"
    malicious = deepcopy(card)
    malicious["reasons"] = ["INDEPENDENT_15M_PENDING", adversarial]
    malicious["plan"]["targets"][2]["reason"] = adversarial
    malicious["strategy"] = adversarial
    malicious["account_context_status"] = adversarial
    rendered = render_card(malicious)
    all_text = json.dumps(rendered, ensure_ascii=False)
    decoded_text = "\n".join([
        *(el["text"]["content"] for el in rendered["elements"] if el["tag"] == "div"),
        rendered["elements"][-1]["elements"][0]["content"],
    ])
    for raw_token in ("<at", "**bold**", "[link](", "~~x~~"):
        assert raw_token not in all_text and raw_token not in decoded_text
    assert "&lt;at" in decoded_text and "\\*\\*bold\\*\\*" in decoded_text
    assert "\\[link\\]" in decoded_text
    assert "未达合格（WATCH，观察/受阻）" in decoded_text


def test_render_compact_bounds_and_decimal_context_determinism(write_card):
    card = write_card(status="NO_SETUP", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    baseline = render_card(card)
    assert len(baseline["elements"]) == 7
    with localcontext(Context(prec=6, rounding=ROUND_DOWN)):
        perturbed = render_card(card)
    assert perturbed == baseline
